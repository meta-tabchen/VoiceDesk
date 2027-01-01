"""Additive loopback-only API for local insights; mount in VoiceDesk only."""
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from pydantic import BaseModel, Field
import ipaddress
from urllib.parse import urlsplit

from insights_engine import Insights, InsightsError, DEFAULT_CONFIG
from period_summaries import PeriodSummaries

ROOT = Path(__file__).resolve().parents[1]


def _semantic(query, limit):
    # Official local index; no automatic downloads or remote model.
    from auday_bridge import run_cli
    return run_cli("search", query, "--kind", "memory", "--limit", str(limit), "--mode", "semantic")


def local_only(req: Request):
    try:
        if req.client is None or not ipaddress.ip_address(req.client.host).is_loopback:
            raise ValueError()
        host = urlsplit("//" + req.headers.get("host", "")).hostname
        if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
            raise ValueError()
        origin = req.headers.get("origin")
        if origin and origin != f"{req.url.scheme}://{req.headers.get('host')}":
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(403, "本地洞察仅在本机开放。") from None


class ConfigRequest(BaseModel):
    enabled: bool = False
    base_url: str = DEFAULT_CONFIG["base_url"]
    model: str = Field(default="", max_length=300)
    confirm_local: bool = False
    max_chars: int = Field(12000, ge=1000, le=50000)
    max_records: int = Field(64, ge=1, le=200)


class ModelsRequest(BaseModel):
    confirmed: bool = False
    base_url: str | None = None


class GenerateRequest(BaseModel):
    date: str
    confirmed: bool = False


class SummaryHighlight(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field(min_length=1,max_length=30)


class SummaryWrite(BaseModel):
    granularity: Literal["hour", "day", "week", "month"]
    day: str
    hour: int | None = None
    basis: str = Field(max_length=64)
    text: str = Field(min_length=1, max_length=50000)
    source_ids: list[str] = Field(min_length=1, max_length=500)
    worker: str = Field(min_length=1, max_length=300)
    reviewed_records: int = Field(ge=1)
    analysis_method: Literal["direct", "sampled", "hierarchical"] = "direct"
    source_summary_ids: list[str] = Field(default_factory=list, max_length=200)
    allow_provisional: bool = False
    prompt_version: str = Field(default="manual-v1",max_length=120)
    highlights: list[SummaryHighlight] = Field(default_factory=list,max_length=100)
    confirmed: bool = False


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except InsightsError as e:
        raise HTTPException(e.status, detail=str(e)) from None


def create_router(engine: Insights, guard=local_only, history_db=None):
    router = APIRouter(prefix="/api/insights", dependencies=[Depends(guard)])

    summaries = PeriodSummaries(engine.archive, engine.store, history_db=history_db)

    @router.get("/summary/periods")
    def summary_periods(from_date: str, to_date: str,
                        granularity: Literal["hour", "day", "week", "month"] = "day",
                        limit: int = Query(100, ge=1, le=200), cursor: str | None = None):
        return _call(summaries.periods, from_date, to_date, granularity, limit, cursor)

    @router.get("/summary/evidence")
    def summary_evidence(granularity: Literal["hour", "day", "week", "month"], day: str,
                         hour: int | None = None, limit: int = Query(50, ge=1, le=100),
                         max_chars: int = Query(24000, ge=1000, le=50000), cursor: str | None = None):
        return _call(summaries.evidence, granularity, day, hour, limit, max_chars, cursor)

    @router.get("/summary/preview")
    def summary_preview(day: str):
        return _call(summaries.preview, day)

    @router.get("/summary/versions")
    def summary_versions(granularity: Literal["hour", "day", "week", "month"], day: str,
                         hour: int | None = None, limit: int = Query(10, ge=1, le=50),
                         before: str | None = None, quick: bool = False):
        return _call(summaries.get, granularity, day, hour, limit, before, quick)

    @router.post("/summary/versions")
    def summary_write(req: SummaryWrite):
        return _call(summaries.save, **req.model_dump())

    @router.get("/daily")
    def daily(date: str):
        return _call(engine.daily, date)

    @router.get("/memories")
    def memories(q: str = Query("", max_length=500),
                 mode: Literal["keyword", "semantic"] = "keyword",
                 status: Literal["all", "confirmed", "candidate"] = "all",
                 limit: int = Query(50, ge=1, le=100),
                 offset: int = Query(0, ge=0, le=1000000)):
        return _call(engine.memories, q, mode, status, limit, offset)

    @router.get("/config")
    def config():
        return _call(engine.config)

    @router.put("/config")
    def set_config(req: ConfigRequest):
        return _call(engine.save_config, **req.model_dump())

    @router.post("/models")
    def models(req: ModelsRequest):
        return _call(engine.models, req.confirmed, req.base_url)

    @router.post("/generate")
    def generate(req: GenerateRequest):
        return _call(engine.generate, req.date, req.confirmed)

    return router


from parity_routes import ARCHIVE_DB
router = create_router(Insights(ARCHIVE_DB, ROOT / "data/insights",
                                semantic=_semantic), history_db=ROOT / "data/history.sqlite")
