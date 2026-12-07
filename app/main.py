"""FastAPI app: dashboard endpoints, a sync trigger, and the assistant."""
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import metrics
from app.assistant import answer_question
from app.config import settings
from app.db import get_session, init_db
from app.hubspot import HubSpotClient, SampleSource
from app.sync import sync_deals
from app.tracing import new_trace_id, setup_logging, trace_id_var

log = logging.getLogger(__name__)


def setup_monitoring() -> None:
    """Send traces and logs to App Insights when running in Azure."""
    if not os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        return
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
    except ImportError:  # pragma: no cover
        log.warning("azure-monitor-opentelemetry not installed; App Insights off")
        return
    configure_azure_monitor()


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging()
    setup_monitoring()
    init_db()
    yield


app = FastAPI(title="Pipeline assistant", lifespan=lifespan)


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    token = trace_id_var.set(request.headers.get("X-Trace-Id") or new_trace_id())
    try:
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id_var.get()
        return response
    finally:
        trace_id_var.reset(token)


# --- dependencies (overridden in tests) ------------------------------------

def get_source():
    if settings.hubspot_token:
        return HubSpotClient(settings.hubspot_token, settings.hubspot_base_url)
    return SampleSource()


def get_llm() -> Any | None:
    if not settings.anthropic_api_key:
        return None
    import anthropic

    return anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=30, max_retries=2)


def current_owner(x_owner_id: str | None = Header(default=None)) -> str | None:
    """Stand-in for real sign-in. In production this comes from the Entra ID token,
    mapped to the user's HubSpot owner ID, never from a header the client controls."""
    return x_owner_id


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    if settings.admin_key and x_admin_key != settings.admin_key:
        raise HTTPException(status_code=401, detail="admin key required")


# --- routes -----------------------------------------------------------------

INDEX_HTML = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """The dashboard: one static page that calls the JSON endpoints below."""
    return FileResponse(INDEX_HTML)


@app.get("/health")
def health(session: Session = Depends(get_session)) -> dict:
    return {"status": "ok", "last_sync": metrics.last_sync(session)}


@app.post("/sync", dependencies=[Depends(require_admin)])
def run_sync(session: Session = Depends(get_session), source=Depends(get_source)) -> dict:
    run = sync_deals(session, source)
    return {"status": run.status, "fetched": run.fetched, "inserted": run.inserted, "updated": run.updated}


@app.get("/pipeline/summary")
def summary(session: Session = Depends(get_session), owner: str | None = Depends(current_owner)) -> dict:
    return metrics.pipeline_summary(session, owner_id=owner)


@app.get("/deals/stalled")
def stalled(
    days: int = Query(default=settings.stalled_days, ge=1, le=365),
    session: Session = Depends(get_session),
    owner: str | None = Depends(current_owner),
) -> dict:
    return metrics.stalled_deals(session, days=days, owner_id=owner)


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)


class AskOut(BaseModel):
    answer: str
    sources: list[str]
    model: str
    as_of: str | None
    trace_id: str


@app.post("/ask", response_model=AskOut)
def ask(
    body: AskIn,
    session: Session = Depends(get_session),
    owner: str | None = Depends(current_owner),
    llm: Any = Depends(get_llm),
) -> AskOut:
    if llm is None:
        # The dashboard keeps working without the AI part.
        raise HTTPException(status_code=503, detail="assistant not configured")
    res = answer_question(body.question, session, llm, settings.model, owner_id=owner)
    return AskOut(answer=res.answer, sources=res.sources, model=res.model, as_of=res.as_of, trace_id=res.trace_id)
