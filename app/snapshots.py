"""History.

Daily snapshots: each cycle overwrites today's row per business and metric, so at
midnight the day's last value is what stays. No separate midnight job to miss.

Rebuilding missed days: late-job counts can be worked out again from job
timestamps (SLA deadline, completion time), because "late" is a fact about times.
Revenue at risk can't be rebuilt from our data alone: it needs what each deal
looked like on that day, which only Salesforce's opportunity history has.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.metrics import business_summary
from app.models import BUSINESSES, Job, MetricSnapshot

METRICS = ("revenue_at_risk", "unconfirmed_exposure", "open_renewal_upsell", "late_jobs", "unmatched_pct")


def _put(session: Session, day: date, business: str, metric: str, value, origin: str, now: datetime) -> None:
    row = session.scalar(select(MetricSnapshot).where(MetricSnapshot.day == day, MetricSnapshot.business == business,
                                                      MetricSnapshot.metric == metric))
    if row is None:
        session.add(MetricSnapshot(day=day, business=business, metric=metric, value=Decimal(str(value)),
                                   origin=origin, taken_at=now))
    elif row.origin == origin or origin == "live":
        row.value, row.origin, row.taken_at = Decimal(str(value)), origin, now


def take_snapshot(session: Session, now: datetime) -> int:
    n = 0
    for row in business_summary(session):
        for metric in METRICS:
            _put(session, now.date(), row["business"], metric, row[metric], "live", now)
            n += 1
    session.commit()
    return n


def rebuild_late_jobs(session: Session, days: int, now: datetime) -> int:
    """Back-fill late_jobs for past days that have no live snapshot."""
    late = timedelta(hours=settings.late_after_hours)
    jobs = session.scalars(select(Job)).all()  # deleted ones too: they were real on the day
    filled = 0
    for back in range(1, days + 1):
        day = now.date() - timedelta(days=back)
        end = datetime.combine(day, time.max)
        for business in BUSINESSES:
            count = sum(
                1 for j in jobs
                if j.business == business
                and j.sla_deadline + late < end
                and (j.completed_at is None or j.completed_at > end)
                and (j.created_at is None or j.created_at <= end)
                and (j.deleted_at is None or j.deleted_at > end)
            )
            existing = session.scalar(select(MetricSnapshot).where(
                MetricSnapshot.day == day, MetricSnapshot.business == business, MetricSnapshot.metric == "late_jobs"))
            if existing is None or existing.origin == "rebuilt":
                _put(session, day, business, "late_jobs", count, "rebuilt", now)
                filled += 1
    session.commit()
    return filled
