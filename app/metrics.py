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
