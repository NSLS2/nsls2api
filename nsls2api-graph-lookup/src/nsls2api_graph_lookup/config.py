"""Settings, read from GRAPH_LOOKUP_* environment variables (set by systemd)."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GRAPH_LOOKUP_", extra="ignore")

    # The Entra app this host signs in as (NSLS2 API on production, NSLS2 API (dev)
    # on dev hosts), with its certificate. The key is never sent to Entra.
    tenant_id: str
    client_id: str
    key_file: Path
    certificate_file: Path

    # Optional CA bundle for Entra and Graph, when the system trust store is not enough.
    ca_bundle: Path | None = None
    authority_url: str = "https://login.microsoftonline.com"
    graph_url: str = "https://graph.microsoft.com/v1.0"

    # When several accounts share an identifier, prefer the one under this OU.
    preferred_ou: str = "OU=CAM - Users"

    request_timeout: float = Field(default=10.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    max_retry_wait: float = Field(default=30.0, gt=0)
    max_concurrency: int = Field(default=8, ge=1)

    # Where to listen when systemd does not pass a socket (development): a unix socket,
    # else TCP. uvicorn makes a socket it creates itself mode 0666, so control access
    # with the permissions of its directory, or use the systemd socket (see the README).
    listen_socket: Path | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8081, ge=1, le=65535)

    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
