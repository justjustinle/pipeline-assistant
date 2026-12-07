"""The "ask the dashboard" chatbot.

A small tool-calling loop on Claude (Haiku by default, for cost). The model never
does arithmetic on its own memory: every number it may quote comes back from a tool,
and every tool reads the same SQL views the dashboard does. So the chat and the
screen cannot disagree.

Tools:
- get_business_summary   the two cards on the screen (v_business_summary)
- get_pipeline_breakdown open pipeline per business by stage and type (v_pipeline)
- list_deals_at_risk     the at-risk table (v_deals_at_risk), filterable
- list_deals             deals by status: at risk, on track, open, won, lost (v_deal_status)
- list_jobs              jobs against SLA: open/done, on time/over (v_job_status)
- explain_deal           why one deal is at risk: its late jobs and the link used
- search_accounts        find an account by name across all three sources
- get_data_freshness     how old each source is against the 5-minute target
- get_metric_history     daily snapshots, for "is it getting better?"
- run_sql                a guarded, read-only SELECT over an allow-list of views
                         and tables, for questions the fixed tools don't cover

Guard rails: SELECT/WITH only, one statement, allow-listed tables, read-only
transaction (Postgres) or query_only (SQLite), 3s timeout, 50-row cap. A step cap
stops a looping model. Each request carries the trace ID into the logs.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import metrics
from app.config import settings
from app.timeutil import utcnow
from app.tracing import trace_id_var

log = logging.getLogger(__name__)

SNAPSHOT_METRICS = ("revenue_at_risk", "late_jobs", "unmatched_pct", "unconfirmed_exposure", "deals_at_risk")
SQL_ROW_LIMIT = 50
RESULT_CHAR_LIMIT = 12000


class AssistantUnavailable(Exception):
    pass


# --- schema the model can see (for run_sql) --------------------------------------

SQL_TABLES = {
    "v_business_summary": "one row per business (IFS, Acquired): revenue_at_risk, deals_at_risk, "
                          "unconfirmed_exposure, open_renewal_upsell, open_renewal_upsell_deals, open_jobs, "
                          "late_jobs, ops_accounts, unmatched_accounts, pending_matches",
    "v_deals_at_risk": "open Renewal/Upsell deals on accounts with a late job: deal_id, deal_source_id, business, "
                       "deal_name, type, stage, amount, close_date, sales_account_id, account_name, "
                       "risk_basis ('confirmed' counts, 'unconfirmed' = only via a pending match), late_jobs, "
                       "worst_overdue_hours",
    "v_pipeline": "open pipeline per business by type and stage: business, type, stage, deals, amount, "
                  "at_risk_deals, at_risk_amount (confirmed), unconfirmed_amount",
    "v_deal_status": "every live deal with one status: deal_id, deal_source_id, business, deal_name, type, stage, "
                     "amount, close_date, is_closed, account_name, status ('won'|'lost'|'at_risk'|"
                     "'at_risk_unconfirmed'|'on_track'), late_jobs, worst_overdue_hours",
    "v_job_status": "every live job against its SLA: job_id, source, source_id, business, title, status, "
                    "sla_deadline, completed_at, account_name, is_late (1 = over the risk threshold), sla_status "
                    "('open_on_time'|'open_over_sla'|'done_on_time'|'done_over_sla'), hours_over_sla "
                    "(negative = time to spare / finished early)",
    "v_late_job_links": "late jobs walked to sales accounts: job_id, job_business, job_title, overdue_hours, "
                        "ops_account_id, ops_account_name, sales_account_id, link_status, link_method, link_score",
    "v_jobs": "live jobs: id, source, source_id, business, account_source_id, title, status, sla_deadline, "
              "completed_at, overdue_hours (null if completed), is_late (1/0)",
    "accounts": "id, source ('salesforce'|'ifs_cloud'|'jobs_app'), source_id, business, name, domain, "
                "salesforce_ref, deleted_at",
    "deals": "id, source, source_id, business, account_source_id (-> accounts.source_id where source='salesforce'), "
             "name, type, stage, amount, close_date, is_closed, deleted_at",
    "jobs": "id, source, source_id, business, account_source_id, title, status, created_at, sla_deadline, "
            "completed_at, deleted_at",
    "account_links": "id, ops_account_id, sales_account_id (both -> accounts.id), method "
                     "('stored_id'|'email_domain'|'name'), score, status "
                     "('auto_confirmed'|'pending'|'confirmed'|'rejected'), decided_by, decided_at",
    "metric_snapshots": "day, business, metric, value, origin ('live'|'rebuilt')",
    "sync_state": "source, entity, watermark, last_success_at, last_attempt_at, last_error, last_reconciled_at",
    "sync_runs": "id, source, started_at, finished_at, status, fetched, upserted, unchanged, quarantined, "
                 "deleted, retries, error",
    "quarantine": "id, source, entity, source_id, reason, first_seen_at, last_seen_at, resolved_at",
}

FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|attach|detach|pragma|vacuum|"
    r"copy|call|do|set|reset|lock|listen|notify|execute|prepare|analyze|reindex|load|into)\b"
    r"|pg_|information_schema|sqlite_|dblink|lo_",
    re.I,
)
TABLE_REF = re.compile(r"\b(?:from|join)\s+([A-Za-z_][\w.]*)", re.I)
CTE_NAME = re.compile(r"(?:\bwith|,)\s*([A-Za-z_]\w*)\s+as\s*\(", re.I)


class SqlRejected(ValueError):
    pass


def check_sql(sql: str) -> str:
    """Return the cleaned statement, or raise SqlRejected with a reason the model can act on."""
    q = sql.strip().rstrip(";").strip()
    if not q:
        raise SqlRejected("empty query")
    if ";" in q:
        raise SqlRejected("one statement only")
    if "--" in q or "/*" in q:
        raise SqlRejected("no SQL comments")
    if not re.match(r"^(select|with)\b", q, re.I):
        raise SqlRejected("only SELECT (or WITH ... SELECT) is allowed")
    bad = FORBIDDEN.search(q)
    if bad:
        raise SqlRejected(f"'{bad.group(0)}' is not allowed in a read-only query")
    ctes = {m.lower() for m in CTE_NAME.findall(q)}
    for name in TABLE_REF.findall(q):
        n = name.lower()
        if n not in SQL_TABLES and n not in ctes:
            raise SqlRejected(f"table '{name}' is not available; use one of: {', '.join(SQL_TABLES)}")
    return q


def run_readonly_sql(session: Session, sql: str) -> dict:
    q = check_sql(sql)
    engine = session.get_bind()
    wrapped = f"SELECT * FROM ({q}) AS q LIMIT {SQL_ROW_LIMIT + 1}"
    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":
            with conn.begin() as tx:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                conn.exec_driver_sql("SET LOCAL statement_timeout = 3000")
                res = conn.execute(text(wrapped))
                cols, rows = list(res.keys()), [list(r) for r in res.fetchall()]
                tx.rollback()
        else:
            conn.exec_driver_sql("PRAGMA query_only = ON")
            try:
                res = conn.execute(text(wrapped))
                cols, rows = list(res.keys()), [list(r) for r in res.fetchall()]
            finally:
                conn.rollback()
                conn.exec_driver_sql("PRAGMA query_only = OFF")
    truncated = len(rows) > SQL_ROW_LIMIT
    return {"columns": cols, "rows": rows[:SQL_ROW_LIMIT], "row_count": min(len(rows), SQL_ROW_LIMIT),
            "truncated": truncated}


# --- the tools ---------------------------------------------------------------------

def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props),
            "additionalProperties": False}


TOOLS: list[dict] = [
    {
        "name": "get_business_summary",
        "description": "The headline numbers for both businesses (IFS and the Acquired company), exactly as the "
                       "dashboard cards show them: revenue at risk, deals at risk, exposure behind pending "
                       "matches, open renewal+upsell pipeline, open and late jobs, unmatched customer %.",
        "input_schema": _obj({}),
    },
    {
        "name": "list_deals_at_risk",
        "description": "Open Renewal/Upsell deals on accounts that have a job more than the late threshold past "
                       "SLA, largest first. basis 'confirmed' = counted in revenue at risk; 'unconfirmed' = only "
                       "linked through a match nobody has confirmed yet (not counted).",
        "input_schema": _obj({
            "business": {"type": "string", "enum": ["IFS", "Acquired", "all"]},
            "basis": {"type": "string", "enum": ["confirmed", "unconfirmed", "all"]},
            "limit": {"type": "integer", "description": "1-50"},
        }),
    },
    {
        "name": "get_pipeline_breakdown",
        "description": "Open pipeline (all open deals, any type) for one or both businesses, broken down by "
                       "stage and by deal type (New Business, Renewal, Upsell), with deal counts, amounts and the "
                       "part of each that is at risk.",
        "input_schema": _obj({"business": {"type": "string", "enum": ["IFS", "Acquired", "all"]}}),
    },
    {
        "name": "list_deals",
        "description": "Deals for one or both businesses by status, with counts, totals and win rates for every "
                       "status. status: at_risk (counted in revenue at risk), at_risk_unconfirmed (only via a "
                       "pending match), on_track (open, not at risk), open (all open), won, lost. Closed deals "
                       "come newest first, others largest first.",
        "input_schema": _obj({
            "business": {"type": "string", "enum": ["IFS", "Acquired", "all"]},
            "status": {"type": "string",
                       "enum": ["at_risk", "at_risk_unconfirmed", "on_track", "open", "won", "lost"]},
            "limit": {"type": "integer", "description": "1-50"},
        }),
    },
    {
        "name": "list_jobs",
        "description": "Service jobs against their SLA for one or both businesses, with counts per status and the "
                       "share of completed jobs that met SLA. status: open_over_sla, open_on_time, done_on_time, "
                       "done_over_sla, open, done, or late (open and over the revenue-risk threshold).",
        "input_schema": _obj({
            "business": {"type": "string", "enum": ["IFS", "Acquired", "all"]},
            "status": {"type": "string", "enum": ["open_over_sla", "open_on_time", "done_on_time",
                                                  "done_over_sla", "open", "done", "late"]},
            "limit": {"type": "integer", "description": "1-50"},
        }),
    },
    {
        "name": "explain_deal",
        "description": "Why one deal is at risk: the deal, and each late job behind it with how overdue it is, "
                       "which customer record it belongs to, and the account link (method, score, status) that "
                       "ties it to the sales account. Takes the Salesforce opportunity ID (deal_id).",
        "input_schema": _obj({"deal_id": {"type": "string"}}),
    },
    {
        "name": "search_accounts",
        "description": "Find accounts by (part of) name across Salesforce, IFS Cloud and the jobs app. For each: "
                       "source, business, domain, its links to/from other systems, open deals and late jobs.",
        "input_schema": _obj({"name": {"type": "string"}}),
    },
    {
        "name": "get_data_freshness",
        "description": "How old each source's data is against the freshness target, with the last error if any. "
                       "Use before answering 'is this up to date?' or when numbers look odd.",
        "input_schema": _obj({}),
    },
    {
        "name": "get_metric_history",
        "description": "Daily snapshots of one metric for both businesses. origin 'rebuilt' means the value was "
                       "recomputed from job timestamps rather than captured live that day.",
        "input_schema": _obj({
            "metric": {"type": "string", "enum": list(SNAPSHOT_METRICS)},
            "days": {"type": "integer", "description": "1-90"},
        }),
    },
    {
        "name": "run_sql",
        "description": "Run one read-only SELECT against the dashboard database when the other tools can't "
                       "answer. Only these tables/views exist:\n"
                       + "\n".join(f"- {k}: {v}" for k, v in SQL_TABLES.items())
                       + f"\nAt most {SQL_ROW_LIMIT} rows come back. Prefer the v_ views: they hold the business "
                         "rules. Filter deleted_at IS NULL on base tables.",
        "input_schema": _obj({"sql": {"type": "string"}}),
    },
]
for _t in TOOLS:
    _t["strict"] = True


def _clamp(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def tool_business_summary(s: Session, _: dict) -> Any:
    return {"businesses": metrics.business_summary(s), "late_after_hours": settings.late_after_hours,
            "as_of": utcnow().isoformat(timespec="seconds")}


def tool_deals_at_risk(s: Session, args: dict) -> Any:
    basis = args.get("basis") if args.get("basis") in ("confirmed", "unconfirmed") else None
    deals = metrics.deals_at_risk(s, basis)
    if args.get("business") in ("IFS", "Acquired"):
        deals = [d for d in deals if d["business"] == args["business"]]
    limit = _clamp(args.get("limit"), 1, 50, 10)
    return {"total_matching": len(deals), "total_amount": sum(d["amount"] for d in deals),
            "deals": deals[:limit]}


def tool_pipeline(s: Session, args: dict) -> Any:
    out = metrics.pipeline(s)
    if args.get("business") in ("IFS", "Acquired"):
        out = [b for b in out if b["business"] == args["business"]]
    return {"pipeline": out, "note": "open deals only; at_risk_amount counts confirmed links only"}


def _biz(args: dict) -> str | None:
    return args["business"] if args.get("business") in ("IFS", "Acquired") else None


def tool_list_deals(s: Session, args: dict) -> Any:
    counts = metrics.deal_status_counts(s)
    limit = _clamp(args.get("limit"), 1, 50, 10)
    deals = metrics.deals_by_status(s, _biz(args), args.get("status"), 2000)
    return {"counts_by_business": {k: v for k, v in counts.items() if not _biz(args) or k == _biz(args)},
            "matching": len(deals), "matching_amount": sum(d["amount"] for d in deals), "deals": deals[:limit]}


def tool_list_jobs(s: Session, args: dict) -> Any:
    counts = metrics.job_status_counts(s)
    limit = _clamp(args.get("limit"), 1, 50, 10)
    jobs = metrics.jobs_by_status(s, _biz(args), args.get("status"), 2000)
    return {"counts_by_business": {k: v for k, v in counts.items() if not _biz(args) or k == _biz(args)},
            "late_after_hours": settings.late_after_hours, "matching": len(jobs), "jobs": jobs[:limit]}


def tool_explain_deal(s: Session, args: dict) -> Any:
    deal_id = str(args.get("deal_id", "")).strip()
    deal = s.execute(text("""
        SELECT d.source_id, d.business, d.name, d.type, d.stage, d.amount, d.close_date, d.is_closed,
               a.name AS account_name
        FROM deals d LEFT JOIN accounts a ON a.source = 'salesforce' AND a.source_id = d.account_source_id
        WHERE d.source = 'salesforce' AND d.source_id = :id AND d.deleted_at IS NULL
    """), {"id": deal_id}).mappings().first()
    if not deal:
        return {"error": f"no live deal with id {deal_id!r}. Use list_deals_at_risk or search_accounts to find IDs."}
    risk = [d for d in metrics.deals_at_risk(s) if d["deal_id"] == deal_id]
    return {
        "deal": {k: (float(v) if k == "amount" and v is not None else (str(v)[:10] if k == "close_date" and v else v))
                 for k, v in dict(deal).items()},
        "at_risk": bool(risk),
        "risk_basis": risk[0]["risk_basis"] if risk else None,
        "late_jobs": metrics.late_jobs_for_deal(s, deal_id),
        "rule": f"at risk = open Renewal/Upsell on an account with a job more than {settings.late_after_hours}h "
                "past SLA; only confirmed links count toward revenue at risk",
    }


def tool_search_accounts(s: Session, args: dict) -> Any:
    name = str(args.get("name", "")).strip()
    if len(name) < 2:
        return {"error": "give at least 2 characters of the name"}
    rows = s.execute(text("""
        SELECT a.id, a.source, a.source_id, a.business, a.name, a.domain
        FROM accounts a
        WHERE a.deleted_at IS NULL AND LOWER(a.name) LIKE :q
        ORDER BY a.name, a.source LIMIT 15
    """), {"q": f"%{name.lower()}%"}).mappings().all()
    out = []
    for r in rows:
        links = s.execute(text("""
            SELECT l.method, l.score, l.status, o.name AS other_name, o.source AS other_source,
                   o.source_id AS other_source_id
            FROM account_links l
            JOIN accounts o ON o.id = CASE WHEN l.ops_account_id = :id THEN l.sales_account_id
                                           ELSE l.ops_account_id END
            WHERE (l.ops_account_id = :id OR l.sales_account_id = :id) AND l.status <> 'rejected'
        """), {"id": r["id"]}).mappings().all()
        item = {"name": r["name"], "source": r["source"], "id": r["source_id"], "business": r["business"],
                "domain": r["domain"],
                "links": [{"to": f"{x['other_source']}:{x['other_source_id']} ({x['other_name']})",
                           "method": x["method"], "score": x["score"], "status": x["status"]} for x in links]}
        if r["source"] == "salesforce":
            item["open_deals"] = [dict(name=d["name"], id=d["source_id"], type=d["type"], stage=d["stage"],
                                       amount=float(d["amount"] or 0)) for d in s.execute(text("""
                SELECT name, source_id, type, stage, amount FROM deals
                WHERE source = 'salesforce' AND account_source_id = :sid AND deleted_at IS NULL
                  AND is_closed = false ORDER BY amount DESC
            """), {"sid": r["source_id"]}).mappings().all()]
        else:
            j = s.execute(text("""
                SELECT SUM(CASE WHEN completed_at IS NULL THEN 1 ELSE 0 END) AS open_jobs,
                       SUM(is_late) AS late_jobs, MAX(overdue_hours) AS worst
                FROM v_jobs WHERE source = :src AND account_source_id = :sid
            """), {"src": r["source"], "sid": r["source_id"]}).mappings().first()
            item["open_jobs"] = int(j["open_jobs"] or 0)
            item["late_jobs"] = int(j["late_jobs"] or 0)
            item["worst_overdue_hours"] = round(float(j["worst"]), 1) if j["worst"] is not None else None
        out.append(item)
    return {"matches": out, "note": "showing up to 15" if len(out) == 15 else None}


def tool_freshness(s: Session, _: dict) -> Any:
    return {"target_minutes": settings.freshness_target_minutes, "sources": metrics.freshness(s, utcnow())}


def tool_metric_history(s: Session, args: dict) -> Any:
    metric = args.get("metric")
    if metric not in SNAPSHOT_METRICS:
        return {"error": f"metric must be one of {SNAPSHOT_METRICS}"}
    days = _clamp(args.get("days"), 1, 90, 14)
    rows = [r for r in metrics.trend(s, days, utcnow().date()) if r["metric"] == metric]
    return {"metric": metric, "days": days, "points": rows}


def tool_run_sql(s: Session, args: dict) -> Any:
    return run_readonly_sql(s, str(args.get("sql", "")))


HANDLERS: dict[str, Callable[[Session, dict], Any]] = {
    "get_business_summary": tool_business_summary,
    "list_deals_at_risk": tool_deals_at_risk,
    "get_pipeline_breakdown": tool_pipeline,
    "list_deals": tool_list_deals,
    "list_jobs": tool_list_jobs,
    "explain_deal": tool_explain_deal,
    "search_accounts": tool_search_accounts,
    "get_data_freshness": tool_freshness,
    "get_metric_history": tool_metric_history,
    "run_sql": tool_run_sql,
}


def execute_tool(session: Session, name: str, args: dict) -> tuple[str, bool]:
    """Run one tool. Returns (JSON text, is_error). Errors go back to the model, not up."""
    handler = HANDLERS.get(name)
    if handler is None:
        return json.dumps({"error": f"unknown tool {name}"}), True
    try:
        result = handler(session, args if isinstance(args, dict) else {})
        is_error = isinstance(result, dict) and "error" in result
    except SqlRejected as e:
        result, is_error = {"error": f"query rejected: {e}"}, True
    except Exception as e:  # a bad SQL query from the model, mostly
        session.rollback()
        log.warning("tool failed", extra={"event": {"tool": name, "error": str(e)[:300]}})
        result, is_error = {"error": f"{type(e).__name__}: {str(e).splitlines()[0][:300]}"}, True
    body = json.dumps(result, default=str)
    if len(body) > RESULT_CHAR_LIMIT:
        body = body[:RESULT_CHAR_LIMIT] + '..."[truncated: narrow the question]"'
    return body, is_error


# --- the loop ----------------------------------------------------------------------

SYSTEM = f"""You answer questions from executives about the revenue-at-risk dashboard for IFS and the \
company it acquired. The two businesses are always reported side by side, never added together unless asked.

Definitions:
- Revenue at risk: open Renewal and Upsell deal value on sales accounts that have a service job more than \
{settings.late_after_hours} hours past its SLA. Only confirmed account links count (auto_confirmed or confirmed by a person).
- Unconfirmed exposure: the same, but reached only through a pending match. Not counted; mention it as \
"would add $X if confirmed".
- Unmatched %: share of service customers (IFS Cloud / jobs app) with no confirmed link to a Salesforce account.
- Data should be no more than {settings.freshness_target_minutes} minutes old.

Rules:
- Every number you state must come from a tool result in this conversation. Never estimate or recall numbers.
- Prefer the specific tools; use run_sql only when they can't answer. If a query is rejected, fix it and retry once.
- If a tool shows a source is stale, say so next to the numbers it affects.
- Be brief: lead with the answer, then at most a few bullets. Use $ with thousands separators. \
Name deals and accounts, and give deal IDs when useful.
- You can only read data. If asked to change something, say where in the app a person can do it \
(match review page for links, operations page for syncs)."""


def get_llm():
    if not settings.anthropic_api_key:
        raise AssistantUnavailable("ANTHROPIC_API_KEY is not set")
    import anthropic

    return anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=60, max_retries=2)


def _block_text(content) -> str:
    return "\n".join(b.text for b in content if getattr(b, "type", None) == "text").strip()


def ask(session: Session, question: str, history: list[dict] | None = None, llm=None) -> dict:
    """Answer one question. history is earlier [{role, content}] text turns from the chat box."""
    llm = llm or get_llm()
    messages: list[dict] = []
    for turn in (history or [])[-8:]:
        if turn.get("role") in ("user", "assistant") and str(turn.get("content", "")).strip():
            messages.append({"role": turn["role"], "content": str(turn["content"])[:4000]})
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    messages.append({"role": "user", "content": question})

    calls: list[dict] = []
    usage = {"input_tokens": 0, "output_tokens": 0}
    answer, stop = "", None
    for step in range(settings.assistant_max_steps):
        response = llm.messages.create(
            model=settings.assistant_model,
            max_tokens=4096,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": settings.assistant_effort},
            cache_control={"type": "ephemeral"},
        )
        u = getattr(response, "usage", None)
        if u is not None:
            usage["input_tokens"] += getattr(u, "input_tokens", 0) or 0
            usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0
        stop = response.stop_reason
        if stop == "refusal":
            answer = "I can't help with that one. Try asking about revenue at risk, deals, accounts or data freshness."
            break
        if stop != "tool_use":
            answer = _block_text(response.content)
            if stop == "max_tokens":
                answer += "\n\n(Answer cut short. Ask a narrower question.)"
            break
        # Keep the whole assistant turn (thinking blocks included) and answer every tool call in one message.
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if getattr(block, "type", None) != "tool_use":
                continue
            body, is_error = execute_tool(session, block.name, block.input)
            calls.append({"tool": block.name, "input": block.input, "error": is_error,
                          "preview": body[:600]})
            log.info("assistant tool", extra={"event": {"step": step, "tool": block.name, "error": is_error}})
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": body,
                            **({"is_error": True} if is_error else {})})
        messages.append({"role": "user", "content": results})
    else:
        answer = "I ran out of steps before finishing. Try a more specific question."
        stop = "max_steps"

    log.info("assistant answered", extra={"event": {"tools": [c["tool"] for c in calls], "stop": stop, **usage}})
    return {"answer": answer or "(no answer)", "tool_calls": calls, "stop_reason": stop,
            "model": settings.assistant_model, "usage": usage, "trace_id": trace_id_var.get()}
