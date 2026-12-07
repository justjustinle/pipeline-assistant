"""Clients for the three sources. They only read.

- Salesforce: REST query API (SOQL), following nextRecordsUrl.
- IFS Cloud: OData, following @odata.nextLink.
- Jobs app: SQL on a read-only connection, paged with a keyset on (updated_at, id).

Both HTTP clients share SourceHttp: back off on 429 and 5xx (honouring
Retry-After), retry network errors, and fail fast on other 4xx (a bad token or a
bad query won't fix itself, so retrying only hides it).
"""
import logging
import time
from collections.abc import Callable, Iterator
from datetime import datetime

import httpx
from sqlalchemy import DateTime, bindparam, text
from sqlalchemy.engine import Engine

from app.timeutil import odata_iso, parse_dt, sf_iso

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class SourceError(RuntimeError):
    pass


class SourceHttp:
    def __init__(self, client: httpx.Client, prefix: str, token: str, name: str,
                 max_retries: int = 4, sleep: Callable[[float], None] = time.sleep, max_wait: float = 30):
        self.client = client
        self.prefix = prefix.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self.name = name
        self.max_retries = max_retries
        self.sleep = sleep
        self.max_wait = max_wait
        self.retries = 0  # counted for the sync run log

    def get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.client.get(self.prefix + path, params=params, headers=self.headers)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise SourceError(f"{self.name}: network error: {exc}") from exc
                self._wait(None, attempt, f"network error {exc.__class__.__name__}")
                continue
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                self._wait(resp.headers.get("Retry-After"), attempt, f"HTTP {resp.status_code}")
                continue
            if resp.status_code >= 400:
                raise SourceError(f"{self.name}: HTTP {resp.status_code}: {resp.text[:200]}")
            return resp.json()
        raise SourceError(f"{self.name}: retries exhausted")  # pragma: no cover

    def _wait(self, retry_after: str | None, attempt: int, why: str) -> None:
        try:
            wait = float(retry_after) if retry_after else 2 ** attempt
        except ValueError:
            wait = 2 ** attempt
        wait = min(wait, self.max_wait)
        self.retries += 1
        log.warning("%s: %s, retrying in %ss (attempt %s)", self.name, why, wait, attempt + 1)
        self.sleep(wait)


class SalesforceClient:
    API = "/services/data/v60.0"
    ACCOUNT_FIELDS = "Id, Name, Website, Business_Unit__c, SystemModstamp"
    OPPORTUNITY_FIELDS = ("Id, AccountId, Name, Type, StageName, Amount, CloseDate, IsClosed, "
                          "SystemModstamp, Account.Business_Unit__c")

    def __init__(self, http: SourceHttp):
        self.http = http

    def query(self, soql: str) -> Iterator[dict]:
        data = self.http.get(f"{self.API}/query", params={"q": soql})
        while True:
            yield from data.get("records", [])
            if data.get("done", True) or not data.get("nextRecordsUrl"):
                return
            data = self.http.get(data["nextRecordsUrl"])

    def changed(self, sobject: str, fields: str, since: datetime | None) -> Iterator[dict]:
        where = f" WHERE SystemModstamp > {sf_iso(since)}" if since else ""
        yield from self.query(f"SELECT {fields} FROM {sobject}{where} ORDER BY SystemModstamp ASC, Id ASC")

    def all_ids(self, sobject: str) -> set[str]:
        return {r["Id"] for r in self.query(f"SELECT Id FROM {sobject}")}


class IfsClient:
    PREFIX = "/main/ifsapplications/projection/v1"

    def __init__(self, http: SourceHttp):
        self.http = http

    def collection(self, entity_path: str, params: dict) -> Iterator[dict]:
        data = self.http.get(f"{self.PREFIX}/{entity_path}", params=params)
        while True:
            yield from data.get("value", [])
            nxt = data.get("@odata.nextLink")
            if not nxt:
                return
            data = self.http.get(nxt)

    def changed(self, entity_path: str, since: datetime | None) -> Iterator[dict]:
        params = {"$top": "100", "$orderby": "ChangedDate"}
        if since:
            params["$filter"] = f"ChangedDate gt {odata_iso(since)}"
        yield from self.collection(entity_path, params)

    def all_ids(self, entity_path: str, key: str) -> set[str]:
        return {str(r[key]) for r in self.collection(entity_path, {"$select": key, "$top": "100"})}


class JobsAppReader:
    """Reads the jobs app's database over a read-only connection."""

    BATCH = 500

    def __init__(self, engine: Engine, available: Callable[[], bool] = lambda: True):
        self.engine = engine
        self.available = available

    def _check(self) -> None:
        if not self.available():
            raise SourceError("jobs_app: connection timed out (VPN to the read replica is down)")

    def changed(self, table: str, columns: str, since: datetime | None) -> Iterator[dict]:
        """WHERE updated_at > last_sync, paged by (updated_at, id) so no row is skipped
        when many rows share a timestamp."""
        self._check()
        last_ts, last_id = since, None
        with self.engine.connect() as conn:
            while True:
                if last_ts is None:
                    sql, params = f"SELECT {columns} FROM {table} ORDER BY updated_at, id LIMIT :n", {}
                elif last_id is None:
                    sql = f"SELECT {columns} FROM {table} WHERE updated_at > :ts ORDER BY updated_at, id LIMIT :n"
                    params = {"ts": last_ts}
                else:
                    sql = (f"SELECT {columns} FROM {table} WHERE updated_at > :ts "
                           f"OR (updated_at = :ts AND id > :id) ORDER BY updated_at, id LIMIT :n")
                    params = {"ts": last_ts, "id": last_id}
                stmt = text(sql)
                if "ts" in params:
                    stmt = stmt.bindparams(bindparam("ts", type_=DateTime))
                rows = conn.execute(stmt, {**params, "n": self.BATCH}).mappings().all()
                yield from (dict(r) for r in rows)
                if len(rows) < self.BATCH:
                    return
                last_ts, last_id = parse_dt(rows[-1]["updated_at"]), rows[-1]["id"]

    def all_ids(self, table: str) -> set[str]:
        self._check()
        with self.engine.connect() as conn:
            return {str(r[0]) for r in conn.execute(text(f"SELECT id FROM {table}"))}
