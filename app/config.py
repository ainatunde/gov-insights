"""Application configuration loaded from environment / .env."""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Gov Insights"
    app_env: str = "development"
    debug: bool = True
    default_country: str = "NG"
    default_timezone: str = "Africa/Lagos"

    database_url: str = "sqlite:///./govinsights.db"
    auto_create_schema: bool = True
    use_migrations: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 10
    slow_query_threshold_seconds: float = 0.5

    redis_url: str = ""
    redis_cache_url: str = ""
    use_task_queue: bool = False

    admin_api_key: str | None = None
    admin_trusted_origins: str = ""
    session_secret: str = "dev-session-secret-change-me"
    app_hostname: str = "localhost"

    evidence_vault_root: str = "data/vault"
    enable_scheduler: bool = False
    anthropic_api_key: str = ""

    # Optional external embedding service (OpenAI-compatible /v1/embeddings or Ollama /api/embed)
    embeddings_url: str = ""
    embeddings_model: str = "nomic-embed-text"
    embeddings_api_key: str = ""
    embeddings_timeout_seconds: float = 15.0
    embeddings_url: str = ""
    embeddings_model: str = "embeddinggemma"
    embeddings_api_key: str = ""
    embeddings_timeout_seconds: float = 15.0

    # Optional SMTP for alert email delivery (falls back to queued in-DB when unset)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "alerts@gov-insights.ng"
    rate_limit_per_minute: int = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()
