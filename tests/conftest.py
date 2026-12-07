"""Fixtures. Tests run on SQLite by default. To run the same tests on Postgres:

    TEST_POSTGRES_URL=postgresql://postgres@localhost:5432 pytest -q

(the server needs three empty-able databases: test_dash, test_sim, test_jobs).
"""
import os
import random
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import cycle
from app.db import Databases, make_engine
from app.main import app, get_dbs
from app.models import Account, AccountLink, Deal, Job
from app.timeutil import utcnow

PG = os.getenv("TEST_POSTGRES_URL")


@pytest.fixture
def dbs(tmp_path):
    if PG:
        base = PG.rstrip("/")
        d = Databases(dashboard=make_engine(f"{base}/test_dash"), sim=make_engine(f"{base}/test_sim"),
                      jobs_app=make_engine(f"{base}/test_jobs"),
                      jobs_app_reader=make_engine(f"{base}/test_jobs", read_only=True))
        cycle.reset_everything(d)
    else:
        url = lambda name: f"sqlite:///{tmp_path / name}"  # noqa: E731
        d = Databases(dashboard=make_engine(url("dash.db")), sim=make_engine(url("sim.db")),
                      jobs_app=make_engine(url("jobs.db")), jobs_app_reader=make_engine(url("jobs.db"), read_only=True))
        d.init()
    yield d
    for e in (d.dashboard, d.sim, d.jobs_app, d.jobs_app_reader):
        e.dispose()


@pytest.fixture
def no_sleep():
    calls = []
    return calls.append, calls


@pytest.fixture
def seeded(dbs, no_sleep):
    """Seed the fake world and run one full sync."""
    sleep, _ = no_sleep
    cycle.run_cycle(dbs, rng=random.Random(7), sleep=sleep, simulate=True)
    return dbs


@pytest.fixture
def client(dbs):
    app.dependency_overrides[get_dbs] = lambda: dbs
    yield TestClient(app)
    app.dependency_overrides.clear()


# --- helpers to build dashboard rows directly ----------------------------------

class World:
    """Builds accounts, deals, jobs and links straight into the dashboard DB."""

    def __init__(self, session):
        self.s = session
        self.now = utcnow()
        self.n = 0

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}{self.n:05d}"

    def _common(self, source, business):
        return dict(source=source, business=business, source_updated_at=self.now, raw={}, synced_at=self.now)

    def sales(self, name="Contoso Ltd", business="IFS", domain="contoso.com"):
        a = Account(source_id=self._id("001SIM"), name=name, domain=domain, **self._common("salesforce", business))
        self.s.add(a)
        self.s.flush()
        return a

    def ops(self, name="Contoso", source="jobs_app", domain=None, salesforce_ref=None):
        business = "IFS" if source == "ifs_cloud" else "Acquired"
        a = Account(source_id=self._id("C"), name=name, domain=domain, salesforce_ref=salesforce_ref,
                    **self._common(source, business))
        self.s.add(a)
        self.s.flush()
        return a

    def deal(self, account, amount=100_000, type="Renewal", closed=False):
        d = Deal(source_id=self._id("006SIM"), account_source_id=account.source_id, name=f"{type} deal", type=type,
                 stage="Negotiation", amount=Decimal(amount), close_date=None, is_closed=closed,
                 **self._common("salesforce", account.business))
        self.s.add(d)
        self.s.flush()
        return d

    def job(self, ops_account, hours_past_sla=60.0, completed=False):
        sla = self.now - timedelta(hours=hours_past_sla)
        j = Job(source_id=self._id("J"), account_source_id=ops_account.source_id, title="Repair", status="open",
                created_at=sla - timedelta(hours=24), sla_deadline=sla,
                completed_at=self.now if completed else None, **self._common(ops_account.source, ops_account.business))
        self.s.add(j)
        self.s.flush()
        return j

    def link(self, ops_account, sales_account, status="confirmed", score=100, method="stored_id"):
        l = AccountLink(ops_account_id=ops_account.id, sales_account_id=sales_account.id, method=method,
                        score=score, status=status, created_at=self.now, updated_at=self.now)
        self.s.add(l)
        self.s.flush()
        return l


@pytest.fixture
def world(dbs):
    with dbs.dashboard_session() as s:
        w = World(s)
        yield w
        s.commit()


def at(dt: datetime):
    """A now_fn frozen at dt."""
    return lambda: dt
