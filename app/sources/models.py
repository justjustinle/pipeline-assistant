"""The source systems' own data. This is the outside world, not our dashboard DB.

SimBase  -> stands in for Salesforce's and IFS Cloud's internal storage. We only
            ever read it through their (mock) HTTP APIs.
JobsBase -> the acquired company's jobs app database. We read it directly with a
            read-only connection, like a read replica over a VPN.

Column names follow each system's own conventions on purpose, so the sync code
has to map them, as it would in real life.
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class SimBase(DeclarativeBase):
    pass


class JobsBase(DeclarativeBase):
    pass


# --- Salesforce (sales CRM for both businesses since the acquisition) -----------

class SfAccount(SimBase):
    __tablename__ = "sf_account"
    id: Mapped[str] = mapped_column("Id", String(18), primary_key=True)
    name: Mapped[str] = mapped_column("Name", String(255))
    website: Mapped[str | None] = mapped_column("Website", String(255), nullable=True)
    business_unit: Mapped[str] = mapped_column("Business_Unit__c", String(32))  # IFS | Acquired
    system_modstamp: Mapped[datetime] = mapped_column("SystemModstamp", DateTime, index=True)


class SfOpportunity(SimBase):
    __tablename__ = "sf_opportunity"
    id: Mapped[str] = mapped_column("Id", String(18), primary_key=True)
    account_id: Mapped[str | None] = mapped_column("AccountId", String(18), nullable=True)
    name: Mapped[str] = mapped_column("Name", String(255))
    type: Mapped[str] = mapped_column("Type", String(40))  # New Business | Renewal | Upsell
    stage_name: Mapped[str] = mapped_column("StageName", String(40))
    amount: Mapped[Decimal | None] = mapped_column("Amount", Numeric(14, 2), nullable=True)
    close_date: Mapped[date | None] = mapped_column("CloseDate", Date, nullable=True)
    is_closed: Mapped[bool] = mapped_column("IsClosed", Boolean, default=False)
    system_modstamp: Mapped[datetime] = mapped_column("SystemModstamp", DateTime, index=True)


# --- IFS Cloud (IFS's own field service: customers and work orders) -------------

class IfsCustomer(SimBase):
    __tablename__ = "ifs_customer"
    customer_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A custom field some IFS admins filled in. When present, it's the best link we have.
    salesforce_account_id: Mapped[str | None] = mapped_column(String(18), nullable=True)
    changed_date: Mapped[datetime] = mapped_column(DateTime, index=True)


class IfsWorkOrder(SimBase):
    __tablename__ = "ifs_work_order"
    wo_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    customer_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    description: Mapped[str] = mapped_column(String(255))
    objstate: Mapped[str] = mapped_column(String(20))  # Released | Started | WorkDone | Finished
    sla_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    changed_date: Mapped[datetime] = mapped_column(DateTime, index=True)


class SimSettings(SimBase):
    """Chaos controls and simulator state, shared by every process via the DB."""

    __tablename__ = "sim_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    rate_429: Mapped[float] = mapped_column(Float, default=0.0)      # chance an API call is rate limited
    fail_next: Mapped[int] = mapped_column(Integer, default=0)       # next N API calls get a 429
    bad_record_rate: Mapped[float] = mapped_column(Float, default=0.15)  # chance per tick of a bad record
    outage: Mapped[str | None] = mapped_column(String(20), nullable=True)  # salesforce | ifs | jobs_app
    ticks: Mapped[int] = mapped_column(Integer, default=0)
    seeded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# --- The acquired company's jobs app (its own database) -------------------------

class JobsAppCustomer(JobsBase):
    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_name: Mapped[str] = mapped_column(String(255))
    contact_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class JobsAppJob(JobsBase):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    customer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20))  # open | in_progress | done
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, index=True)
