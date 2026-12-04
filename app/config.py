"""Settings read from environment variables (or a local .env file).

In Azure these come from Container Apps env vars, with secrets referenced
from Key Vault through the app's managed identity, so no secret lives in code.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./local.db"

    # HubSpot private app token. No token = sample data, so the app runs offline.
    hubspot_token: str | None = None
    hubspot_base_url: str = "https://api.hubapi.com"

    # LLM. No key = dashboard endpoints still work, /ask returns 503.
    anthropic_api_key: str | None = None
    model: str = "claude-sonnet-5-5"

    # Protects POST /sync. Empty = open (local only).
    admin_key: str | None = None

    stalled_days: int = 14


settings = Settings()
