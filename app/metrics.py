"""Reads for the screen. The numbers come from the SQL views in app/views.py;
this module only fetches them and adds freshness."""
from datetime import date, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import MetricSnapshot, SyncState

SOURCES = {"salesforce": "Salesforce", "ifs_cloud": "IFS Cloud", "jobs_app": "Jobs app"}


def _iso(v) -> str | None:
    return v.isoformat() if v else None


def _f(v) -> float:
    return float(v or 0)


def business_summary(session: Session) -> list[dict]:
    rows = session.execute(text(
        "SELECT * FROM v_business_summary ORDER BY CASE business WHEN 'IFS' THEN 0 ELSE 1 END")).mappings().all()
    out = []
    for r in rows:
        ops = int(r["ops_accounts"] or 0)
        out.append({
            "business": r["business"],
            "revenue_at_risk": _f(r["revenue_at_risk"]),
            "deals_at_risk": int(r["deals_at_risk"] or 0),
            "unconfirmed_exposure": _f(r["unconfirmed_exposure"]),
            "open_renewal_upsell": _f(r["open_renewal_upsell"]),
            "open_renewal_upsell_deals": int(r["open_renewal_upsell_deals"] or 0),
            "open_jobs": int(r["open_jobs"] or 0),
            "late_jobs": int(r["late_jobs"] or 0),
            "ops_accounts": ops,
            "unmatched_accounts": int(r["unmatched_accounts"] or 0),
            "unmatched_pct": round(100.0 * int(r["unmatched_accounts"] or 0) / ops, 1) if ops else 0.0,
            "pending_matches": int(r["pending_matches"] or 0),
        })
    return out


def deals_at_risk(session: Session, basis: str | None = None) -> list[dict]:
    sql = "SELECT * FROM v_deals_at_risk"
    params = {}
    if basis:
        sql += " WHERE risk_basis = :basis"
        params["basis"] = basis
    sql += " ORDER BY amount DESC"
    rows = session.execute(text(sql), params).mappings().all()
    return [{
        "deal_id": r["deal_source_id"], "business": r["business"], "deal_name": r["deal_name"],
        "type": r["type"], "stage": r["stage"], "amount": _f(r["amount"]),
        "close_date": str(r["close_date"])[:10] if r["close_date"] else None,
        "account": r["account_name"], "risk_basis": r["risk_basis"], "late_jobs": int(r["late_jobs"]),
        "worst_overdue_hours": round(_f(r["worst_overdue_hours"]), 1),
    } for r in rows]


# Salesforce's default sales process. Stages we don't know go at the end.
STAGE_ORDER = ["Prospecting", "Qualification", "Proposal", "Negotiation"]
TYPE_ORDER = ["New Business", "Renewal", "Upsell"]


def _ordered(values, order):
    return sorted(set(values), key=lambda v: (order.index(v) if v in order else len(order), str(v)))


def pipeline(session: Session) -> list[dict]:
    """Open pipeline for each business, broken down by deal type and stage (v_pipeline)."""
    rows = session.execute(text("SELECT * FROM v_pipeline")).mappings().all()
    out = []
    for biz in ("IFS", "Acquired"):
        mine = [r for r in rows if r["business"] == biz]
        stages = _ordered([r["stage"] or "(none)" for r in mine], STAGE_ORDER)
        types = _ordered([r["type"] or "(none)" for r in mine], TYPE_ORDER)

        def total(pred):
            sel = [r for r in mine if pred(r)]
            return {"deals": sum(int(r["deals"]) for r in sel), "amount": sum(_f(r["amount"]) for r in sel),
                    "at_risk_deals": sum(int(r["at_risk_deals"] or 0) for r in sel),
                    "at_risk_amount": sum(_f(r["at_risk_amount"]) for r in sel),
                    "unconfirmed_amount": sum(_f(r["unconfirmed_amount"]) for r in sel)}

        out.append({
            "business": biz,
            "total": total(lambda r: True),
            "stages": stages,
            "by_stage": [{"stage": st, **total(lambda r, st=st: (r["stage"] or "(none)") == st)} for st in stages],
            "by_type": [{
                "type": ty, **total(lambda r, ty=ty: (r["type"] or "(none)") == ty),
                "cells": [{"stage": st, **total(lambda r, ty=ty, st=st: (r["type"] or "(none)") == ty
                                                   and (r["stage"] or "(none)") == st)} for st in stages],
            } for ty in types],
        })
    return out


DEAL_STATUSES = ("at_risk", "at_risk_unconfirmed", "on_track", "won", "lost")
OPEN_DEAL_STATUSES = ("at_risk", "at_risk_unconfirmed", "on_track")
JOB_STATUSES = ("open_over_sla", "open_on_time", "done_on_time", "done_over_sla")


def deal_status_counts(session: Session) -> dict:
    """{business: {status: {deals, amount}}, ...} plus open totals and win rate."""
    rows = session.execute(text(
        "SELECT business, status, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS amt "
        "FROM v_deal_status GROUP BY business, status")).mappings().all()
    out = {}
    for biz in ("IFS", "Acquired"):
        c = {st: {"deals": 0, "amount": 0.0} for st in DEAL_STATUSES}
        for r in rows:
            if r["business"] == biz and r["status"] in c:
                c[r["status"]] = {"deals": int(r["n"]), "amount": _f(r["amt"])}
        c["open"] = {"deals": sum(c[st]["deals"] for st in OPEN_DEAL_STATUSES),
                     "amount": sum(c[st]["amount"] for st in OPEN_DEAL_STATUSES)}
        closed_n = c["won"]["deals"] + c["lost"]["deals"]
        closed_amt = c["won"]["amount"] + c["lost"]["amount"]
        c["win_rate_pct"] = round(100.0 * c["won"]["deals"] / closed_n, 1) if closed_n else None
        c["win_rate_amount_pct"] = round(100.0 * c["won"]["amount"] / closed_amt, 1) if closed_amt else None
        out[biz] = c
    return out


def deals_by_status(session: Session, business: str | None = None, status: str | None = None,
                    limit: int = 500) -> list[dict]:
    """status: one of DEAL_STATUSES, or 'open' for every open deal. Closed deals newest first."""
    sql, params = "SELECT * FROM v_deal_status WHERE 1 = 1", {"lim": limit}
    if business:
        sql += " AND business = :biz"
        params["biz"] = business
    if status == "open":
        sql += " AND status IN ('at_risk', 'at_risk_unconfirmed', 'on_track')"
    elif status:
        sql += " AND status = :st"
        params["st"] = status
    sql += (" ORDER BY close_date DESC, amount DESC" if status in ("won", "lost") else " ORDER BY amount DESC")
    sql += " LIMIT :lim"
    return [{
        "deal_id": r["deal_source_id"], "business": r["business"], "deal_name": r["deal_name"],
        "type": r["type"], "stage": r["stage"], "amount": _f(r["amount"]),
        "close_date": str(r["close_date"])[:10] if r["close_date"] else None, "account": r["account_name"],
        "status": r["status"], "late_jobs": int(r["late_jobs"] or 0),
        "worst_overdue_hours": round(_f(r["worst_overdue_hours"]), 1) if r["worst_overdue_hours"] is not None else None,
    } for r in session.execute(text(sql), params).mappings().all()]


def job_status_counts(session: Session) -> dict:
    """{business: {sla_status: n, ..., late: n (over the risk threshold), on_time_pct}}."""
    rows = session.execute(text(
        "SELECT business, sla_status, COUNT(*) AS n, SUM(is_late) AS late "
        "FROM v_job_status GROUP BY business, sla_status")).mappings().all()
    out = {}
    for biz in ("IFS", "Acquired"):
        c = {st: 0 for st in JOB_STATUSES}
        late = 0
        for r in rows:
            if r["business"] == biz and r["sla_status"] in c:
                c[r["sla_status"]] = int(r["n"])
                late += int(r["late"] or 0)
        done = c["done_on_time"] + c["done_over_sla"]
        c["late"] = late
        c["open"] = c["open_on_time"] + c["open_over_sla"]
        c["done"] = done
        c["done_on_time_pct"] = round(100.0 * c["done_on_time"] / done, 1) if done else None
        out[biz] = c
    return out


def jobs_by_status(session: Session, business: str | None = None, status: str | None = None,
                   limit: int = 500) -> list[dict]:
    """status: one of JOB_STATUSES, 'open', 'done', or 'late' (open and over the risk threshold)."""
    sql, params = "SELECT * FROM v_job_status WHERE 1 = 1", {"lim": limit}
    if business:
        sql += " AND business = :biz"
        params["biz"] = business
    if status == "open":
        sql += " AND completed_at IS NULL"
    elif status == "done":
        sql += " AND completed_at IS NOT NULL"
    elif status == "late":
        sql += " AND is_late = 1"
    elif status:
        sql += " AND sla_status = :st"
        params["st"] = status
    sql += (" ORDER BY completed_at DESC" if status in ("done", "done_on_time", "done_over_sla")
            else " ORDER BY hours_over_sla DESC")
    sql += " LIMIT :lim"
    return [{
        "job": f"{r['source']}:{r['source_id']}", "source": r["source"], "business": r["business"],
        "title": r["title"], "account": r["account_name"], "status": r["status"],
        "sla_status": r["sla_status"], "is_late": bool(r["is_late"]),
        "sla_deadline": r["sla_deadline"].isoformat() if hasattr(r["sla_deadline"], "isoformat") else r["sla_deadline"],
        "completed_at": r["completed_at"].isoformat() if hasattr(r["completed_at"], "isoformat") else r["completed_at"],
        "hours_over_sla": round(_f(r["hours_over_sla"]), 1) if r["hours_over_sla"] is not None else None,
    } for r in session.execute(text(sql), params).mappings().all()]


def late_jobs_for_deal(session: Session, deal_source_id: str) -> list[dict]:
    rows = session.execute(text("""
        SELECT x.job_id, x.job_title, x.job_business, x.overdue_hours, x.ops_account_name,
               x.link_status, x.link_method, x.link_score, j.source, j.source_id
        FROM deals d
        JOIN accounts sa ON sa.source = 'salesforce' AND sa.source_id = d.account_source_id
        JOIN v_late_job_links x ON x.sales_account_id = sa.id
        JOIN jobs j ON j.id = x.job_id
        WHERE d.source = 'salesforce' AND d.source_id = :id
        ORDER BY x.overdue_hours DESC
    """), {"id": deal_source_id}).mappings().all()
    return [{"job": f"{r['source']}:{r['source_id']}", "title": r["job_title"],
             "overdue_hours": round(_f(r["overdue_hours"]), 1), "ops_account": r["ops_account_name"],
             "link": f"{r['link_method']} ({r['link_score']}, {r['link_status']})"} for r in rows]


def freshness(session: Session, now: datetime) -> list[dict]:
    """Per source: the oldest 'last success' across its feeds. One stale feed makes
    the source stale, because the screen mixes them."""
    states = session.scalars(select(SyncState)).all()
    out = []
    for source, label in SOURCES.items():
        mine = [s for s in states if s.source == source]
        last = None if not mine or any(s.last_success_at is None for s in mine) else min(
            s.last_success_at for s in mine)
        errors = [s.last_error for s in mine if s.last_error]
        age = (now - last).total_seconds() / 60 if last else None
        out.append({
            "source": source, "label": label,
            "last_success_at": last.isoformat() if last else None,
            "age_minutes": round(age, 1) if age is not None else None,
            "status": "never" if last is None else ("ok" if age <= settings.freshness_target_minutes else "stale"),
            "last_error": errors[0] if errors else None,
            "last_reconciled_at": _iso(max((s.last_reconciled_at for s in mine if s.last_reconciled_at),
                                           default=None)),
        })
    return out


def trend(session: Session, days: int, today: date) -> list[dict]:
    rows = session.scalars(select(MetricSnapshot).where(MetricSnapshot.day >= today - timedelta(days=days))
                           .order_by(MetricSnapshot.day)).all()
    return [{"day": r.day.isoformat(), "business": r.business, "metric": r.metric,
             "value": float(r.value), "origin": r.origin} for r in rows]
