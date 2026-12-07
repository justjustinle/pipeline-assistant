"""The sync engine. Same steps for every source:

1. Take the source's lock. If another run holds it, skip (never overlap).
2. For each entity, capture the watermark BEFORE fetching: a record changed while
   we fetch has a later timestamp than the captured value, so the next run picks it
   up. Taking the time after fetching could skip it for ever.
3. Fetch only what changed since the last watermark (minus a small overlap for
   clock skew), validate each record, quarantine bad ones, upsert good ones on
   (source, source_id). A newer copy wins; an older or equal copy is ignored.
4. Save the rows and the new watermark in ONE transaction. If anything fails, both
   roll back, the watermark stays where it was, and the next run retries.

Reconciliation (nightly) catches deletes, which a "changed since" query never
shows: it lists every ID at the source and soft-deletes rows that have gone. A
guard refuses to delete a large share of a table, because an empty answer from a
broken source must not wipe the dashboard.
"""
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Quarantine, SyncLock, SyncRun, SyncState
from app.sync.feeds import Feed, RecordInvalid
from app.timeutil import utcnow

log = logging.getLogger(__name__)

BATCH = 200
MAX_DELETE_SHARE = 0.5


# --- locking --------------------------------------------------------------------

def acquire_lock(session: Session, source: str, owner: str, now: datetime, ttl_seconds: int) -> bool:
    if session.get(SyncLock, source) is None:
        try:
            session.add(SyncLock(source=source))
            session.commit()
        except IntegrityError:
            session.rollback()
    result = session.execute(
        update(SyncLock)
        .where(SyncLock.source == source)
        .where((SyncLock.locked_until.is_(None)) | (SyncLock.locked_until < now))
        .values(owner=owner, locked_until=now + timedelta(seconds=ttl_seconds))
    )
    session.commit()
    return result.rowcount == 1


def release_lock(session: Session, source: str, owner: str) -> None:
    session.execute(update(SyncLock).where(SyncLock.source == source, SyncLock.owner == owner)
                    .values(owner=None, locked_until=None))
    session.commit()


# --- helpers --------------------------------------------------------------------

def _state(session: Session, source: str, entity: str) -> SyncState:
    st = session.get(SyncState, (source, entity))
    if st is None:
        st = SyncState(source=source, entity=entity)
        session.add(st)
        session.flush()
    return st


def upsert_rows(session: Session, model, source: str, rows: list[dict], now: datetime) -> tuple[int, int]:
    """Insert new rows, update rows whose source copy is newer, ignore the rest."""
    if not rows:
        return 0, 0
    ids = {r["source_id"] for r in rows}
    existing = {e.source_id: e for e in session.scalars(
        select(model).where(model.source == source, model.source_id.in_(ids)))}
    upserted = unchanged = 0
    for row in rows:
        cur = existing.get(row["source_id"])
        if cur is None:
            cur = model(source=source, synced_at=now, deleted_at=None, **row)
            session.add(cur)
            existing[row["source_id"]] = cur
            upserted += 1
        elif row["source_updated_at"] > cur.source_updated_at or cur.deleted_at is not None:
            for k, v in row.items():
                setattr(cur, k, v)
            cur.deleted_at = None
            cur.synced_at = now
            upserted += 1
        else:
            unchanged += 1
    session.flush()
    return upserted, unchanged


def quarantine(session: Session, feed: Feed, raw: dict, reason: str, now: datetime) -> None:
    sid = feed.id_of(raw) or "?"
    q = session.scalar(select(Quarantine).where(Quarantine.source == feed.source,
                                                Quarantine.entity == feed.entity, Quarantine.source_id == sid))
    payload = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in raw.items()}
    if q is None:
        session.add(Quarantine(source=feed.source, entity=feed.entity, source_id=sid, payload=payload,
                               errors=reason, first_seen_at=now, last_seen_at=now))
    else:
        q.payload, q.errors, q.last_seen_at, q.resolved_at = payload, reason, now, None
    log.warning("quarantined %s/%s %s: %s", feed.source, feed.entity, sid, reason)


def _resolve_quarantine(session: Session, feed: Feed, ids: set[str], now: datetime) -> None:
    if ids:
        session.execute(update(Quarantine).where(
            Quarantine.source == feed.source, Quarantine.entity == feed.entity,
            Quarantine.source_id.in_(ids), Quarantine.resolved_at.is_(None)).values(resolved_at=now))


# --- delta sync -----------------------------------------------------------------

def delta_sync(session: Session, source: str, feeds: list[Feed], *, now_fn: Callable[[], datetime] = utcnow,
               retries_fn: Callable[[], int] = lambda: 0) -> SyncRun:
    owner = uuid.uuid4().hex
    start = now_fn()
    if not acquire_lock(session, source, owner, start, settings.lock_ttl_seconds):
        run = SyncRun(source=source, kind="delta", started_at=start, finished_at=start, status="skipped",
                      error="another sync run holds the lock")
        session.add(run)
        session.commit()
        return run

    run = SyncRun(source=source, kind="delta", started_at=start, status="running",
                  fetched=0, upserted=0, unchanged=0, quarantined=0, deleted=0, retries=0)
    session.add(run)
    session.commit()
    current = None
    try:
        for feed in feeds:
            current = feed
            st = _state(session, source, feed.entity)
            captured = now_fn()  # before fetching
            since = st.watermark - timedelta(seconds=settings.watermark_overlap_seconds) if st.watermark else None
            batch: list[dict] = []
            good_ids: set[str] = set()
            for raw in feed.fetch_changed(since):
                run.fetched += 1
                try:
                    row = feed.to_row(raw)
                except RecordInvalid as exc:
                    quarantine(session, feed, raw, str(exc), now_fn())
                    run.quarantined += 1
                    continue
                batch.append(row)
                good_ids.add(row["source_id"])
                if len(batch) >= BATCH:
                    up, same = upsert_rows(session, feed.model, source, batch, now_fn())
                    run.upserted, run.unchanged, batch = run.upserted + up, run.unchanged + same, []
            up, same = upsert_rows(session, feed.model, source, batch, now_fn())
            run.upserted, run.unchanged = run.upserted + up, run.unchanged + same
            _resolve_quarantine(session, feed, good_ids, now_fn())
            done = now_fn()
            st.watermark, st.last_success_at, st.last_attempt_at, st.last_error = captured, done, done, None
            session.commit()  # rows + watermark together
        run.status = "ok"
    except Exception as exc:
        session.rollback()
        run = session.merge(run)
        run.status = "failed"
        run.error = str(exc)[:1000]
        if current is not None:
            st = _state(session, source, current.entity)
            st.last_attempt_at, st.last_error = now_fn(), run.error
        log.error("sync %s failed: %s", source, exc)
    finally:
        run.retries = retries_fn()
        run.finished_at = now_fn()
        session.commit()
        release_lock(session, source, owner)
    return run


# --- reconciliation -------------------------------------------------------------

def reconcile(session: Session, source: str, feeds: list[Feed], *, now_fn: Callable[[], datetime] = utcnow,
              retries_fn: Callable[[], int] = lambda: 0) -> SyncRun:
    owner = uuid.uuid4().hex
    start = now_fn()
    if not acquire_lock(session, source, owner, start, settings.lock_ttl_seconds):
        run = SyncRun(source=source, kind="reconcile", started_at=start, finished_at=start, status="skipped",
                      error="another sync run holds the lock")
        session.add(run)
        session.commit()
        return run
    run = SyncRun(source=source, kind="reconcile", started_at=start, status="running",
                  fetched=0, upserted=0, unchanged=0, quarantined=0, deleted=0, retries=0)
    session.add(run)
    session.commit()
    try:
        for feed in feeds:
            at_source = feed.fetch_all_ids()
            run.fetched += len(at_source)
            live = set(session.scalars(select(feed.model.source_id).where(
                feed.model.source == source, feed.model.deleted_at.is_(None))))
            gone = live - at_source
            if live and len(gone) > MAX_DELETE_SHARE * len(live):
                raise RuntimeError(
                    f"{feed.entity}: source lists {len(at_source)} IDs, we hold {len(live)}; refusing to "
                    f"delete {len(gone)} rows. Check the source before reconciling.")
            if gone:
                session.execute(update(feed.model).where(feed.model.source == source,
                                                         feed.model.source_id.in_(gone))
                                .values(deleted_at=now_fn()))
            run.deleted += len(gone)
            _state(session, source, feed.entity).last_reconciled_at = now_fn()
            session.commit()
        run.status = "ok"
    except Exception as exc:
        session.rollback()
        run = session.merge(run)
        run.status, run.error = "failed", str(exc)[:1000]
        log.error("reconcile %s failed: %s", source, exc)
    finally:
        run.retries = retries_fn()
        run.finished_at = now_fn()
        session.commit()
        release_lock(session, source, owner)
    return run
