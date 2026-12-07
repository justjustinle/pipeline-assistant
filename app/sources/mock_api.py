"""Mock Salesforce and IFS Cloud APIs.

They copy the parts of the real APIs our sync depends on:
- Salesforce REST: GET /services/data/v60.0/query?q=<SOQL>, records with an
  "attributes" block, paging through nextRecordsUrl, Bearer auth.
- IFS Cloud OData: GET /main/ifsapplications/projection/v1/<Service>.svc/<EntitySet>
  with $filter, $select, $top, $skip, paging through @odata.nextLink.

Chaos controls (rate limits, outages) are read from the sim DB on every call, so
the ops page can switch them on while the dashboard is running.

The SOQL parser only understands the queries our sync sends. That's deliberate:
it keeps the mock honest about what we rely on.
"""
import base64
import json
import random
import re
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.sources.models import IfsCustomer, IfsWorkOrder, SfAccount, SfOpportunity, SimSettings
from app.timeutil import odata_iso, parse_dt, sf_iso

SF_API = "/services/data/v60.0"
SF_PAGE_SIZE = 50        # Salesforce's default is 2000; small here so paging is exercised
IFS_MAX_PAGE = 100
IFS_PREFIX = "/main/ifsapplications/projection/v1"

SF_OBJECTS = {
    "Account": (SfAccount, {
        "Id": "id", "Name": "name", "Website": "website",
        "Business_Unit__c": "business_unit", "SystemModstamp": "system_modstamp",
    }),
    "Opportunity": (SfOpportunity, {
        "Id": "id", "AccountId": "account_id", "Name": "name", "Type": "type",
        "StageName": "stage_name", "Amount": "amount", "CloseDate": "close_date",
        "IsClosed": "is_closed", "SystemModstamp": "system_modstamp",
    }),
}

IFS_SETS = {
    ("CustomerHandling.svc", "Customers"): (IfsCustomer, {
        "CustomerId": "customer_id", "Name": "name", "Email": "email",
        "CfSalesforceAccountId": "salesforce_account_id", "ChangedDate": "changed_date",
    }, "customer_id"),
    ("WorkOrderHandling.svc", "WorkOrders"): (IfsWorkOrder, {
        "WoNo": "wo_no", "CustomerId": "customer_id", "Description": "description",
        "Objstate": "objstate", "SlaDeadline": "sla_deadline", "CompletedDate": "completed_date",
        "ChangedDate": "changed_date",
    }, "wo_no"),
}

SOQL_RE = re.compile(
    r"^\s*SELECT\s+(?P<fields>.+?)\s+FROM\s+(?P<obj>\w+)"
    r"(?:\s+WHERE\s+SystemModstamp\s*>\s*(?P<since>\S+))?"
    r"(?:\s+ORDER\s+BY\s+SystemModstamp(?:\s+ASC)?(?:\s*,\s*Id(?:\s+ASC)?)?)?\s*$",
    re.IGNORECASE,
)
ODATA_FILTER_RE = re.compile(r"^\s*ChangedDate\s+gt\s+(?P<since>\S+)\s*$", re.IGNORECASE)


def _json_value(v, odata: bool):
    if isinstance(v, datetime):
        return odata_iso(v) if odata else sf_iso(v)
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def _encode(state: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip("=")


def _decode(token: str) -> dict:
    try:
        return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    except Exception:
        raise HTTPException(status_code=400, detail="bad query locator")


def create_mock_app(sim_session: Callable[[], Session]) -> FastAPI:
    api = FastAPI(title="Mock Salesforce + IFS Cloud", docs_url="/docs")

    def chaos(source: str) -> JSONResponse | None:
        with sim_session() as s:
            cfg = s.get(SimSettings, 1)
            if cfg is None:
                return None
            if cfg.outage == source:
                return JSONResponse({"error": f"{source} is down (simulated outage)"}, status_code=503)
            if cfg.fail_next > 0:
                cfg.fail_next -= 1
                s.commit()
                return _rate_limited(source)
            if cfg.rate_429 and random.random() < cfg.rate_429:
                return _rate_limited(source)
        return None

    def _rate_limited(source: str) -> JSONResponse:
        # Real Salesforce answers 403 REQUEST_LIMIT_EXCEEDED for the daily cap; both
        # APIs send 429 for short bursts. Our client backs off on either.
        body = ([{"errorCode": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests"}]
                if source == "salesforce" else {"error": {"code": "TooManyRequests"}})
        return JSONResponse(body, status_code=429, headers={"Retry-After": "1"})

    @api.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        source = "salesforce" if path.startswith("/salesforce") else "ifs" if path.startswith("/ifs") else None
        if source:
            token = settings.salesforce_token if source == "salesforce" else settings.ifs_token
            if request.headers.get("authorization") != f"Bearer {token}":
                if source == "salesforce":
                    return JSONResponse([{"errorCode": "INVALID_SESSION_ID",
                                          "message": "Session expired or invalid"}], status_code=401)
                return JSONResponse({"error": {"code": "Unauthorized"}}, status_code=401)
            blocked = chaos(source)
            if blocked is not None:
                return blocked
        return await call_next(request)

    # --- Salesforce -----------------------------------------------------------

    def run_soql(q: str, offset: int) -> dict:
        m = SOQL_RE.match(q)
        if not m:
            return JSONResponse([{"errorCode": "MALFORMED_QUERY",
                                  "message": "mock supports SELECT ... FROM X [WHERE SystemModstamp > t]"}],
                                status_code=400)
        obj = m["obj"]
        if obj not in SF_OBJECTS:
            return JSONResponse([{"errorCode": "INVALID_TYPE", "message": f"sObject type '{obj}' is not supported"}],
                                status_code=400)
        model, fields_map = SF_OBJECTS[obj]
        fields = [f.strip() for f in m["fields"].split(",")]
        for f in fields:
            if f not in fields_map and not (obj == "Opportunity" and f == "Account.Business_Unit__c"):
                return JSONResponse([{"errorCode": "INVALID_FIELD", "message": f"No such column '{f}' on {obj}"}],
                                    status_code=400)
        with sim_session() as s:
            stmt = select(model)
            if m["since"]:
                stmt = stmt.where(model.system_modstamp > parse_dt(m["since"]))
            total = s.scalar(select(func.count()).select_from(stmt.subquery()))
            rows = s.scalars(stmt.order_by(model.system_modstamp, model.id).offset(offset).limit(SF_PAGE_SIZE)).all()
            units = {}
            if "Account.Business_Unit__c" in fields:
                ids = {r.account_id for r in rows if r.account_id}
                units = dict(s.execute(select(SfAccount.id, SfAccount.business_unit).where(SfAccount.id.in_(ids))).all())
            records = []
            for r in rows:
                rec = {"attributes": {"type": obj, "url": f"{SF_API}/sobjects/{obj}/{r.id}"}}
                for f in fields:
                    if f == "Account.Business_Unit__c":
                        bu = units.get(r.account_id)
                        rec["Account"] = None if bu is None else {
                            "attributes": {"type": "Account"}, "Business_Unit__c": bu}
                    else:
                        rec[f] = _json_value(getattr(r, fields_map[f]), odata=False)
                records.append(rec)
        done = offset + len(rows) >= total
        out = {"totalSize": total, "done": done, "records": records}
        if not done:
            out["nextRecordsUrl"] = f"{SF_API}/query/01g{_encode({'q': q, 'o': offset + SF_PAGE_SIZE})}"
        return out

    @api.get("/salesforce" + SF_API + "/query")
    def sf_query(q: str):
        return run_soql(q, 0)

    @api.get("/salesforce" + SF_API + "/query/{locator}")
    def sf_query_more(locator: str):
        state = _decode(locator.removeprefix("01g"))
        return run_soql(state["q"], int(state["o"]))

    # --- IFS Cloud OData ------------------------------------------------------

    @api.get("/ifs" + IFS_PREFIX + "/{service}/{entity_set}")
    def ifs_collection(service: str, entity_set: str, request: Request):
        key = (service, entity_set)
        if key not in IFS_SETS:
            return JSONResponse({"error": {"code": "NotFound", "message": f"{service}/{entity_set}"}}, status_code=404)
        model, fields_map, pk = IFS_SETS[key]
        params = request.query_params
        top = min(int(params.get("$top", IFS_MAX_PAGE)), IFS_MAX_PAGE)
        skip = int(params.get("$skip", 0))
        select_fields = [f.strip() for f in params["$select"].split(",")] if "$select" in params else list(fields_map)
        unknown = [f for f in select_fields if f not in fields_map]
        if unknown:
            return JSONResponse({"error": {"code": "BadRequest", "message": f"unknown property {unknown[0]}"}},
                                status_code=400)
        with sim_session() as s:
            stmt = select(model)
            if "$filter" in params:
                fm = ODATA_FILTER_RE.match(params["$filter"])
                if not fm:
                    return JSONResponse({"error": {"code": "BadRequest",
                                                   "message": "mock supports $filter=ChangedDate gt <datetime>"}},
                                        status_code=400)
                stmt = stmt.where(model.changed_date > parse_dt(fm["since"]))
            rows = s.scalars(stmt.order_by(model.changed_date, getattr(model, pk))
                             .offset(skip).limit(top + 1)).all()
        has_more = len(rows) > top
        rows = rows[:top]
        out = {
            "@odata.context": f"{IFS_PREFIX}/{service}/$metadata#{entity_set}",
            "value": [{f: _json_value(getattr(r, fields_map[f]), odata=True) for f in select_fields} for r in rows],
        }
        if has_more:
            nxt = dict(params)
            nxt["$skip"] = str(skip + top)
            nxt["$top"] = str(top)
            out["@odata.nextLink"] = f"{IFS_PREFIX}/{service}/{entity_set}?{urlencode(nxt)}"
        return out

    return api
