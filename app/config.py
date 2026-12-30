import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", extra="ignore")

    app_env: str = "dev"
    database_url: str = f"sqlite:///{(BACKEND_DIR / 'hiredesk.db').as_posix()}"
    auth_mode: str = "dev"
    jwt_secret: str = ""
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""

    portkey_api_key: str = ""
    portkey_virtual_key: str = ""
    # A provider slug such as "@my-bedrock" configured on the gateway; needs no upstream key here.
    portkey_provider: str = ""
    portkey_base_url: str = "https://api.portkey.ai/v1"
    anthropic_api_key: str = ""
    llm_model_haiku: str = "claude-haiku-5-5"
    llm_model_sonnet: str = "claude-sonnet-5-6"
    llm_timeout_seconds: float = 45

    monthly_budget_usd: float = 200
    case_token_budget: int = 40_000
    context_token_budget: int = 3_000
    requests_per_minute: int = 60
    approval_timeout_hours: float = 24
    retention_days_traces: int = 90

    upload_dir: Path = BACKEND_DIR / "uploads"
    max_upload_bytes: int = 5 * 1024 * 1024
    redis_url: str = ""
    async_agents: bool = False
    scheduler_interval_seconds: int = 60
    otel_exporter_otlp_endpoint: str = ""
    smtp_host: str = Field(default="", validation_alias=AliasChoices("smtp_host", "mail_host"))
    smtp_port: int = Field(default=587, validation_alias=AliasChoices("smtp_port", "mail_port"))
    smtp_user: str = Field(default="", validation_alias=AliasChoices("smtp_user", "mail_user"))
    smtp_password: str = Field(default="", validation_alias=AliasChoices("smtp_password", "mail_password"))
    smtp_from: str = Field(default="", validation_alias=AliasChoices("smtp_from", "mail_from", "mail_user"))
    cors_origins: str = "http://localhost:5173"

    def model_post_init(self, _context) -> None:
        if self.app_env != "dev":
            if self.auth_mode == "dev":
                raise ValueError("AUTH_MODE=dev is only allowed when APP_ENV=dev")
            if len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET of at least 32 characters is required outside dev")
        if self.auth_mode not in ("dev", "oidc", "real"):
            raise ValueError("AUTH_MODE must be 'dev', 'real' or 'oidc'")
        if not self.jwt_secret:
            self.jwt_secret = secrets.token_urlsafe(48)


@lru_cache
def get_settings() -> Settings:
    return Settings()
