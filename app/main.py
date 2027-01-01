"""
FastAPI entrypoint for the Projekt:Alpha execution backend.

Run:  ALPHA_DATA_DIR=data uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.api.state import AppState
from app.arena.show import setup as setup_show
from app.arena.show_youtube import YouTubeChatConnector


@asynccontextmanager
async def lifespan(app: FastAPI):
    state = AppState()
    state.start_background()
    app.state.alpha = state
    stop = asyncio.Event()
    tasks = []
    try:
        try:
            show = await asyncio.to_thread(setup_show, state)
            app.state.show = show
            connector = YouTubeChatConnector.from_env(show.inbox)
            tasks.append(asyncio.create_task(show.run(stop)))
            if connector:
                tasks.append(asyncio.create_task(connector.run(stop)))
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Live show unavailable; execution continues")
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        state.propfirm_watchdog.stop()
        state.academy_learner.stop()
        state.ws.stop()
        state.lake.close()


app = FastAPI(
    title="Projekt:Alpha Execution Backend",
    description="Real Kraken Spot + Futures execution, quant analytics and strategy orchestration. No simulated data — unavailable sources return explicit errors.",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # dev convenience; pin via ALPHA_ALLOWED_ORIGINS in production
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


@app.get("/api/show")
def live_show(request: Request):
    show = getattr(request.app.state, "show", None)
    if show is None:
        raise HTTPException(503, "Live show unavailable")
    return show.snapshot


@app.get("/api/show/storytime")
def storytime_journal(request: Request, week: str | None = None):
    """Current or explicitly requested ISO-week journal; only recorded events are returned."""
    show = getattr(request.app.state, "show", None)
    if show is None or getattr(show, "journal", None) is None:
        raise HTTPException(503, "Storytime journal unavailable")
    if week is not None and not __import__("re").fullmatch(r"\d{4}-W(?:0[1-9]|[1-4]\d|5[0-3])", week):
        raise HTTPException(400, "week must use ISO format YYYY-Www")
    target_week = week or __import__("app.arena.storytime", fromlist=["iso_week"]).iso_week()
    return {"isoWeek": target_week, "entries": show.journal.entries(target_week),
            "schedule": {"startHourUtc": show.storytime.start_hour, "endHourUtc": show.storytime.end_hour,
                         "intervalSeconds": show.storytime.interval_seconds}}


@app.get("/api/health")
def health(request: Request):
    state: AppState = request.app.state.alpha
    return {"ok": True, "mode": state.settings.execution_mode, "ws": state.ws.connected, "instances": len(state.engine.instances)}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
