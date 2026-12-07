"""Metrics as SQL views, recalculated on every read.

Why views: the numbers live in one place, in SQL, so any reader (this app, a BI
tool in DirectQuery mode, an analyst with psql) gets the same answer. Nothing is
pre-computed, so nothing goes stale between syncs.

"Late" is the key rule: a job that is still open more than LATE_AFTER_HOURS past
its SLA deadline. It's computed against the clock on every read, never stored.

The same SQL runs on Postgres and SQLite; only "now" and hour arithmetic differ.
"""
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from app.config import settings

VIEW_ORDER = [
    "v_jobs",
    "v_late_job_links",
    "v_deals_at_risk",
    "v_pipeline",
    "v_deal_status",
    "v_job_status",
    "v_business_summary",
]


def _dialect_sql(dialect: str, late_hours: int) -> dict[str, str]:
    if dialect == "postgresql":
        now = "(now() AT TIME ZONE 'utc')"
        return {
            "late_cutoff": f"{now} - interval '{int(late_hours)} hours'",
            "hours_since_sla": f"EXTRACT(EPOCH FROM ({now} - j.sla_deadline)) / 3600.0",
            "now": now,
            "done_hours_over": "EXTRACT(EPOCH FROM (j.completed_at - j.sla_deadline)) / 3600.0",
        }
    return {  # sqlite
        "late_cutoff": f"datetime('now', '-{int(late_hours)} hours')",
        "hours_since_sla": "(julianday('now') - julianday(j.sla_deadline)) * 24.0",
        "now": "datetime('now')",
        "done_hours_over": "(julianday(j.completed_at) - julianday(j.sla_deadline)) * 24.0",
    }


def view_definitions(dialect: str, late_hours: int | None = None) -> dict[str, str]:
    d = _dialect_sql(dialect, late_hours if late_hours is not None else settings.late_after_hours)
    return {
        # Every live job, with how overdue it is and whether it counts as late.
        "v_jobs": f"""
            SELECT j.id, j.source, j.source_id, j.business, j.account_source_id, j.title,
                   j.status, j.sla_deadline, j.completed_at,
                   CASE WHEN j.completed_at IS NULL THEN {d['hours_since_sla']} END AS overdue_hours,
                   CASE WHEN j.completed_at IS NULL AND j.sla_deadline < {d['late_cutoff']}
                        THEN 1 ELSE 0 END AS is_late
            FROM jobs j
            WHERE j.deleted_at IS NULL
        """,
        # Late jobs, walked across to the sales account through account_links.
        "v_late_job_links": """
            SELECT j.id AS job_id, j.business AS job_business, j.title AS job_title,
                   j.overdue_hours, oa.id AS ops_account_id, oa.name AS ops_account_name,
                   l.sales_account_id, l.status AS link_status, l.method AS link_method,
                   l.score AS link_score
            FROM v_jobs j
            JOIN accounts oa ON oa.source = j.source AND oa.source_id = j.account_source_id
                            AND oa.deleted_at IS NULL
            JOIN account_links l ON l.ops_account_id = oa.id
                                AND l.status IN ('auto_confirmed', 'confirmed', 'pending')
            WHERE j.is_late = 1
        """,
        # Open renewal/upsell deals on accounts that have a late job.
        # risk_basis = confirmed  -> counts in revenue at risk
        # risk_basis = unconfirmed -> only reached through a match nobody has confirmed yet
        "v_deals_at_risk": """
            SELECT d.id AS deal_id, d.source_id AS deal_source_id, d.business,
                   d.name AS deal_name, d.type, d.stage, d.amount, d.close_date,
                   sa.id AS sales_account_id, sa.name AS account_name,
                   CASE WHEN MAX(CASE WHEN x.link_status IN ('auto_confirmed', 'confirmed')
                                      THEN 1 ELSE 0 END) = 1
                        THEN 'confirmed' ELSE 'unconfirmed' END AS risk_basis,
                   COUNT(DISTINCT x.job_id) AS late_jobs,
                   MAX(x.overdue_hours) AS worst_overdue_hours
            FROM deals d
            JOIN accounts sa ON sa.source = 'salesforce' AND sa.source_id = d.account_source_id
                            AND sa.deleted_at IS NULL
            JOIN v_late_job_links x ON x.sales_account_id = sa.id
            WHERE d.deleted_at IS NULL AND d.is_closed = false
              AND d.type IN ('Renewal', 'Upsell')
            GROUP BY d.id, d.source_id, d.business, d.name, d.type, d.stage, d.amount,
                     d.close_date, sa.id, sa.name
        """,
        # Open pipeline per business, by deal type and stage, with the part that is at risk.
        "v_pipeline": """
            SELECT d.business, d.type, d.stage,
                   COUNT(*)                                   AS deals,
                   COALESCE(SUM(d.amount), 0)                 AS amount,
                   SUM(CASE WHEN r.risk_basis = 'confirmed' THEN 1 ELSE 0 END)           AS at_risk_deals,
                   COALESCE(SUM(CASE WHEN r.risk_basis = 'confirmed' THEN d.amount END), 0) AS at_risk_amount,
                   COALESCE(SUM(CASE WHEN r.risk_basis = 'unconfirmed' THEN d.amount END), 0)
                                                              AS unconfirmed_amount
            FROM deals d
            LEFT JOIN v_deals_at_risk r ON r.deal_id = d.id
            WHERE d.deleted_at IS NULL AND d.is_closed = false
            GROUP BY d.business, d.type, d.stage
        """,
        # Every live deal with one status: won / lost / at_risk (counted) /
        # at_risk_unconfirmed (only via a pending match) / on_track (open, not at risk).
        # Won = stage 'Closed Won', Salesforce's standard won stage.
        "v_deal_status": """
            SELECT d.id AS deal_id, d.source_id AS deal_source_id, d.business,
                   d.name AS deal_name, d.type, d.stage, d.amount, d.close_date, d.is_closed,
                   sa.name AS account_name,
                   CASE WHEN d.is_closed = true AND d.stage = 'Closed Won' THEN 'won'
                        WHEN d.is_closed = true THEN 'lost'
                        WHEN r.risk_basis = 'confirmed' THEN 'at_risk'
                        WHEN r.risk_basis = 'unconfirmed' THEN 'at_risk_unconfirmed'
                        ELSE 'on_track' END AS status,
                   COALESCE(r.late_jobs, 0) AS late_jobs, r.worst_overdue_hours
            FROM deals d
            LEFT JOIN accounts sa ON sa.source = 'salesforce' AND sa.source_id = d.account_source_id
                                 AND sa.deleted_at IS NULL
            LEFT JOIN v_deals_at_risk r ON r.deal_id = d.id
            WHERE d.deleted_at IS NULL
        """,
        # Every live job against its SLA. open_over_sla includes the jobs that are more
        # than the late threshold over (is_late = 1), which are the ones that put revenue at risk.
        "v_job_status": f"""
            SELECT j.id AS job_id, j.source, j.source_id, j.business, j.title, j.status,
                   j.sla_deadline, j.completed_at, a.name AS account_name, j.is_late,
                   CASE WHEN j.completed_at IS NULL AND j.sla_deadline >= {d['now']} THEN 'open_on_time'
                        WHEN j.completed_at IS NULL THEN 'open_over_sla'
                        WHEN j.completed_at <= j.sla_deadline THEN 'done_on_time'
                        ELSE 'done_over_sla' END AS sla_status,
                   CASE WHEN j.completed_at IS NULL THEN j.overdue_hours
                        ELSE {d['done_hours_over']} END AS hours_over_sla
            FROM v_jobs j
            LEFT JOIN accounts a ON a.source = j.source AND a.source_id = j.account_source_id
                                AND a.deleted_at IS NULL
        """,
        # One row per business: the numbers the exec screen shows side by side.
        "v_business_summary": """
            SELECT b.business,
                   COALESCE(r.revenue_at_risk, 0)      AS revenue_at_risk,
                   COALESCE(r.deals_at_risk, 0)        AS deals_at_risk,
                   COALESCE(u.unconfirmed_exposure, 0) AS unconfirmed_exposure,
                   COALESCE(p.open_pipeline, 0)        AS open_renewal_upsell,
                   COALESCE(p.open_deals, 0)           AS open_renewal_upsell_deals,
                   COALESCE(j.open_jobs, 0)            AS open_jobs,
                   COALESCE(j.late_jobs, 0)            AS late_jobs,
                   COALESCE(m.ops_accounts, 0)         AS ops_accounts,
                   COALESCE(m.unmatched, 0)            AS unmatched_accounts,
                   COALESCE(m.pending, 0)              AS pending_matches
            FROM (SELECT 'IFS' AS business UNION ALL SELECT 'Acquired') b
            LEFT JOIN (SELECT business, SUM(amount) AS revenue_at_risk, COUNT(*) AS deals_at_risk
                       FROM v_deals_at_risk WHERE risk_basis = 'confirmed' GROUP BY business) r
                   ON r.business = b.business
            LEFT JOIN (SELECT business, SUM(amount) AS unconfirmed_exposure
                       FROM v_deals_at_risk WHERE risk_basis = 'unconfirmed' GROUP BY business) u
                   ON u.business = b.business
            LEFT JOIN (SELECT business, SUM(amount) AS open_pipeline, COUNT(*) AS open_deals
                       FROM deals
                       WHERE deleted_at IS NULL AND is_closed = false
                         AND type IN ('Renewal', 'Upsell')
                       GROUP BY business) p
                   ON p.business = b.business
            LEFT JOIN (SELECT business,
                              SUM(CASE WHEN completed_at IS NULL THEN 1 ELSE 0 END) AS open_jobs,
                              SUM(is_late) AS late_jobs
                       FROM v_jobs GROUP BY business) j
                   ON j.business = b.business
            LEFT JOIN (SELECT a.business, COUNT(*) AS ops_accounts,
                              SUM(CASE WHEN NOT EXISTS (
                                      SELECT 1 FROM account_links l WHERE l.ops_account_id = a.id
                                      AND l.status IN ('auto_confirmed', 'confirmed'))
                                  THEN 1 ELSE 0 END) AS unmatched,
                              SUM(CASE WHEN EXISTS (
                                      SELECT 1 FROM account_links l WHERE l.ops_account_id = a.id
                                      AND l.status = 'pending')
                                  THEN 1 ELSE 0 END) AS pending
                       FROM accounts a
                       WHERE a.source IN ('ifs_cloud', 'jobs_app') AND a.deleted_at IS NULL
                       GROUP BY a.business) m
                   ON m.business = b.business
        """,
    }


def create_views(engine: Engine, late_hours: int | None = None) -> None:
    defs = view_definitions(engine.dialect.name, late_hours)
    with engine.begin() as conn:
        _create(conn, engine.dialect.name, defs)


def _create(conn: Connection, dialect: str, defs: dict[str, str]) -> None:
    if dialect == "postgresql":
        # Several serverless instances may start at once; only one rebuilds the views.
        conn.execute(text("SELECT pg_advisory_xact_lock(424242)"))
    for name in reversed(VIEW_ORDER):
        cascade = " CASCADE" if dialect == "postgresql" else ""
        conn.execute(text(f"DROP VIEW IF EXISTS {name}{cascade}"))
    for name in VIEW_ORDER:
        conn.execute(text(f"CREATE VIEW {name} AS {defs[name]}"))
