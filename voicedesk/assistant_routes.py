"""Loopback-only evidence search and explicit local AI answering."""
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from insights_engine import Insights
from insights_routes import _call, local_only
from assistant_engine import Assistant

ROOT=Path(__file__).resolve().parents[1]


def _semantic(query, day, limit):
    from auday_bridge import run_cli
    args=["search",query,"--mode","semantic","--limit",str(limit)]
    if day:
        args += ["--date",day]
    return run_cli(*args)


class SearchRequest(BaseModel):
    question:str=Field(min_length=1,max_length=500)
    keywords:list[str]|None=Field(default=None,max_length=12)
    date_from:str|None=None
    date_to:str|None=None
    anchor_date:str|None=None
    speaker_id:str|None=Field(default=None,max_length=200)
    mode:Literal["keyword","semantic","hybrid"]="hybrid"
    limit:int=Field(12,ge=1,le=30)


class AskRequest(SearchRequest):
    confirmed:bool=False


def create_router(engine, guard=local_only):
    router=APIRouter(prefix="/api/assistant",dependencies=[Depends(guard)])

    @router.post("/search")
    def search(body:SearchRequest):
        return _call(engine.search,**body.model_dump())

    @router.post("/ask")
    def ask(body:AskRequest):
        return _call(engine.ask,**body.model_dump())

    @router.get("/audio")
    def audio(asset_id:str=Query(...,min_length=1,max_length=512)):
        p,sha,mime=_call(engine.raw_audio,asset_id)
        from audio_playback import browser_audio
        path,media_type=browser_audio(p,sha)
        return FileResponse(path,media_type=media_type or mime)

    return router


from parity_routes import ARCHIVE_DB
insights=Insights(ARCHIVE_DB,ROOT/"data/insights")
router=create_router(Assistant(insights,ROOT/"data/history.sqlite",ROOT/"data/auday",semantic=_semantic))
