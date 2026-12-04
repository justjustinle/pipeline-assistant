"""Copy deals from the CRM into our read model.

Idempotent: upsert on the HubSpot ID, and never overwrite a newer copy with an
older one, so a retried or replayed sync is always safe.
"""
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Deal, SyncRun

log = logging.getLogger(__name__)


class DealSource(Protocol):
    def iter_deals(self): ...


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_dt(value: str | None) -> datetime | None:
    """HubSpot sends ISO strings like 2026-11-20T10:00:00.000Z. Stored as naive UTC."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def parse_amount(value: str | None) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        log.warning("bad amount %r, stored as null", value)
        return None


def to_values(deal: dict, now: datetime) -> dict:
    p = deal.get("properties", {})
    return {
        "hubspot_id": str(deal["id"]),
        "name": p.get("dealname") or "(no name)",
        "stage": p.get("dealstage") or "unknown",
        "amount": parse_amount(p.get("amount")),
        "owner_id": p.get("hubspot_owner_id"),
        "close_date": parse_dt(p.get("closedate")),
        "last_modified": parse_dt(p.get("hs_lastmodifieddate")) or now,
        "raw": deal,
        "synced_at": now,
    }


def sync_deals(session: Session, source: DealSource) -> SyncRun:
    run = SyncRun(started_at=utcnow(), status="running", fetched=0, inserted=0, updated=0)
    session.add(run)
    session.commit()
    try:
        for deal in source.iter_deals():
            run.fetched += 1
            values = to_values(deal, utcnow())
            existing = session.scalar(select(Deal).where(Deal.hubspot_id == values["hubspot_id"]))
            if existing is None:
                session.add(Deal(**values))
                run.inserted += 1
            elif values["last_modified"] > existing.last_modified:
                for key, val in values.items():
                    setattr(existing, key, val)
                run.updated += 1
            # else: same or older copy, nothing to do (replay-safe)
        run.status = "ok"
    except Exception as exc:
        session.rollback()
        run = session.merge(run)
        run.status = "failed"
        run.error = str(exc)[:500]
        log.exception("sync failed")
        raise
    finally:
        run.finished_at = utcnow()
        session.commit()
    log.info("sync ok: fetched=%s inserted=%s updated=%s", run.fetched, run.inserted, run.updated)
    return run
