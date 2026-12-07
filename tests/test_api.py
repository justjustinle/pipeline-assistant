"""The HTTP surface: pages, data endpoints, review decisions, ops controls."""
import pytest


def test_pages_are_served(client):
    for path in ("/", "/review", "/ops", "/static/app.css", "/static/common.js"):
        assert client.get(path).status_code == 200, path


def test_freshness_is_503_before_any_sync(client):
    r = client.get("/health/freshness")
    assert r.status_code == 503 and r.json()["status"] == "stale"


def test_cycle_then_summary(client, monkeypatch):
    monkeypatch.setattr("app.sync.clients.time.sleep", lambda s: None)
    out = client.post("/api/cycle").json()
    assert "seeded" in out["simulator"]
    assert {v["status"] for v in out["sync"].values()} == {"ok"}
    s = client.get("/api/summary").json()
    assert [b["business"] for b in s["businesses"]] == ["IFS", "Acquired"]
    assert {f["status"] for f in s["freshness"]} == {"ok"}
    assert client.get("/health/freshness").status_code == 200
    assert isinstance(client.get("/api/at-risk").json(), list)
    assert client.get("/api/trend").json()


def test_review_decision_flow(client):
    client.post("/api/cycle")
    pending = client.get("/api/links?status=pending").json()
    assert pending
    r = client.post(f"/api/links/{pending[0]['id']}/decision", json={"decision": "confirm", "reviewer": "sam"})
    assert r.json()["status"] == "confirmed"
    confirmed = client.get("/api/links?status=confirmed").json()
    assert confirmed[0]["decided_by"] == "sam"
    assert client.post("/api/links/999999/decision", json={"decision": "confirm"}).status_code == 404


def test_chaos_controls_and_ops(client):
    client.post("/api/cycle")
    assert client.post("/api/sim/chaos", json={"outage": "ifs"}).json()["outage"] == "ifs"
    out = client.post("/api/cycle").json()
    assert out["sync"]["ifs_cloud"]["status"] == "failed"
    ops = client.get("/api/ops").json()
    assert ops["chaos"]["outage"] == "ifs" and ops["runs"]
    assert client.post("/api/sim/chaos", json={"outage": "nowhere"}).status_code == 422


def test_reset_needs_admin_key_when_set(client, monkeypatch):
    monkeypatch.setattr("app.main.settings.admin_key", "s3cret")
    assert client.post("/api/sim/reset").status_code == 401


@pytest.mark.parametrize("path", ["/api/reconcile", "/api/rebuild-history"])
def test_maintenance_endpoints(client, path):
    client.post("/api/cycle")
    assert client.post(path).status_code == 200


def test_pipeline_endpoint(client):
    client.post("/api/cycle")
    rows = client.get("/api/pipeline").json()
    assert [r["business"] for r in rows] == ["IFS", "Acquired"]
    assert all(r["total"]["deals"] > 0 and r["by_stage"] and r["by_type"] for r in rows)


def test_deals_and_jobs_endpoints(client):
    client.post("/api/cycle")
    r = client.get("/api/deals?business=Acquired&status=won").json()
    assert set(r["counts"]) == {"IFS", "Acquired"}
    assert r["deals"] and {d["business"] for d in r["deals"]} == {"Acquired"}
    assert {d["status"] for d in r["deals"]} == {"won"}
    opens = client.get("/api/deals?business=IFS&status=open").json()["deals"]
    assert {d["status"] for d in opens} <= {"at_risk", "at_risk_unconfirmed", "on_track"}
    j = client.get("/api/jobs?business=IFS&status=late").json()
    assert all(x["is_late"] and x["business"] == "IFS" for x in j["jobs"])
    assert client.get("/api/deals?status=bogus").status_code == 422
    assert client.get("/api/jobs?business=Nope").status_code == 422
