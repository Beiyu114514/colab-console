from functools import lru_cache
import ipaddress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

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
    colab_ccu_info_url: str = "https://colab.research.google.com/tun/m/ccu-info"
    colab_user_info_url: str = "https://colab.pa.googleapis.com/v1/user-info"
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
    allow_mock_local_exec: bool = False
    max_upload_size_mb: int = 100
    allow_private_webhooks: bool = False
    allowed_public_url_hosts: str = ""

    # Web & CORS
    frontend_url: str = "http://localhost:3000"
    cors_allow_origins: str = ""
    trusted_proxies: str = ""

    # Authentication & RBAC (public server protection)
    session_cookie_name: str = "colab_console_session"
    session_ttl_hours: int = 72
    cookie_secure: bool = False
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    initial_admin_username: str = ""
    initial_admin_password: str = ""
    login_max_attempts: int = 5
    login_lockout_seconds: int = 60
    login_rate_limit_max_keys: int = 10000

    # Background workers
    monitor_interval_seconds: int = 10
    token_refresh_lead_seconds: int = 600
    metric_retention_days: int = 7

    # Compute units usage monitoring
    compute_unit_poll_interval_seconds: int = 60
    compute_unit_retention_days: int = 30
    compute_unit_price_usd: float = 0.10

    # Recipe catalog upstream sync (Isi-dev/Google-Colab_Notebooks)
    recipe_auto_sync_enabled: bool = False
    recipe_auto_sync_interval_minutes: int = 360
    recipe_sync_github_token: str = ""

    @property
    def allowed_origins(self) -> list[str]:
        fe = self.frontend_url.strip().rstrip("/")
        origins: list[str] = []
        if fe:
            origins.append(fe)
        fe_host = (urlsplit(fe).hostname or "").lower()
        if fe_host in ("localhost", "127.0.0.1", "::1", ""):
            for local_origin in ("http://localhost:3000", "http://127.0.0.1:3000"):
                if local_origin not in origins:
                    origins.append(local_origin)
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
    def trusted_proxy_networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in self.trusted_proxies.split(","):
            item = raw.strip()
            if not item:
                continue
            try:
                networks.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                continue
        return networks

    def is_trusted_proxy(self, ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str.strip())
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in self.trusted_proxy_networks)

    @property
    def has_google_oauth_config(self) -> bool:
        return bool(self.google_client_id.strip() and self.google_client_secret.strip())

    @property
    def allowed_public_url_host_list(self) -> list[str]:
        return [
            item.strip().lower()
            for item in self.allowed_public_url_hosts.split(",")
            if item.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    return Settings()
