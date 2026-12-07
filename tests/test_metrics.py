"""Revenue at risk and the other numbers, computed by the SQL views."""
import pytest
from datetime import date, timedelta

from sqlalchemy import select

from app import metrics
from app.models import MetricSnapshot
from app.snapshots import rebuild_late_jobs, take_snapshot


def _biz(world, name):
    world.s.commit()
    return next(b for b in metrics.business_summary(world.s) if b["business"] == name)


def test_revenue_at_risk_follows_the_definition(world):
    acme = world.sales("Acme", business="Acquired")
    ops = world.ops("Acme")
    world.link(ops, acme, status="confirmed")
    world.job(ops, hours_past_sla=49)                         # late: counts
    world.deal(acme, 100_000, "Renewal")                      # counts
    world.deal(acme, 50_000, "Upsell")                        # counts
    world.deal(acme, 70_000, "New Business")                  # not renewal/upsell
    world.deal(acme, 30_000, "Renewal", closed=True)          # closed
    b = _biz(world, "Acquired")
    assert b["revenue_at_risk"] == 150_000 and b["deals_at_risk"] == 2 and b["late_jobs"] == 1


def test_job_under_48h_late_or_completed_does_not_count(world):
    acme = world.sales("Acme", business="IFS")
    ops = world.ops("Acme", source="ifs_cloud")
    world.link(ops, acme)
    world.job(ops, hours_past_sla=47)
    world.job(ops, hours_past_sla=200, completed=True)
    world.deal(acme, 100_000)
    b = _biz(world, "IFS")
    assert b["revenue_at_risk"] == 0 and b["late_jobs"] == 0 and b["open_jobs"] == 1


def test_late_is_computed_not_stored(world):
    acme = world.sales("Acme", business="IFS")
    ops = world.ops("Acme", source="ifs_cloud")
    world.link(ops, acme)
    job = world.job(ops, hours_past_sla=47)
    world.deal(acme, 100_000)
    assert _biz(world, "IFS")["revenue_at_risk"] == 0
    job.sla_deadline -= timedelta(hours=2)  # same data, two hours later on the clock
    assert _biz(world, "IFS")["revenue_at_risk"] == 100_000


def test_pending_links_are_shown_separately_not_counted(world):
    acme = world.sales("Acme", business="Acquired")
    ops = world.ops("ACME LIMITED")
    world.link(ops, acme, status="pending", score=88, method="name")
    world.job(ops, hours_past_sla=72)
    world.deal(acme, 80_000)
    b = _biz(world, "Acquired")
    assert b["revenue_at_risk"] == 0 and b["unconfirmed_exposure"] == 80_000 and b["pending_matches"] == 1
    assert b["unmatched_accounts"] == 1 and b["unmatched_pct"] == 100.0


def test_deleted_rows_drop_out(world):
    acme = world.sales("Acme", business="IFS")
    ops = world.ops("Acme", source="ifs_cloud")
    world.link(ops, acme)
    world.job(ops, hours_past_sla=72)
    deal = world.deal(acme, 80_000)
    assert _biz(world, "IFS")["revenue_at_risk"] == 80_000
    deal.deleted_at = world.now
    assert _biz(world, "IFS")["revenue_at_risk"] == 0


def test_freshness_goes_stale_after_the_target(seeded):
    with seeded.dashboard_session() as s:
        now = metrics.freshness(s, __import__("app.timeutil", fromlist=["utcnow"]).utcnow())
        assert {f["status"] for f in now} == {"ok"}
        later = metrics.freshness(s, max(_last(f) for f in now) + timedelta(minutes=6))
        assert {f["status"] for f in later} == {"stale"}


def _last(f):
    from app.timeutil import parse_dt
    return parse_dt(f["last_success_at"])


def test_snapshot_keeps_one_row_per_day_and_metric(world):
    world.sales("Acme")
    world.s.commit()
    take_snapshot(world.s, world.now)
    take_snapshot(world.s, world.now)
    rows = world.s.scalars(select(MetricSnapshot)).all()
    assert len(rows) == 10  # 2 businesses x 5 metrics, not doubled


def test_rebuild_late_jobs_from_timestamps(world):
    acme = world.sales("Acme", business="IFS")
    ops = world.ops("Acme", source="ifs_cloud")
    world.job(ops, hours_past_sla=24 * 5)  # past SLA 5 days ago, still open
    world.s.commit()
    rebuild_late_jobs(world.s, 7, world.now)
    by_day = {r.day: int(r.value) for r in world.s.scalars(
        select(MetricSnapshot).where(MetricSnapshot.business == "IFS", MetricSnapshot.metric == "late_jobs"))}
    today = world.now.date()
    assert by_day[today - timedelta(days=1)] == 1   # 48h+ late by then
    assert by_day[today - timedelta(days=6)] == 0   # not yet past SLA
    assert all(isinstance(d, date) for d in by_day)


def test_pipeline_breakdown_ties_out(seeded):
    """Per company: the stage and type breakdowns add up to the open deals, and the
    at-risk part equals revenue at risk on the cards."""
    from sqlalchemy import text

    from app import metrics

    with seeded.dashboard_session() as s:
        pipe = metrics.pipeline(s)
        summary = {b["business"]: b for b in metrics.business_summary(s)}
        raw = {r.business: (int(r.n), float(r.amt)) for r in s.execute(text(
            "SELECT business, COUNT(*) AS n, SUM(amount) AS amt FROM deals "
            "WHERE deleted_at IS NULL AND is_closed = false GROUP BY business"))}
    assert [p["business"] for p in pipe] == ["IFS", "Acquired"]
    for p in pipe:
        t = p["total"]
        assert (t["deals"], round(t["amount"], 2)) == (raw[p["business"]][0], round(raw[p["business"]][1], 2))
        assert sum(x["amount"] for x in p["by_stage"]) == pytest.approx(t["amount"])
        assert sum(x["deals"] for x in p["by_type"]) == t["deals"]
        for ty in p["by_type"]:
            assert sum(c["amount"] for c in ty["cells"]) == pytest.approx(ty["amount"])
        assert t["at_risk_amount"] == pytest.approx(summary[p["business"]]["revenue_at_risk"])
        assert t["unconfirmed_amount"] == pytest.approx(summary[p["business"]]["unconfirmed_exposure"])
        known = [st for st in p["stages"] if st in metrics.STAGE_ORDER]
        assert known == [st for st in metrics.STAGE_ORDER if st in known]
