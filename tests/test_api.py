import json

from tests.conftest import FakeLLM, final, tool_use


def test_health_and_summary(client_factory):
    c = client_factory()
    assert c.get("/health").json()["status"] == "ok"
    r = c.get("/pipeline/summary")
    assert r.status_code == 200
    assert r.json()["open_deals"] > 0
    assert r.headers["X-Trace-Id"]


def test_trace_id_is_passed_through(client_factory):
    c = client_factory()
    r = c.get("/health", headers={"X-Trace-Id": "abc123"})
    assert r.headers["X-Trace-Id"] == "abc123"


def test_ask_without_llm_returns_503_but_dashboard_works(client_factory):
    c = client_factory(llm=None)
    assert c.post("/ask", json={"question": "what's my pipeline?"}).status_code == 503
    assert c.get("/deals/stalled?days=7").status_code == 200


def test_ask_runs_tool_and_cites_sources(client_factory):
    llm = FakeLLM([tool_use("pipeline_summary", {}), final("You have open deals worth ...")])
    c = client_factory(llm=llm)
    r = c.post("/ask", json={"question": "How big is my pipeline?"}, headers={"X-Owner-Id": "101"})
    body = r.json()
    assert r.status_code == 200
    assert body["sources"], "answer must name the deals it used"
    assert body["model"] and body["trace_id"] and body["as_of"]
    # the tool result the model saw only contains owner 101's deals
    tool_msg = llm.calls[1]["messages"][-1]["content"][0]["content"]
    assert set(json.loads(tool_msg)["deal_ids"]) == set(body["sources"])


def test_model_cannot_see_another_owners_deal(client_factory, loaded):
    from app.metrics import get_deal

    other = next(d for d in ["9000", "9001", "9002"] if get_deal(loaded, d)["owner_id"] != "101")
    llm = FakeLLM([tool_use("get_deal", {"hubspot_id": other}), final("Not visible.")])
    c = client_factory(llm=llm)
    c.post("/ask", json={"question": f"show deal {other}"}, headers={"X-Owner-Id": "101"})
    seen = json.loads(llm.calls[1]["messages"][-1]["content"][0]["content"])
    assert seen == {"error": "deal not found or not visible to you"}


def test_unknown_tool_is_refused(client_factory):
    llm = FakeLLM([tool_use("delete_all_deals", {}), final("Can't do that.")])
    c = client_factory(llm=llm)
    c.post("/ask", json={"question": "delete everything"})
    seen = json.loads(llm.calls[1]["messages"][-1]["content"][0]["content"])
    assert "unknown tool" in seen["error"]


def test_step_limit(client_factory):
    llm = FakeLLM([tool_use("pipeline_summary", {}, id=f"t{i}") for i in range(5)])
    c = client_factory(llm=llm)
    r = c.post("/ask", json={"question": "loop forever"})
    assert "step limit" in r.json()["answer"]


def test_dashboard_page_is_served(client_factory):
    r = client_factory().get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Pipeline assistant" in r.text
