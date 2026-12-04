"""All numbers are calculated here, in code. The LLM only ever explains them."""
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Deal, SyncRun
from app.sync import utcnow

CLOSED_STAGES = ("closedwon", "closedlost")


def last_sync(session: Session) -> str | None:
    finished = session.scalar(
        select(func.max(SyncRun.finished_at)).where(SyncRun.status == "ok")
    )
    return finished.isoformat() if finished else None


def _open_deals(owner_id: str | None):
    stmt = select(Deal).where(Deal.stage.not_in(CLOSED_STAGES))
    if owner_id is not None:
        stmt = stmt.where(Deal.owner_id == owner_id)
    return stmt


def deal_to_dict(d: Deal) -> dict:
    return {
        "hubspot_id": d.hubspot_id,
        "name": d.name,
        "stage": d.stage,
        "amount": float(d.amount) if d.amount is not None else None,
        "owner_id": d.owner_id,
        "close_date": d.close_date.date().isoformat() if d.close_date else None,
        "last_modified": d.last_modified.isoformat(),
    }


def pipeline_summary(session: Session, owner_id: str | None = None) -> dict:
    deals = session.scalars(_open_deals(owner_id)).all()
    by_stage: dict[str, dict] = {}
    total = Decimal("0")
    for d in deals:
        row = by_stage.setdefault(d.stage, {"stage": d.stage, "count": 0, "amount": Decimal("0")})
        row["count"] += 1
        if d.amount is not None:
            row["amount"] += d.amount
            total += d.amount
    stages = sorted(by_stage.values(), key=lambda r: r["amount"], reverse=True)
    return {
        "open_deals": len(deals),
        "total_open_amount": float(total),
        "by_stage": [{**r, "amount": float(r["amount"])} for r in stages],
        "deal_ids": [d.hubspot_id for d in deals],
        "missing_amount": sum(1 for d in deals if d.amount is None),
        "as_of": last_sync(session),
    }


def stalled_deals(session: Session, days: int, owner_id: str | None = None) -> dict:
    cutoff = utcnow() - timedelta(days=days)
    stmt = _open_deals(owner_id).where(Deal.last_modified < cutoff).order_by(Deal.last_modified)
    deals = session.scalars(stmt).all()
    return {
        "days": days,
        "count": len(deals),
        "deals": [deal_to_dict(d) for d in deals],
        "as_of": last_sync(session),
    }


def get_deal(session: Session, hubspot_id: str, owner_id: str | None = None) -> dict | None:
    stmt = select(Deal).where(Deal.hubspot_id == hubspot_id)
    if owner_id is not None:
        stmt = stmt.where(Deal.owner_id == owner_id)
    d = session.scalar(stmt)
    return deal_to_dict(d) if d else None
