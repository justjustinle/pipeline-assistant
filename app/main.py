"""FastAPI app: the exec dashboard, the match review page, the ops page, and the
JSON endpoints behind them. Also mounts the mock source APIs at /mock so you can
poke the fake Salesforce and IFS Cloud directly."""
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session, aliased

from app import assistant, metrics
from app.config import settings
from app.cycle import reset_everything, run_cycle, run_reconcile
from app.db import Databases, get_databases
from app.matching import decide, run_matching
from app.models import Account, AccountLink, Job, Quarantine, SyncLock, SyncRun, SyncState
from app.snapshots import rebuild_late_jobs
from app.sources.mock_api import create_mock_app
from app.sources.models import SimSettings
from app.sources.simulator import get_settings as get_sim_settings
from app.timeutil import utcnow
from app.tracing import new_trace_id, setup_logging, trace_id_var

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging()
    yield


app = FastAPI(title="IFS exec dashboard (simulation)", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/mock", create_mock_app(lambda: get_databases().sim_session()))


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    token = trace_id_var.set(request.headers.get("X-Trace-Id") or new_trace_id())
    try:
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id_var.get()
        return response
    finally:
        trace_id_var.reset(token)


def get_dbs() -> Databases:
    return get_databases()


def get_session(dbs: Databases = Depends(get_dbs)):
    with dbs.dashboard_session() as session:
        yield session


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    if settings.admin_key and x_admin_key != settings.admin_key:
        raise HTTPException(status_code=401, detail="admin key required")


# --- pages ----------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def page_dashboard() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/review", include_in_schema=False)
def page_review() -> FileResponse:
    return FileResponse(STATIC / "review.html")


@app.get("/ops", include_in_schema=False)
def page_ops() -> FileResponse:
    return FileResponse(STATIC / "ops.html")


# --- health ---------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/health/freshness")
def health_freshness(session: Session = Depends(get_session)):
    """For an independent monitor: 503 if any source is older than the target.
    Alerting on staleness catches what error alerts miss: a sync that silently
    stopped running raises no error at all."""
    fresh = metrics.freshness(session, utcnow())
    stale = [f for f in fresh if f["status"] != "ok"]
    body = {"target_minutes": settings.freshness_target_minutes, "sources": fresh,
            "status": "stale" if stale else "ok"}
    return JSONResponse(body, status_code=503 if stale else 200)


# --- dashboard data -------------------------------------------------------------

@app.get("/api/summary")
def api_summary(session: Session = Depends(get_session)) -> dict:
    return {
        "businesses": metrics.business_summary(session),
        "freshness": metrics.freshness(session, utcnow()),
        "target_minutes": settings.freshness_target_minutes,
        "late_after_hours": settings.late_after_hours,
        "generated_at": utcnow().isoformat(),
    }


@app.get("/api/at-risk")
def api_at_risk(basis: Literal["confirmed", "unconfirmed"] | None = None,
                session: Session = Depends(get_session)) -> list[dict]:
    return metrics.deals_at_risk(session, basis)


@app.get("/api/pipeline")
def api_pipeline(session: Session = Depends(get_session)) -> list[dict]:
    return metrics.pipeline(session)


DealStatus = Literal["at_risk", "at_risk_unconfirmed", "on_track", "won", "lost", "open"]
JobStatus = Literal["open_over_sla", "open_on_time", "done_on_time", "done_over_sla", "open", "done", "late"]
Business = Literal["IFS", "Acquired"]


@app.get("/api/deals")
def api_deals(business: Business | None = None, status: DealStatus | None = None,
              limit: int = Query(default=500, ge=1, le=2000), session: Session = Depends(get_session)) -> dict:
    return {"counts": metrics.deal_status_counts(session),
            "deals": metrics.deals_by_status(session, business, status, limit)}


@app.get("/api/jobs")
def api_jobs(business: Business | None = None, status: JobStatus | None = None,
             limit: int = Query(default=500, ge=1, le=2000), session: Session = Depends(get_session)) -> dict:
    return {"counts": metrics.job_status_counts(session), "late_after_hours": settings.late_after_hours,
            "jobs": metrics.jobs_by_status(session, business, status, limit)}


@app.get("/api/at-risk/{deal_id}/jobs")
def api_at_risk_jobs(deal_id: str, session: Session = Depends(get_session)) -> list[dict]:
    return metrics.late_jobs_for_deal(session, deal_id)


@app.get("/api/trend")
def api_trend(days: int = Query(default=30, ge=1, le=365), session: Session = Depends(get_session)) -> list[dict]:
    return metrics.trend(session, days, utcnow().date())


# --- ask the dashboard (chatbot) -----------------------------------------------

class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[dict] = Field(default_factory=list, max_length=20)


def get_llm():
    """The Claude client, or None when no API key is set. Tests override this."""
    try:
        return assistant.get_llm()
    except assistant.AssistantUnavailable:
        return None


@app.get("/api/ask/status")
def api_ask_status(llm=Depends(get_llm)) -> dict:
    return {"enabled": llm is not None, "model": settings.assistant_model,
            "tools": [t["name"] for t in assistant.TOOLS]}


@app.post("/api/ask")
def api_ask(body: AskIn, session: Session = Depends(get_session), llm=Depends(get_llm)) -> dict:
    if llm is None:
        raise HTTPException(503, "The assistant is off: set ANTHROPIC_API_KEY to turn it on.")
    return assistant.ask(session, body.question, body.history, llm=llm)


# --- account matching review ----------------------------------------------------

@app.get("/api/links")
def api_links(status: str = "pending", session: Session = Depends(get_session)) -> list[dict]:
    ops, sales = aliased(Account), aliased(Account)
    rows = session.execute(
        select(AccountLink, ops, sales)
        .join(ops, ops.id == AccountLink.ops_account_id)
        .join(sales, sales.id == AccountLink.sales_account_id)
        .where(AccountLink.status == status)
        .order_by(desc(AccountLink.score))
    ).all()
    open_jobs = {}
    for src, sid in session.execute(select(Job.source, Job.account_source_id)
                                    .where(Job.completed_at.is_(None), Job.deleted_at.is_(None))):
        open_jobs[(src, sid)] = open_jobs.get((src, sid), 0) + 1
    return [{
        "id": link.id, "method": link.method, "score": link.score, "status": link.status,
        "decided_by": link.decided_by, "decided_at": link.decided_at.isoformat() if link.decided_at else None,
        "ops": {"source": o.source, "id": o.source_id, "name": o.name, "domain": o.domain, "business": o.business,
                "open_jobs": open_jobs.get((o.source, o.source_id), 0)},
        "sales": {"id": s.source_id, "name": s.name, "domain": s.domain, "business": s.business},
    } for link, o, s in rows]


class DecisionIn(BaseModel):
    decision: Literal["confirm", "reject"]
    reviewer: str = Field(default="reviewer", min_length=1, max_length=100)


@app.post("/api/links/{link_id}/decision")
def api_decide(link_id: int, body: DecisionIn, session: Session = Depends(get_session)) -> dict:
    try:
        link = decide(session, link_id, body.decision, body.reviewer, utcnow())
    except LookupError:
        raise HTTPException(status_code=404, detail="link not found")
    # A rejection may open the way for the next-best candidate straight away.
    run_matching(session, utcnow())
    return {"id": link.id, "status": link.status}


# --- operations -----------------------------------------------------------------

@app.get("/api/ops")
def api_ops(session: Session = Depends(get_session), dbs: Databases = Depends(get_dbs)) -> dict:
    runs = session.scalars(select(SyncRun).order_by(desc(SyncRun.id)).limit(40)).all()
    quarantined = session.scalars(select(Quarantine).where(Quarantine.resolved_at.is_(None))
                                  .order_by(desc(Quarantine.last_seen_at)).limit(50)).all()
    resolved = session.scalars(select(Quarantine).where(Quarantine.resolved_at.is_not(None))
                               .order_by(desc(Quarantine.resolved_at)).limit(10)).all()
    states = session.scalars(select(SyncState).order_by(SyncState.source, SyncState.entity)).all()
    locks = session.scalars(select(SyncLock)).all()
    with dbs.sim_session() as sim:
        cfg = sim.get(SimSettings, 1)
        chaos = ({"rate_429": cfg.rate_429, "fail_next": cfg.fail_next, "bad_record_rate": cfg.bad_record_rate,
                  "outage": cfg.outage, "ticks": cfg.ticks} if cfg else None)
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return {
        "freshness": metrics.freshness(session, utcnow()),
        "target_minutes": settings.freshness_target_minutes,
        "runs": [{"id": r.id, "source": r.source, "kind": r.kind, "status": r.status, "started_at": iso(r.started_at),
                  "seconds": round((r.finished_at - r.started_at).total_seconds(), 2) if r.finished_at else None,
                  "fetched": r.fetched, "upserted": r.upserted, "unchanged": r.unchanged,
                  "quarantined": r.quarantined, "deleted": r.deleted, "retries": r.retries, "error": r.error}
                 for r in runs],
        "quarantine": [{"id": q.id, "source": q.source, "entity": q.entity, "source_id": q.source_id,
                        "errors": q.errors, "first_seen_at": iso(q.first_seen_at), "payload": q.payload}
                       for q in quarantined],
        "recently_resolved": [{"source": q.source, "entity": q.entity, "source_id": q.source_id,
                               "resolved_at": iso(q.resolved_at)} for q in resolved],
        "sync_state": [{"source": s.source, "entity": s.entity, "watermark": iso(s.watermark),
                        "last_success_at": iso(s.last_success_at), "last_error": s.last_error,
                        "last_reconciled_at": iso(s.last_reconciled_at)} for s in states],
        "locks": [{"source": lk.source, "owner": lk.owner, "locked_until": iso(lk.locked_until)} for lk in locks],
        "chaos": chaos,
    }


@app.post("/api/cycle")
def api_cycle(dbs: Databases = Depends(get_dbs)) -> dict:
    """One pipeline cycle. The worker calls this every minute in production; the
    demo page calls it while 'Live' is on. The per-source lock makes concurrent
    callers safe: the second one skips."""
    return run_cycle(dbs)


@app.post("/api/reconcile")
def api_reconcile(dbs: Databases = Depends(get_dbs)) -> dict:
    return run_reconcile(dbs)


@app.post("/api/rebuild-history")
def api_rebuild(days: int = Query(default=14, ge=1, le=90), session: Session = Depends(get_session)) -> dict:
    return {"filled": rebuild_late_jobs(session, days, utcnow())}


@app.get("/api/cron/nightly")
def api_cron_nightly(authorization: str | None = Header(default=None), dbs: Databases = Depends(get_dbs)) -> dict:
    """Called by the platform scheduler once a night (Vercel Cron sends CRON_SECRET)."""
    secret = os.getenv("CRON_SECRET")
    if secret and authorization != f"Bearer {secret}":
        raise HTTPException(status_code=401, detail="cron secret required")
    out = {"reconcile": run_reconcile(dbs)}
    with dbs.dashboard_session() as session:
        out["rebuilt"] = rebuild_late_jobs(session, 14, utcnow())
    return out


class ChaosIn(BaseModel):
    rate_429: float | None = Field(default=None, ge=0, le=1)
    fail_next: int | None = Field(default=None, ge=0, le=20)
    bad_record_rate: float | None = Field(default=None, ge=0, le=1)
    outage: Literal["none", "salesforce", "ifs", "jobs_app"] | None = None


@app.post("/api/sim/chaos")
def api_chaos(body: ChaosIn = Body(...), dbs: Databases = Depends(get_dbs)) -> dict:
    with dbs.sim_session() as sim:
        cfg = get_sim_settings(sim)
        if body.rate_429 is not None:
            cfg.rate_429 = body.rate_429
        if body.fail_next is not None:
            cfg.fail_next = body.fail_next
        if body.bad_record_rate is not None:
            cfg.bad_record_rate = body.bad_record_rate
        if body.outage is not None:
            cfg.outage = None if body.outage == "none" else body.outage
        sim.commit()
        return {"rate_429": cfg.rate_429, "fail_next": cfg.fail_next,
                "bad_record_rate": cfg.bad_record_rate, "outage": cfg.outage}


@app.post("/api/sim/reset", dependencies=[Depends(require_admin)])
def api_reset(dbs: Databases = Depends(get_dbs)) -> dict:
    reset_everything(dbs)
    return {"status": "reset", "next": run_cycle(dbs)}
