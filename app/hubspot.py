"""HubSpot CRM client: paginates, backs off on rate limits, retries server errors.

Design choice: our code calls the API directly here (not through MCP), because
the sync path is fixed and has to be predictable, testable and cheap.
"""
import json
import logging
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

DEAL_PROPERTIES = [
    "dealname",
    "dealstage",
    "amount",
    "hubspot_owner_id",
    "closedate",
    "hs_lastmodifieddate",
]
RETRY_STATUSES = {429, 500, 502, 503, 504}


class HubSpotError(RuntimeError):
    pass


class HubSpotClient:
    def __init__(
        self,
        token: str,
        base_url: str = "https://api.hubapi.com",
        http: httpx.Client | None = None,
        max_retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http or httpx.Client(timeout=20)
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._max_retries = max_retries
        self._sleep = sleep

    def _get(self, path: str, params: dict) -> dict:
        for attempt in range(self._max_retries + 1):
            resp = self._http.get(f"{self._base_url}{path}", params=params, headers=self._headers)
            if resp.status_code in RETRY_STATUSES and attempt < self._max_retries:
                wait = float(resp.headers.get("Retry-After", 2**attempt))
                log.warning("hubspot %s, retrying in %ss (attempt %s)", resp.status_code, wait, attempt + 1)
                self._sleep(wait)
                continue
            if resp.status_code >= 400:
                raise HubSpotError(f"HubSpot {resp.status_code}: {resp.text[:200]}")
            return resp.json()
        raise HubSpotError("HubSpot retries exhausted")  # pragma: no cover

    def iter_deals(self) -> Iterator[dict]:
        """Yield every deal, following HubSpot's cursor pagination."""
        after: str | None = None
        while True:
            params = {"limit": 100, "properties": ",".join(DEAL_PROPERTIES), "archived": "false"}
            if after:
                params["after"] = after
            data = self._get("/crm/v3/objects/deals", params)
            yield from data.get("results", [])
            after = data.get("paging", {}).get("next", {}).get("after")
            if not after:
                return


class SampleSource:
    """Same shape as HubSpot's API, from a local file. Lets the app run with no token."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or Path(__file__).with_name("sample_deals.json")

    def iter_deals(self) -> Iterator[dict]:
        yield from json.loads(self._path.read_text())
