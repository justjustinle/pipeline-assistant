"""The sync engine: incremental, idempotent, locked, resilient."""
import random
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app import cycle
from app.config import Settings
from app.models import Deal, Job, Quarantine, SyncLock, SyncRun, SyncState
from app.sources.models import IfsWorkOrder, JobsAppJob, SfOpportunity
from app.sources.simulator import get_settings
from app.sync.engine import acquire_lock, delta_sync, reconcile, upsert_rows
from app.sync.feeds import Feed, RecordInvalid
from app.timeutil import utcnow
from tests.conftest import PG


def _sync(dbs, source, sleep=lambda s: None):
    feeds, retries = cycle.build_sources(dbs, sleep)[source]
    with dbs.dashboard_session() as s:
        run = delta_sync(s, source, feeds, retries_fn=retries)
        return run


def test_first_sync_loads_everything_then_only_changes(seeded):
    with seeded.sim_session() as sim, seeded.dashboard_session() as s:
        assert s.scalar(select(func.count()).select_from(Deal)) == sim.scalar(
            select(func.count()).select_from(SfOpportunity))
    with seeded.sim_session() as sim:
        opp = sim.scalars(select(SfOpportunity).where(SfOpportunity.is_closed.is_(False))).first()
        opp.amount, opp.system_modstamp = 123456, utcnow()
        sim.commit()
        opp_id = opp.id
    run = _sync(seeded, "salesforce")
    assert run.status == "ok"
    assert run.fetched < 10  # only what changed (plus the small overlap window)
    with seeded.dashboard_session() as s:
        assert float(s.scalar(select(Deal.amount).where(Deal.source_id == opp_id))) == 123456


def test_replaying_a_sync_changes_nothing(seeded):
    with seeded.dashboard_session() as s:
        s.execute(text("UPDATE sync_state SET watermark = NULL WHERE source = 'salesforce'"))
        s.commit()
        before = s.scalar(select(func.count()).select_from(Deal))
    run = _sync(seeded, "salesforce")
    assert run.status == "ok" and run.upserted == 0 and run.unchanged == run.fetched > 100
    with seeded.dashboard_session() as s:
        assert s.scalar(select(func.count()).select_from(Deal)) == before


def test_older_copy_never_overwrites_newer(world):
    acc = world.sales()
    d = world.deal(acc, amount=500)
    row = {"source_id": d.source_id, "business": "IFS", "account_source_id": acc.source_id, "name": "old",
           "type": "Renewal", "stage": "Prospecting", "amount": 1, "close_date": None, "is_closed": False,
           "source_updated_at": d.source_updated_at - timedelta(minutes=5), "raw": {}}
    up, same = upsert_rows(world.s, Deal, "salesforce", [row], world.now)
    assert (up, same) == (0, 1) and float(d.amount) == 500


def _feed(rows, model=Deal, fail_after=None, on_fetch=None):
    def fetch(since):
        if on_fetch:
            on_fetch()
        for i, r in enumerate(rows):
            if fail_after is not None and i == fail_after:
                raise RuntimeError("connection reset")
            yield r

    def to_row(raw):
        if raw.get("bad"):
            raise RecordInvalid("AccountId: missing")
        return {"source_id": raw["id"], "business": "IFS", "account_source_id": "001X", "name": "d",
                "type": "Renewal", "stage": "Proposal", "amount": 10, "close_date": None, "is_closed": False,
                "source_updated_at": raw["ts"], "raw": {}}

    return Feed("salesforce", "opportunities", model, fetch, lambda: {r["id"] for r in rows}, to_row,
                lambda r: r["id"])


def test_watermark_is_captured_before_fetching(dbs):
    clock = {"t": datetime(2026, 12, 7, 12, 0, 0)}

    def now():
        return clock["t"]

    def slow_fetch():  # the fetch takes 3 minutes
        clock["t"] += timedelta(minutes=3)

    feed = _feed([{"id": "a", "ts": datetime(2026, 12, 7, 11, 0)}], on_fetch=slow_fetch)
    with dbs.dashboard_session() as s:
        assert delta_sync(s, "salesforce", [feed], now_fn=now).status == "ok"
        st = s.get(SyncState, ("salesforce", "opportunities"))
        assert st.watermark == datetime(2026, 12, 7, 12, 0, 0)  # start of fetch, not the end


def test_failure_rolls_back_rows_and_keeps_watermark(dbs):
    ts = datetime(2026, 12, 7, 11, 0)
    feed = _feed([{"id": "a", "ts": ts}, {"id": "b", "ts": ts}], fail_after=1)
    with dbs.dashboard_session() as s:
        run = delta_sync(s, "salesforce", [feed])
        assert run.status == "failed" and "connection reset" in run.error
        assert s.scalar(select(func.count()).select_from(Deal)) == 0
        st = s.get(SyncState, ("salesforce", "opportunities"))
        assert st.watermark is None and st.last_error


def test_bad_record_is_quarantined_and_the_rest_load(dbs):
    ts = datetime(2026, 12, 7, 11, 0)
    feed = _feed([{"id": "a", "ts": ts}, {"id": "b", "ts": ts, "bad": True}, {"id": "c", "ts": ts}])
    with dbs.dashboard_session() as s:
        run = delta_sync(s, "salesforce", [feed])
        assert (run.status, run.upserted, run.quarantined) == ("ok", 2, 1)
        q = s.scalar(select(Quarantine))
        assert q.source_id == "b" and "AccountId" in q.errors and q.resolved_at is None
    fixed = _feed([{"id": "b", "ts": ts + timedelta(minutes=1)}])
    with dbs.dashboard_session() as s:
        s.execute(text("UPDATE sync_state SET watermark = NULL"))
        s.commit()
        delta_sync(s, "salesforce", [fixed])
        assert s.scalar(select(Quarantine)).resolved_at is not None


def test_real_bad_records_from_the_simulator_are_quarantined(seeded):
    now = utcnow()
    with seeded.sim_session() as sim, seeded.jobs_app_session() as jobs:
        sim.add(IfsWorkOrder(wo_no=99999, customer_id="C1000", description="x", objstate="Released",
                             sla_deadline=None, completed_date=None, changed_date=now))
        jobs.add(JobsAppJob(customer_id=None, title="x", status="open", sla_due_at=now, completed_at=None,
                            created_at=now, updated_at=now))
        sim.commit()
        jobs.commit()
    assert _sync(seeded, "ifs_cloud").quarantined == 1
    assert _sync(seeded, "jobs_app").quarantined == 1
    with seeded.dashboard_session() as s:
        errors = {q.source: q.errors for q in s.scalars(select(Quarantine))}
    assert "SlaDeadline" in errors["ifs_cloud"] and "customer_id" in errors["jobs_app"]


def test_lock_stops_overlapping_runs(dbs):
    now = utcnow()
    with dbs.dashboard_session() as s:
        assert acquire_lock(s, "salesforce", "worker-1", now, 300)
        assert not acquire_lock(s, "salesforce", "worker-2", now, 300)
        run = delta_sync(s, "salesforce", [_feed([])])
        assert run.status == "skipped"
        # A crashed worker's lease expires.
        assert acquire_lock(s, "salesforce", "worker-3", now + timedelta(seconds=301), 300)


def test_backs_off_on_429_then_succeeds(seeded, no_sleep):
    sleep, calls = no_sleep
    with seeded.sim_session() as sim:
        get_settings(sim).fail_next = 2
        sim.commit()
    run = _sync(seeded, "salesforce", sleep)
    assert run.status == "ok" and run.retries == 2 and calls == [1.0, 1.0]


def test_bad_credentials_fail_fast_without_retrying(seeded, no_sleep, monkeypatch):
    sleep, calls = no_sleep
    # The server expects a different token from the one our client sends.
    monkeypatch.setattr("app.sources.mock_api.settings", Settings(salesforce_token="rotated-token"))
    run = _sync(seeded, "salesforce", sleep)
    assert run.status == "failed" and "401" in run.error and calls == []


def test_outage_on_one_source_leaves_the_others_running(seeded, no_sleep):
    sleep, _ = no_sleep
    with seeded.sim_session() as sim:
        get_settings(sim).outage = "salesforce"
        sim.commit()
    out = cycle.run_cycle(seeded, sleep=sleep, simulate=False)
    assert out["sync"]["salesforce"]["status"] == "failed"
    assert out["sync"]["ifs_cloud"]["status"] == "ok" and out["sync"]["jobs_app"]["status"] == "ok"


def test_reconciliation_finds_deletes(seeded):
    with seeded.sim_session() as sim:
        victim = sim.scalars(select(SfOpportunity)).first()
        victim_id = victim.id
        sim.delete(victim)
        sim.commit()
    assert _sync(seeded, "salesforce").status == "ok"  # a delta sync can't see a delete
    with seeded.dashboard_session() as s:
        assert s.scalar(select(Deal.deleted_at).where(Deal.source_id == victim_id)) is None
    feeds, _ = cycle.build_sources(seeded, lambda s: None)["salesforce"]
    with seeded.dashboard_session() as s:
        run = reconcile(s, "salesforce", feeds)
        assert run.status == "ok" and run.deleted == 1
        assert s.scalar(select(Deal.deleted_at).where(Deal.source_id == victim_id)) is not None


def test_reconciliation_refuses_to_wipe_the_table(seeded):
    feeds, _ = cycle.build_sources(seeded, lambda s: None)["jobs_app"]
    feeds[1].fetch_all_ids = lambda: set()  # a broken source answers "nothing exists"
    with seeded.dashboard_session() as s:
        run = reconcile(s, "jobs_app", feeds)
        assert run.status == "failed" and "refusing" in run.error
        assert s.scalar(select(func.count()).select_from(Job).where(Job.deleted_at.is_not(None))) == 0


@pytest.mark.skipif(not PG, reason="read-only enforcement is a Postgres feature")
def test_jobs_app_connection_is_read_only(dbs):
    with pytest.raises(DBAPIError, match="read-only"):
        with dbs.jobs_app_reader.begin() as conn:
            conn.execute(text("DELETE FROM jobs"))


def test_runs_are_logged(seeded):
    with seeded.dashboard_session() as s:
        runs = s.scalars(select(SyncRun)).all()
        assert {r.source for r in runs} == {"salesforce", "ifs_cloud", "jobs_app"}
        assert all(r.status == "ok" for r in runs)
        assert all(lk.owner is None for lk in s.scalars(select(SyncLock)))  # locks released
