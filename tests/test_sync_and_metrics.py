from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app import metrics
from app.models import Deal, SyncRun
from app.sync import sync_deals


class ListSource:
    def __init__(self, deals):
        self.deals = deals

    def iter_deals(self):
        yield from self.deals


class FailingSource:
    def iter_deals(self):
        yield {"id": "1", "properties": {"dealname": "a", "hs_lastmodifieddate": "2026-11-01T00:00:00Z"}}
        raise RuntimeError("API went away")


def d(id, stage="qualifiedtobuy", amount="100", owner="101", modified="2026-11-01T00:00:00.000Z"):
    return {
        "id": id,
        "properties": {
            "dealname": f"deal {id}",
            "dealstage": stage,
            "amount": amount,
            "hubspot_owner_id": owner,
            "hs_lastmodifieddate": modified,
        },
    }


def test_replay_is_idempotent(session):
    src = ListSource([d("1"), d("2")])
    first = sync_deals(session, src)
    second = sync_deals(session, src)
    assert (first.inserted, first.updated) == (2, 0)
    assert (second.inserted, second.updated) == (0, 0)
    assert session.scalar(select(func.count()).select_from(Deal)) == 2


def test_newer_copy_updates_older_copy_does_not(session):
    sync_deals(session, ListSource([d("1", amount="100", modified="2026-11-02T00:00:00Z")]))
    sync_deals(session, ListSource([d("1", amount="999", modified="2026-11-01T00:00:00Z")]))
    assert session.scalar(select(Deal.amount)) == Decimal("100.00")
    run = sync_deals(session, ListSource([d("1", amount="250", modified="2026-11-03T00:00:00Z")]))
    assert run.updated == 1
    assert session.scalar(select(Deal.amount)) == Decimal("250.00")


def test_failed_sync_is_recorded(session):
    with pytest.raises(RuntimeError):
        sync_deals(session, FailingSource())
    run = session.scalar(select(SyncRun))
    assert run.status == "failed" and "API went away" in run.error
    assert metrics.last_sync(session) is None  # failed runs don't count as fresh data


def test_summary_excludes_closed_and_handles_missing_amounts(session):
    sync_deals(
        session,
        ListSource([
            d("1", amount="100"),
            d("2", stage="contractsent", amount="50.5"),
            d("3", stage="closedwon", amount="1000"),
            d("4", amount=""),
        ]),
    )
    s = metrics.pipeline_summary(session)
    assert s["open_deals"] == 3
    assert s["total_open_amount"] == 150.5
    assert s["missing_amount"] == 1
    assert "3" not in s["deal_ids"]
    assert s["as_of"] is not None


def test_summary_is_scoped_to_owner(session):
    sync_deals(session, ListSource([d("1", owner="101"), d("2", owner="102", amount="70")]))
    s = metrics.pipeline_summary(session, owner_id="102")
    assert s["deal_ids"] == ["2"] and s["total_open_amount"] == 70.0


def test_stalled_deals(session):
    sync_deals(
        session,
        ListSource([d("old", modified="2020-01-01T00:00:00Z"), d("new", modified="2999-01-01T00:00:00Z")]),
    )
    out = metrics.stalled_deals(session, days=14)
    assert [x["hubspot_id"] for x in out["deals"]] == ["old"]


def test_postgres_urls_use_psycopg3():
    from app.db import normalize_url

    assert normalize_url("postgresql://u:p@h/db?sslmode=require") == "postgresql+psycopg://u:p@h/db?sslmode=require"
    assert normalize_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_url("sqlite:///./local.db") == "sqlite:///./local.db"
