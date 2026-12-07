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


def test_every_deal_has_exactly_one_status_and_they_tie_out(seeded):
    from sqlalchemy import text

    from app import metrics

    with seeded.dashboard_session() as s:
        counts = metrics.deal_status_counts(s)
        summary = {b["business"]: b for b in metrics.business_summary(s)}
        raw = s.execute(text("SELECT business, is_closed, stage, COUNT(*) AS n FROM deals "
                             "WHERE deleted_at IS NULL GROUP BY business, is_closed, stage")).all()
        won = metrics.deals_by_status(s, "IFS", "won")
    for biz, c in counts.items():
        mine = [r for r in raw if r.business == biz]
        assert sum(c[st]["deals"] for st in metrics.DEAL_STATUSES) == sum(r.n for r in mine)
        assert c["won"]["deals"] == sum(r.n for r in mine if r.is_closed and r.stage == "Closed Won")
        assert c["lost"]["deals"] == sum(r.n for r in mine if r.is_closed and r.stage != "Closed Won")
        assert c["open"]["deals"] == sum(r.n for r in mine if not r.is_closed)
        assert c["at_risk"]["deals"] == summary[biz]["deals_at_risk"]
        assert c["at_risk"]["amount"] == pytest.approx(summary[biz]["revenue_at_risk"])
        assert c["at_risk_unconfirmed"]["amount"] == pytest.approx(summary[biz]["unconfirmed_exposure"])
        assert c["won"]["deals"] + c["lost"]["deals"] > 0
    assert won and all(d["status"] == "won" and d["stage"] == "Closed Won" for d in won)
    dates = [d["close_date"] for d in won]
    assert dates == sorted(dates, reverse=True)


def test_every_job_has_exactly_one_sla_status(seeded):
    from sqlalchemy import select

    from app import metrics
    from app.models import Job
    from app.timeutil import utcnow

    now = utcnow()
    with seeded.dashboard_session() as s:
        counts = metrics.job_status_counts(s)
        summary = {b["business"]: b for b in metrics.business_summary(s)}
        jobs = s.scalars(select(Job).where(Job.deleted_at.is_(None))).all()
        listed = {st: metrics.jobs_by_status(s, None, st, 5000) for st in metrics.JOB_STATUSES}

    def bucket(j):
        if j.completed_at is None:
            return "open_on_time" if j.sla_deadline >= now else "open_over_sla"
        return "done_on_time" if j.completed_at <= j.sla_deadline else "done_over_sla"

    for biz, c in counts.items():
        mine = [j for j in jobs if j.business == biz]
        for st in metrics.JOB_STATUSES:
            assert c[st] == sum(1 for j in mine if bucket(j) == st), (biz, st)
        assert c["late"] == summary[biz]["late_jobs"]
        assert c["open"] == summary[biz]["open_jobs"]
    assert all(j["hours_over_sla"] > 0 for j in listed["open_over_sla"] + listed["done_over_sla"])
    assert all(j["hours_over_sla"] <= 0 for j in listed["open_on_time"] + listed["done_on_time"])
    assert all(j["sla_status"] == "open_over_sla" for j in listed["open_over_sla"] if j["is_late"])
