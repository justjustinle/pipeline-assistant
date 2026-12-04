"""Pipeline assistant: an LLM with three read-only tools.

Guardrails live in code, not the prompt:
- Tools are read-only and allowlisted; there is no write or free-form query tool.
- The caller's owner_id is forced onto every tool call. Even if the model asks
  for another rep's deals, it only ever sees the caller's.
- Numbers come from app.metrics. The model is told to quote them, not compute.
- Every model call and tool call is logged under the request's trace ID.
"""
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app import metrics
from app.tracing import trace_id_var

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You answer questions about the sales pipeline. Use only the tools; never use outside "
    "knowledge about deals. Do not calculate totals yourself: quote the numbers the tools "
    "return. Mention the HubSpot deal IDs you relied on and the data's as_of time. "
    "If the tools cannot answer the question, say so plainly."
)

TOOLS = [
    {
        "name": "pipeline_summary",
        "description": "Open pipeline: number of open deals and total amount, split by stage.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "stalled_deals",
        "description": "Open deals with no update in the last N days, oldest first.",
        "input_schema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 365}},
            "required": ["days"],
        },
    },
    {
        "name": "get_deal",
        "description": "Details of one deal by its HubSpot ID.",
        "input_schema": {
            "type": "object",
            "properties": {"hubspot_id": {"type": "string"}},
            "required": ["hubspot_id"],
        },
    },
]
ALLOWED_TOOLS = {t["name"] for t in TOOLS}


@dataclass
class AskResult:
    answer: str
    model: str
    trace_id: str
    sources: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    as_of: str | None = None


def run_tool(name: str, args: dict, session: Session, owner_id: str | None) -> dict:
    if name not in ALLOWED_TOOLS:
        return {"error": f"unknown tool {name}"}
    # Permission enforced here: the model cannot widen the scope.
    if name == "pipeline_summary":
        return metrics.pipeline_summary(session, owner_id=owner_id)
    if name == "stalled_deals":
        days = int(args.get("days", 14))
        days = max(1, min(days, 365))
        return metrics.stalled_deals(session, days=days, owner_id=owner_id)
    if name == "get_deal":
        deal = metrics.get_deal(session, str(args.get("hubspot_id", "")), owner_id=owner_id)
        return deal or {"error": "deal not found or not visible to you"}
    return {"error": "unreachable"}  # pragma: no cover


def _sources_from(result: dict) -> list[str]:
    ids = list(result.get("deal_ids", []))
    ids += [d["hubspot_id"] for d in result.get("deals", [])]
    if "hubspot_id" in result:
        ids.append(result["hubspot_id"])
    return ids


def _block_to_dict(block: Any) -> dict:
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return {"type": block.type}


def answer_question(
    question: str,
    session: Session,
    llm: Any,
    model: str,
    owner_id: str | None = None,
    max_steps: int = 5,
) -> AskResult:
    """ReAct-style loop: the model picks a tool, we run it, it sees the result, repeat."""
    trace_id = trace_id_var.get()
    messages: list[dict] = [{"role": "user", "content": question}]
    result = AskResult(answer="", model=model, trace_id=trace_id)

    for step in range(max_steps):
        resp = llm.messages.create(
            model=model,
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
        )
        log.info("model call", extra={"event": {"step": step, "stop_reason": resp.stop_reason, "model": model}})

        if resp.stop_reason != "tool_use":
            result.answer = "".join(b.text for b in resp.content if b.type == "text").strip()
            break

        messages.append({"role": "assistant", "content": [_block_to_dict(b) for b in resp.content]})
        tool_results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            out = run_tool(block.name, dict(block.input or {}), session, owner_id)
            call = {"tool": block.name, "input": block.input, "owner_scope": owner_id, "result": out}
            result.tool_calls.append(call)
            log.info("tool call", extra={"event": call})
            result.sources.extend(_sources_from(out))
            result.as_of = out.get("as_of", result.as_of)
            tool_results.append(
                {"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out, default=str)}
            )
        messages.append({"role": "user", "content": tool_results})
    else:
        result.answer = "I couldn't answer that within the step limit. Try a narrower question."

    result.sources = sorted(set(result.sources))
    return result
