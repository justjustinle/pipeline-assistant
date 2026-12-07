"""The mock APIs behave like the real ones in the ways our sync depends on."""
from fastapi.testclient import TestClient

from app.sources.mock_api import SF_PAGE_SIZE, create_mock_app
from app.sources.simulator import get_settings

SF = "/salesforce/services/data/v60.0/query"
SF_AUTH = {"Authorization": "Bearer sim-salesforce-token"}
IFS = "/ifs/main/ifsapplications/projection/v1/WorkOrderHandling.svc/WorkOrders"
IFS_AUTH = {"Authorization": "Bearer sim-ifs-token"}


def test_salesforce_query_pages_with_next_records_url(seeded):
    c = TestClient(create_mock_app(seeded.sim_session))
    first = c.get(SF, params={"q": "SELECT Id, Name FROM Opportunity"}, headers=SF_AUTH).json()
    assert first["totalSize"] > SF_PAGE_SIZE and first["done"] is False
    assert first["records"][0]["attributes"]["type"] == "Opportunity"
    ids = [r["Id"] for r in first["records"]]
    page = first
    while not page["done"]:
        page = c.get("/salesforce" + page["nextRecordsUrl"], headers=SF_AUTH).json()
        ids += [r["Id"] for r in page["records"]]
    assert len(ids) == len(set(ids)) == first["totalSize"]


def test_salesforce_rejects_bad_token_and_unknown_fields(seeded):
    c = TestClient(create_mock_app(seeded.sim_session))
    r = c.get(SF, params={"q": "SELECT Id FROM Account"}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()[0]["errorCode"] == "INVALID_SESSION_ID"
    r = c.get(SF, params={"q": "SELECT Id, Secret__c FROM Account"}, headers=SF_AUTH)
    assert r.status_code == 400 and r.json()[0]["errorCode"] == "INVALID_FIELD"


def test_ifs_odata_filter_and_next_link(seeded):
    c = TestClient(create_mock_app(seeded.sim_session))
    allrows, url, params = [], IFS, {"$top": "40"}
    while url:
        page = c.get("/ifs" + url if not url.startswith("/ifs") else url, params=params, headers=IFS_AUTH).json()
        allrows += page["value"]
        url, params = page.get("@odata.nextLink"), None
    assert len({r["WoNo"] for r in allrows}) == len(allrows) > 40
    latest = max(r["ChangedDate"] for r in allrows)
    newer = c.get(IFS, params={"$filter": f"ChangedDate gt {latest}"}, headers=IFS_AUTH).json()
    assert newer["value"] == []


def test_chaos_rate_limit_then_recovers(seeded):
    with seeded.sim_session() as s:
        get_settings(s).fail_next = 1
        s.commit()
    c = TestClient(create_mock_app(seeded.sim_session))
    r = c.get(SF, params={"q": "SELECT Id FROM Account"}, headers=SF_AUTH)
    assert r.status_code == 429 and r.headers["Retry-After"] == "1"
    assert c.get(SF, params={"q": "SELECT Id FROM Account"}, headers=SF_AUTH).status_code == 200
