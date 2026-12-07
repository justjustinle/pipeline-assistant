"""The chatbot: its tools read the same views as the screen, the SQL tool can't write,
and the loop behaves. Claude is replaced by a scripted fake, so no key or network."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app import assistant, metrics
from app.main import app, get_llm


def text_block(t):
    return SimpleNamespace(type="text", text=t)


def tool_call(name, args, id_="tu_1"):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=args)


def reply(*blocks, stop=None):
    stop = stop or ("tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn")
    return SimpleNamespace(content=list(blocks), stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=100, output_tokens=20))


class FakeClaude:
    """Plays back scripted responses and records every request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.messages = self

    def create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        return self.responses.pop(0)


def tool_results(request):
    """The tool_result blocks in the last user turn of a request, parsed."""
    return [{**r, "content": json.loads(r["content"])} for r in request["messages"][-1]["content"]]


# --- the loop ------------------------------------------------------------------------

def test_tool_result_is_the_view_numbers(seeded):
    fake = FakeClaude(reply(tool_call("get_business_summary", {})), reply(text_block("IFS has $X at risk.")))
    with seeded.dashboard_session() as s:
        out = assistant.ask(s, "how much is at risk?", llm=fake)
        expected = metrics.business_summary(s)
    assert out["answer"] == "IFS has $X at risk."
    assert [c["tool"] for c in out["tool_calls"]] == ["get_business_summary"]
    assert out["usage"] == {"input_tokens": 200, "output_tokens": 40}
    sent = tool_results(fake.requests[1])[0]
    assert sent["tool_use_id"] == "tu_1" and "is_error" not in sent
    assert sent["content"]["businesses"] == expected
    # the model, tools and guard rails go on every request
    req = fake.requests[0]
    assert req["model"] == "claude-haiku-5-5"
    assert {t["name"] for t in req["tools"]} == set(assistant.HANDLERS)
    assert all(t["strict"] and t["input_schema"]["additionalProperties"] is False for t in req["tools"])


def test_parallel_tool_calls_answered_in_one_message(seeded):
    fake = FakeClaude(
        reply(tool_call("get_data_freshness", {}, "a"), tool_call("list_deals_at_risk",
              {"business": "all", "basis": "all", "limit": 3}, "b")),
        reply(text_block("done")))
    with seeded.dashboard_session() as s:
        assistant.ask(s, "q", llm=fake)
    results = tool_results(fake.requests[1])
    assert [r["tool_use_id"] for r in results] == ["a", "b"]
    assert {f["source"] for f in results[0]["content"]["sources"]} == {"salesforce", "ifs_cloud", "jobs_app"}
    assert len(results[1]["content"]["deals"]) <= 3


def test_history_is_passed_and_trimmed(seeded):
    fake = FakeClaude(reply(text_block("ok")))
    history = [{"role": "assistant", "content": "orphan"}] + [
        {"role": r, "content": f"m{i}"} for i, r in enumerate(["user", "assistant"] * 6)]
    with seeded.dashboard_session() as s:
        assistant.ask(s, "now?", history=history, llm=fake)
    msgs = fake.requests[0]["messages"]
    assert msgs[0]["role"] == "user" and msgs[-1] == {"role": "user", "content": "now?"}
    assert len(msgs) <= 9


def test_step_cap_stops_a_looping_model(seeded):
    fake = FakeClaude(*[reply(tool_call("get_data_freshness", {}, f"t{i}")) for i in range(10)])
    with seeded.dashboard_session() as s:
        out = assistant.ask(s, "loop", llm=fake)
    assert out["stop_reason"] == "max_steps"
    assert len(fake.requests) == 6


def test_refusal_and_max_tokens(seeded):
    with seeded.dashboard_session() as s:
        out = assistant.ask(s, "x", llm=FakeClaude(reply(stop="refusal")))
        assert out["stop_reason"] == "refusal" and "can't help" in out["answer"]
        out = assistant.ask(s, "x", llm=FakeClaude(reply(text_block("partial"), stop="max_tokens")))
        assert out["answer"].startswith("partial") and "cut short" in out["answer"]


def test_tool_errors_go_back_to_the_model(seeded):
    fake = FakeClaude(reply(tool_call("run_sql", {"sql": "SELECT nope FROM deals"}, "a"),
                            tool_call("explain_deal", {"deal_id": "006NOPE"}, "b"),
                            tool_call("no_such_tool", {}, "c")),
                      reply(text_block("sorry")))
    with seeded.dashboard_session() as s:
        out = assistant.ask(s, "x", llm=fake)
    results = tool_results(fake.requests[1])
    assert all(r["is_error"] for r in results)
    assert "no live deal" in results[1]["content"]["error"]
    assert [c["error"] for c in out["tool_calls"]] == [True, True, True]


# --- the tools -----------------------------------------------------------------------

def test_explain_deal_matches_the_at_risk_table(seeded):
    with seeded.dashboard_session() as s:
        deals = metrics.deals_at_risk(s)
        assert deals, "the seeded world should have something at risk"
        d = deals[0]
        out = json.loads(assistant.execute_tool(s, "explain_deal", {"deal_id": d["deal_id"]})[0])
    assert out["at_risk"] and out["risk_basis"] == d["risk_basis"]
    assert out["deal"]["amount"] == d["amount"]
    assert len(out["late_jobs"]) == d["late_jobs"]
    assert all(j["overdue_hours"] > 48 for j in out["late_jobs"])


def test_list_deals_filters(seeded):
    with seeded.dashboard_session() as s:
        everything = metrics.deals_at_risk(s)
        out = json.loads(assistant.execute_tool(
            s, "list_deals_at_risk", {"business": "Acquired", "basis": "confirmed", "limit": 50})[0])
    want = [d for d in everything if d["business"] == "Acquired" and d["risk_basis"] == "confirmed"]
    assert out["total_matching"] == len(want)
    assert out["total_amount"] == pytest.approx(sum(d["amount"] for d in want))


def test_search_accounts_shows_links_and_jobs(seeded):
    with seeded.dashboard_session() as s:
        name = s.execute(text("SELECT name FROM accounts WHERE source = 'ifs_cloud' LIMIT 1")).scalar()
        out = json.loads(assistant.execute_tool(s, "search_accounts", {"name": name[:6]})[0])
        too_short = json.loads(assistant.execute_tool(s, "search_accounts", {"name": "a"})[0])
    sources = {m["source"] for m in out["matches"]}
    assert "ifs_cloud" in sources
    ifs = next(m for m in out["matches"] if m["source"] == "ifs_cloud")
    assert "late_jobs" in ifs and isinstance(ifs["links"], list)
    assert "error" in too_short


def test_pipeline_tool_filters_by_company(seeded):
    with seeded.dashboard_session() as s:
        out = json.loads(assistant.execute_tool(s, "get_pipeline_breakdown", {"business": "Acquired"})[0])
        assert [p["business"] for p in out["pipeline"]] == ["Acquired"]
        assert out["pipeline"] == [p for p in metrics.pipeline(s) if p["business"] == "Acquired"]


def test_deal_and_job_status_tools(seeded):
    with seeded.dashboard_session() as s:
        lost = json.loads(assistant.execute_tool(s, "list_deals", {"business": "IFS", "status": "lost", "limit": 3})[0])
        jobs = json.loads(assistant.execute_tool(s, "list_jobs", {"business": "all", "status": "done_on_time",
                                                                   "limit": 2})[0])
        counts = metrics.deal_status_counts(s)
    assert list(lost["counts_by_business"]) == ["IFS"]
    assert lost["matching"] == counts["IFS"]["lost"]["deals"] and len(lost["deals"]) <= 3
    assert all(d["status"] == "lost" for d in lost["deals"])
    assert set(jobs["counts_by_business"]) == {"IFS", "Acquired"}
    assert all(j["sla_status"] == "done_on_time" for j in jobs["jobs"])


def test_metric_history(seeded):
    with seeded.dashboard_session() as s:
        out = json.loads(assistant.execute_tool(s, "get_metric_history", {"metric": "late_jobs", "days": 7})[0])
    assert out["points"] and {p["metric"] for p in out["points"]} == {"late_jobs"}


# --- the SQL guard -------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "DELETE FROM deals",
    "UPDATE deals SET amount = 0",
    "SELECT 1; DROP TABLE deals",
    "WITH x AS (DELETE FROM deals RETURNING *) SELECT * FROM x",
    "SELECT * FROM sync_locks",
    "SELECT * FROM sqlite_master",
    "SELECT pg_sleep(10)",
    "SELECT * FROM deals -- sneaky",
    "SELECT * INTO copy FROM deals",
    "PRAGMA query_only = OFF",
])
def test_sql_guard_rejects(sql):
    with pytest.raises(assistant.SqlRejected):
        assistant.check_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT business, revenue_at_risk FROM v_business_summary",
    "select a.name, count(*) from v_late_job_links x join accounts a on a.id = x.ops_account_id group by a.name;",
    "WITH big AS (SELECT * FROM v_deals_at_risk WHERE amount > 1000) SELECT COUNT(*) FROM big",
    "SELECT d.name FROM deals d WHERE d.stage = 'updated' AND d.deleted_at IS NULL",
])
def test_sql_guard_allows(sql):
    assistant.check_sql(sql)


def test_run_sql_matches_view_and_caps_rows(seeded):
    with seeded.dashboard_session() as s:
        out = json.loads(assistant.execute_tool(
            s, "run_sql", {"sql": "SELECT business, revenue_at_risk FROM v_business_summary ORDER BY business"})[0])
        assert {r[0]: float(r[1]) for r in out["rows"]} == {
            b["business"]: b["revenue_at_risk"] for b in metrics.business_summary(s)}
        many = json.loads(assistant.execute_tool(s, "run_sql", {"sql": "SELECT id FROM jobs"})[0])
        assert many["row_count"] == assistant.SQL_ROW_LIMIT and many["truncated"]


def test_sql_connection_is_read_only_even_past_the_guard(seeded, monkeypatch):
    monkeypatch.setattr(assistant, "check_sql", lambda q: q)
    with seeded.dashboard_session() as s:
        before = s.execute(text("SELECT COUNT(*) FROM deals")).scalar()
        with pytest.raises(Exception):
            # wrapped as a subquery, a write is not even valid SQL; on its own it is blocked read-only
            assistant.run_readonly_sql(s, "DELETE FROM deals")
        s.rollback()
        assert s.execute(text("SELECT COUNT(*) FROM deals")).scalar() == before
    # and the pooled connection is writable again afterwards
    with seeded.dashboard.begin() as conn:
        conn.execute(text("UPDATE deals SET stage = stage"))


# --- the endpoint --------------------------------------------------------------------

def test_ask_is_503_without_a_key(client):
    app.dependency_overrides[get_llm] = lambda: None
    assert client.get("/api/ask/status").json()["enabled"] is False
    r = client.post("/api/ask", json={"question": "hi"})
    assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_ask_endpoint(client, seeded):
    fake = FakeClaude(reply(tool_call("get_business_summary", {})), reply(text_block("**$1** at risk")))
    app.dependency_overrides[get_llm] = lambda: fake
    assert client.get("/api/ask/status").json()["enabled"] is True
    r = client.post("/api/ask", json={"question": "at risk?", "history": []})
    body = r.json()
    assert r.status_code == 200 and body["answer"] == "**$1** at risk"
    assert body["tool_calls"][0]["tool"] == "get_business_summary"
    assert body["trace_id"] == r.headers["X-Trace-Id"]
    assert client.post("/api/ask", json={"question": ""}).status_code == 422
