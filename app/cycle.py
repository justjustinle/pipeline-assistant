"""One pass of the pipeline, run every minute by the worker (or by the demo page).

  simulate (optional) -> sync each source -> match accounts -> snapshot metrics

Each source syncs on its own: one being down doesn't stop the others, and the
screen shows exactly which one is stale.
"""
import logging
import random
import time
from collections.abc import Callable
from datetime import datetime

import httpx
from sqlalchemy import text
from starlette.testclient import TestClient

from app.config import settings
from app.db import Databases
from app.matching import run_matching
from app.models import Base
from app.snapshots import take_snapshot
from app.sources import simulator
from app.sources.mock_api import create_mock_app
from app.sources.models import JobsBase, SimBase, SimSettings
from app.sync.clients import IfsClient, JobsAppReader, SalesforceClient, SourceHttp
from app.sync.engine import delta_sync, reconcile
from app.sync.feeds import ifs_feeds, jobs_app_feeds, salesforce_feeds
from app.timeutil import utcnow
from app.views import VIEW_ORDER

log = logging.getLogger(__name__)

_mock_apps: dict[int, object] = {}


def _http_client(dbs: Databases, base_url: str) -> httpx.Client:
    if base_url == "inprocess":
        key = id(dbs)
        if key not in _mock_apps:
            _mock_apps[key] = create_mock_app(dbs.sim_session)
        return TestClient(_mock_apps[key], base_url="http://mock", raise_server_exceptions=False)
    return httpx.Client(base_url=base_url, timeout=30)


def build_sources(dbs: Databases, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Returns {source: (feeds, retries_fn)} with fresh clients."""
    sf_http = SourceHttp(_http_client(dbs, settings.salesforce_base_url),
                         "/salesforce" if settings.salesforce_base_url == "inprocess" else "",
                         settings.salesforce_token, "salesforce", sleep=sleep)
    ifs_http = SourceHttp(_http_client(dbs, settings.ifs_base_url),
                          "/ifs" if settings.ifs_base_url == "inprocess" else "",
                          settings.ifs_token, "ifs_cloud", sleep=sleep)

    def jobs_app_reachable() -> bool:
        # Simulation only: the ops page can cut the "VPN" to the jobs app replica.
        with dbs.sim_session() as s:
            cfg = s.get(SimSettings, 1)
            return not (cfg and cfg.outage == "jobs_app")

    reader = JobsAppReader(dbs.jobs_app_reader, available=jobs_app_reachable)
    return {
        "salesforce": (salesforce_feeds(SalesforceClient(sf_http)), lambda: sf_http.retries),
        "ifs_cloud": (ifs_feeds(IfsClient(ifs_http)), lambda: ifs_http.retries),
        "jobs_app": (jobs_app_feeds(reader), lambda: 0),
    }


def simulate_step(dbs: Databases, now: datetime, rng: random.Random | None = None) -> dict:
    with dbs.sim_session() as sim, dbs.jobs_app_session() as jobs:
        if not simulator.is_seeded(sim):
            return {"seeded": simulator.seed(sim, jobs, now, rng)}
        return {"tick": simulator.tick(sim, jobs, now, rng)}


def run_cycle(dbs: Databases, *, now_fn: Callable[[], datetime] = utcnow, rng: random.Random | None = None,
              sleep: Callable[[float], None] = time.sleep, simulate: bool | None = None) -> dict:
    started = time.monotonic()
    out: dict = {}
    if settings.simulate if simulate is None else simulate:
        out["simulator"] = simulate_step(dbs, now_fn(), rng)
    out["sync"] = {}
    with dbs.dashboard_session() as session:
        for source, (feeds, retries) in build_sources(dbs, sleep).items():
            run = delta_sync(session, source, feeds, now_fn=now_fn, retries_fn=retries)
            out["sync"][source] = {"status": run.status, "fetched": run.fetched, "upserted": run.upserted,
                                   "unchanged": run.unchanged, "quarantined": run.quarantined,
                                   "retries": run.retries, "error": run.error}
        out["matching"] = run_matching(session, now_fn())
        out["snapshot_rows"] = take_snapshot(session, now_fn())
    out["seconds"] = round(time.monotonic() - started, 2)
    log.info("cycle done", extra={"event": out})
    return out


def run_reconcile(dbs: Databases, *, now_fn: Callable[[], datetime] = utcnow,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    out = {}
    with dbs.dashboard_session() as session:
        for source, (feeds, retries) in build_sources(dbs, sleep).items():
            run = reconcile(session, source, feeds, now_fn=now_fn, retries_fn=retries)
            out[source] = {"status": run.status, "deleted": run.deleted, "error": run.error}
        out["matching"] = run_matching(session, now_fn())
    return out


def reset_everything(dbs: Databases) -> None:
    """Wipe all three databases. Demo use only."""
    with dbs.dashboard.begin() as conn:
        cascade = " CASCADE" if dbs.dashboard.dialect.name == "postgresql" else ""
        for name in reversed(VIEW_ORDER):
            conn.execute(text(f"DROP VIEW IF EXISTS {name}{cascade}"))
    Base.metadata.drop_all(dbs.dashboard)
    SimBase.metadata.drop_all(dbs.sim)
    JobsBase.metadata.drop_all(dbs.jobs_app)
    dbs._ready = False
    _mock_apps.pop(id(dbs), None)
    dbs.init()
