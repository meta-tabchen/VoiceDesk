"""Local-only read-only recording activity analysis."""
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query
from insights_routes import local_only
from analytics_cache import LedgerReports
from threading import Timer
from contextlib import asynccontextmanager

ROOT=Path(__file__).resolve().parents[1]


def create_router(db, archive_db=None, guard=local_only, *, prewarm=False):
    reports=LedgerReports(db,archive_db)
    @asynccontextmanager
    async def lifespan(app):
        # Start only after the service can answer its initial overview requests.
        timer=Timer(2.0,reports.warm_default);timer.daemon=True;timer.start()
        try:yield
        finally:timer.cancel()
    router=APIRouter(prefix="/api/analytics",dependencies=[Depends(guard)],lifespan=lifespan if prewarm else None)
    @router.get("/summary")
    def analytics_summary(from_day: str | None=Query(None,alias="from"),
                          to_day: str | None=Query(None,alias="to"),
                          tz: str=Query("+08:00")):
        try:
            return reports.get(from_day,to_day,tz)
        except ValueError as e:
            raise HTTPException(400, detail=str(e)) from None
    return router


router=create_router(ROOT/"data/history.sqlite",ROOT/"data/auday/default/library.sqlite",prewarm=True)
