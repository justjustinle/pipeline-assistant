"""The dashboard DB: our read model. Postgres in production, SQLite in tests.

Rules this schema enforces:
- Every synced row is keyed by (source, source_id), unique, so syncs are upserts
  and a replayed sync can't create duplicates.
- Every row is tagged with the business it belongs to: IFS or Acquired.
- Deals link to accounts by ID, never by name.
- Jobs store facts (sla_deadline, completed_at). "Late" is calculated in a view,
  never stored, so it can't go stale.
- Deletes found by reconciliation are soft (deleted_at), so we keep the history.
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

BUSINESSES = ("IFS", "Acquired")
SALES_SOURCE = "salesforce"
OPS_SOURCES = ("ifs_cloud", "jobs_app")


class Base(DeclarativeBase):
    pass


class SyncedRow:
    """Columns every synced table shares."""

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    source_id: Mapped[str] = mapped_column(String(64))
    business: Mapped[str] = mapped_column(String(16), index=True)
    source_updated_at: Mapped[datetime] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    raw: Mapped[dict] = mapped_column(JSON)  # the record as the source sent it, for replay and audit
    synced_at: Mapped[datetime] = mapped_column(DateTime)


class Account(SyncedRow, Base):
    """Sales accounts (Salesforce) and ops customers (IFS Cloud, jobs app) in one table."""

    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_accounts_source"),)
    name: Mapped[str] = mapped_column(String(255))
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # Ops customers only: the Salesforce Account ID if the source system stores one.
    salesforce_ref: Mapped[str | None] = mapped_column(String(18), nullable=True)


class Deal(SyncedRow, Base):
    __tablename__ = "deals"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_deals_source"),)
    account_source_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(255))
    type: Mapped[str] = mapped_column(String(40))
    stage: Mapped[str] = mapped_column(String(40))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    close_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_closed: Mapped[bool] = mapped_column(Boolean)


class Job(SyncedRow, Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_jobs_source"),)
    account_source_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sla_deadline: Mapped[datetime] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AccountLink(Base):
    """Which sales account an ops customer is. Written by the matching job and by people."""

    __tablename__ = "account_links"
    __table_args__ = (UniqueConstraint("ops_account_id", "sales_account_id", name="uq_link_pair"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ops_account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    sales_account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    method: Mapped[str] = mapped_column(String(20))  # stored_id | email_domain | name
    score: Mapped[int] = mapped_column(Integer)
    # auto_confirmed (score >= 95) | pending (75-94, waits for a person) | confirmed | rejected
    status: Mapped[str] = mapped_column(String(20), index=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class SyncState(Base):
    """One row per (source, entity): the watermark and health of that feed."""

    __tablename__ = "sync_state"
    source: Mapped[str] = mapped_column(String(20), primary_key=True)
    entity: Mapped[str] = mapped_column(String(30), primary_key=True)
    watermark: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncLock(Base):
    """A lease per source, so two sync runs can never overlap. Works on any SQL DB."""

    __tablename__ = "sync_locks"
    source: Mapped[str] = mapped_column(String(20), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20), index=True)
    kind: Mapped[str] = mapped_column(String(12))  # delta | reconcile
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(12))  # running | ok | failed | skipped
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    upserted: Mapped[int] = mapped_column(Integer, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, default=0)
    quarantined: Mapped[int] = mapped_column(Integer, default=0)
    deleted: Mapped[int] = mapped_column(Integer, default=0)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Quarantine(Base):
    """Records that failed validation. They wait here; they don't block the pipeline."""

    __tablename__ = "quarantine"
    __table_args__ = (UniqueConstraint("source", "entity", "source_id", name="uq_quarantine_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    entity: Mapped[str] = mapped_column(String(30))
    source_id: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    errors: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MetricSnapshot(Base):
    """One value per day, business and metric. Today's row is overwritten until midnight."""

    __tablename__ = "metric_snapshots"
    __table_args__ = (UniqueConstraint("day", "business", "metric", name="uq_snapshot"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    business: Mapped[str] = mapped_column(String(16))
    metric: Mapped[str] = mapped_column(String(40))
    value: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    origin: Mapped[str] = mapped_column(String(10), default="live")  # live | rebuilt
    taken_at: Mapped[datetime] = mapped_column(DateTime)
