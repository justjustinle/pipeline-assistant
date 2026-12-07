"""One Feed per (source, entity): how to fetch it, validate it and map it to our tables.

Validation is strict on what the metrics depend on (an account for every deal, an
SLA deadline for every job, a known business unit). A record that fails goes to
quarantine with the reason; the rest of the batch carries on.
"""
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator

from app.models import Account, Deal, Job
from app.names import domain_from_email, domain_from_url
from app.sync.clients import IfsClient, JobsAppReader, SalesforceClient
from app.timeutil import parse_date, parse_dt


class RecordInvalid(ValueError):
    pass


class _In(BaseModel):
    model_config = ConfigDict(extra="ignore")

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        return None if v == "" else v


UtcDatetime = Annotated[datetime, BeforeValidator(parse_dt)]
OptUtcDatetime = Annotated[datetime | None, BeforeValidator(parse_dt)]
OptDate = Annotated[date | None, BeforeValidator(parse_date)]


# --- Salesforce -----------------------------------------------------------------

class SfAccountIn(_In):
    Id: str = Field(min_length=15)
    Name: str = Field(min_length=1)
    Website: str | None = None
    Business_Unit__c: Literal["IFS", "Acquired"]
    SystemModstamp: UtcDatetime



class SfOpportunityIn(_In):
    Id: str = Field(min_length=15)
    AccountId: str = Field(min_length=15)
    Name: str = Field(min_length=1)
    Type: str | None = None
    StageName: str
    Amount: Decimal = Field(ge=0)
    CloseDate: OptDate = None
    IsClosed: bool
    SystemModstamp: UtcDatetime
    Account: dict


    @field_validator("Account")
    @classmethod
    def _unit(cls, v):
        if not v or v.get("Business_Unit__c") not in ("IFS", "Acquired"):
            raise ValueError("Account.Business_Unit__c must be IFS or Acquired")
        return v


def sf_account_row(raw: dict) -> dict:
    r = SfAccountIn.model_validate(raw)
    return {"source_id": r.Id, "business": r.Business_Unit__c, "name": r.Name,
            "domain": domain_from_url(r.Website), "salesforce_ref": None,
            "source_updated_at": r.SystemModstamp, "raw": raw}


def sf_opportunity_row(raw: dict) -> dict:
    r = SfOpportunityIn.model_validate(raw)
    return {"source_id": r.Id, "business": r.Account["Business_Unit__c"], "account_source_id": r.AccountId,
            "name": r.Name, "type": r.Type or "Unknown", "stage": r.StageName, "amount": r.Amount,
            "close_date": r.CloseDate, "is_closed": r.IsClosed, "source_updated_at": r.SystemModstamp,
            "raw": raw}


# --- IFS Cloud ------------------------------------------------------------------

class IfsCustomerIn(_In):
    CustomerId: str = Field(min_length=1)
    Name: str = Field(min_length=1)
    Email: str | None = None
    CfSalesforceAccountId: str | None = None
    ChangedDate: UtcDatetime



class IfsWorkOrderIn(_In):
    WoNo: int
    CustomerId: str = Field(min_length=1)
    Description: str
    Objstate: str
    SlaDeadline: UtcDatetime
    CompletedDate: OptUtcDatetime = None
    ChangedDate: UtcDatetime



def ifs_customer_row(raw: dict) -> dict:
    r = IfsCustomerIn.model_validate(raw)
    return {"source_id": r.CustomerId, "business": "IFS", "name": r.Name, "domain": domain_from_email(r.Email),
            "salesforce_ref": r.CfSalesforceAccountId, "source_updated_at": r.ChangedDate, "raw": raw}


def ifs_work_order_row(raw: dict) -> dict:
    r = IfsWorkOrderIn.model_validate(raw)
    return {"source_id": str(r.WoNo), "business": "IFS", "account_source_id": r.CustomerId,
            "title": r.Description, "status": r.Objstate, "created_at": None, "sla_deadline": r.SlaDeadline,
            "completed_at": r.CompletedDate, "source_updated_at": r.ChangedDate, "raw": raw}


# --- Jobs app -------------------------------------------------------------------

class JobsCustomerIn(_In):
    id: int
    company_name: str = Field(min_length=1)
    contact_email: str | None = None
    updated_at: UtcDatetime



class JobsJobIn(_In):
    id: int
    customer_id: int
    title: str
    status: Literal["open", "in_progress", "done"]
    sla_due_at: UtcDatetime
    completed_at: OptUtcDatetime = None
    created_at: UtcDatetime
    updated_at: UtcDatetime



def jobs_customer_row(raw: dict) -> dict:
    r = JobsCustomerIn.model_validate(raw)
    return {"source_id": str(r.id), "business": "Acquired", "name": r.company_name,
            "domain": domain_from_email(r.contact_email), "salesforce_ref": None,
            "source_updated_at": r.updated_at, "raw": _jsonable(raw)}


def jobs_job_row(raw: dict) -> dict:
    r = JobsJobIn.model_validate(raw)
    return {"source_id": str(r.id), "business": "Acquired", "account_source_id": str(r.customer_id),
            "title": r.title, "status": r.status, "created_at": r.created_at, "sla_deadline": r.sla_due_at,
            "completed_at": r.completed_at, "source_updated_at": r.updated_at, "raw": _jsonable(raw)}


def _jsonable(raw: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, (datetime, date)) else v) for k, v in raw.items()}


# --- Feed -----------------------------------------------------------------------

@dataclass
class Feed:
    source: str
    entity: str
    model: type  # Account | Deal | Job
    fetch_changed: Callable[[datetime | None], Iterator[dict]]
    fetch_all_ids: Callable[[], set[str]]
    map_row: Callable[[dict], dict]
    id_of: Callable[[dict], str]

    def to_row(self, raw: dict) -> dict:
        try:
            return self.map_row(raw)
        except ValidationError as exc:
            msgs = [f"{'.'.join(str(p) for p in e['loc']) or 'record'}: {e['msg']}" for e in exc.errors()]
            raise RecordInvalid("; ".join(msgs)) from exc


def salesforce_feeds(sf: SalesforceClient) -> list[Feed]:
    return [
        Feed("salesforce", "accounts", Account,
             lambda since: sf.changed("Account", sf.ACCOUNT_FIELDS, since),
             lambda: sf.all_ids("Account"), sf_account_row, lambda r: str(r.get("Id"))),
        Feed("salesforce", "opportunities", Deal,
             lambda since: sf.changed("Opportunity", sf.OPPORTUNITY_FIELDS, since),
             lambda: sf.all_ids("Opportunity"), sf_opportunity_row, lambda r: str(r.get("Id"))),
    ]


def ifs_feeds(ifs: IfsClient) -> list[Feed]:
    cust, wo = "CustomerHandling.svc/Customers", "WorkOrderHandling.svc/WorkOrders"
    return [
        Feed("ifs_cloud", "customers", Account, lambda since: ifs.changed(cust, since),
             lambda: ifs.all_ids(cust, "CustomerId"), ifs_customer_row, lambda r: str(r.get("CustomerId"))),
        Feed("ifs_cloud", "work_orders", Job, lambda since: ifs.changed(wo, since),
             lambda: ifs.all_ids(wo, "WoNo"), ifs_work_order_row, lambda r: str(r.get("WoNo"))),
    ]


def jobs_app_feeds(reader: JobsAppReader) -> list[Feed]:
    return [
        Feed("jobs_app", "customers", Account,
             lambda since: reader.changed("customers", "id, company_name, contact_email, updated_at", since),
             lambda: reader.all_ids("customers"), jobs_customer_row, lambda r: str(r.get("id"))),
        Feed("jobs_app", "jobs", Job,
             lambda since: reader.changed(
                 "jobs", "id, customer_id, title, status, sla_due_at, completed_at, created_at, updated_at", since),
             lambda: reader.all_ids("jobs"), jobs_job_row, lambda r: str(r.get("id"))),
    ]
