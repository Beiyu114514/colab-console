from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Colab Console"
    colab_console_mode: Literal["mock", "live"] = "mock"

    # Google OAuth 2.0 & Colab API
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/v1/auth/google/callback"
    colab_api_base_url: str = "https://colaboratory.googleapis.com"
    google_oauth_authorize_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    google_oauth_token_url: str = "https://oauth2.googleapis.com/token"
    google_oauth_userinfo_url: str = "https://www.googleapis.com/oauth2/v2/userinfo"
    colab_oauth_scopes: str = (
        "https://www.googleapis.com/auth/colaboratory "
        "https://www.googleapis.com/auth/userinfo.email openid"
    )

    # Storage & security
    master_key: str = ""
    data_dir: str = "./data"
    database_url: str = "sqlite:///./data/colab_console.db"
    mock_root_dir: str = "/tmp/colab-console-mock"

    # Web & CORS
    frontend_url: str = "http://localhost:3000"
    cors_allow_origins: str = ""

    # Authentication & RBAC (public server protection)
    session_cookie_name: str = "colab_console_session"
    session_ttl_hours: int = 72
    cookie_secure: bool = False
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    initial_admin_username: str = ""
    initial_admin_password: str = ""
    login_max_attempts: int = 5
    login_lockout_seconds: int = 60

    # Background workers
    monitor_interval_seconds: int = 10
    token_refresh_lead_seconds: int = 600
    metric_retention_days: int = 7

    @property
    def allowed_origins(self) -> list[str]:
        origins = [
            self.frontend_url.rstrip("/"),
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
        for raw in self.cors_allow_origins.split(","):
            item = raw.strip().rstrip("/")
            if item and item not in origins:
                origins.append(item)
        return origins

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def has_google_oauth_config(self) -> bool:
        return bool(self.google_client_id.strip() and self.google_client_secret.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
