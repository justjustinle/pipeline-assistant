"""Settings read from environment variables (or a local .env file).

Three databases, because in the real case they are three different places:
- DATABASE_URL       our dashboard DB (the read model the screen queries)
- SIM_DATABASE_URL   the simulated SaaS systems' own data (Salesforce, IFS Cloud).
                     We only reach it through their mock HTTP APIs, never directly.
- JOBS_DATABASE_URL  the acquired company's jobs app. We read it with a read-only
                     connection, as we would a read replica over a VPN.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./dashboard.db"
    sim_database_url: str = "sqlite:///./sim_sources.db"
    jobs_database_url: str = "sqlite:///./jobs_app.db"
    # The login our sync uses on the jobs app: a read-only user. Defaults to the
    # same URL; the connection is forced read-only either way on Postgres.
    jobs_reader_database_url: str | None = None

    # Where the Salesforce and IFS Cloud APIs live. "inprocess" calls the mock APIs
    # inside this process over real HTTP semantics (status codes, headers, paging).
    # Point these at a real URL (e.g. a Salesforce Developer Edition org) to swap.
    salesforce_base_url: str = "inprocess"
    salesforce_token: str = "sim-salesforce-token"
    ifs_base_url: str = "inprocess"
    ifs_token: str = "sim-ifs-token"

    # The requirement: data no more than 5 minutes old. We poll every minute.
    freshness_target_minutes: int = 5
    sync_interval_seconds: int = 60
    # Re-read a little before the watermark to absorb clock skew between us and the
    # source. Upserts are idempotent, so re-reading a record is harmless.
    watermark_overlap_seconds: int = 30
    # A lock older than this is treated as abandoned (the worker crashed).
    lock_ttl_seconds: int = 300

    # Business rule: a job more than this many hours past its SLA puts revenue at risk.
    late_after_hours: int = 48
    # Matching thresholds.
    auto_confirm_score: int = 95
    review_score: int = 75

    # When true, each cycle also moves the simulated sources forward one tick.
    simulate: bool = True

    # The "ask the dashboard" chatbot. Haiku keeps the demo cheap; any tool-capable
    # Claude model works. Without a key, /api/ask returns 503 and the chat box says so.
    anthropic_api_key: str | None = None
    assistant_model: str = "claude-haiku-5-5"
    assistant_effort: str = "low"
    assistant_max_steps: int = 6

    # Protects destructive demo endpoints (reset). Empty = open.
    admin_key: str | None = None


settings = Settings()
