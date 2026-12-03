"""Run the service: ``nsls2api-graph-lookup``."""

import os
from collections.abc import Mapping
from typing import Any

import uvicorn

from nsls2api_graph_lookup.app import create_app
from nsls2api_graph_lookup.config import Settings, get_settings
from nsls2api_graph_lookup.credentials import CredentialError
from nsls2api_graph_lookup.logs import configure_logging
from nsls2api_graph_lookup.loki import LokiSettings
from nsls2api_graph_lookup.redaction import header_secrets

SD_LISTEN_FDS_START = 3


def listen_options(
    settings: Settings, environ: Mapping[str, str], pid: int
) -> dict[str, Any]:
    """Where to listen: a socket from systemd, else a unix socket, else TCP on localhost."""
    if environ.get("LISTEN_PID") == str(pid) and environ.get("LISTEN_FDS") == "1":
        return {"fd": SD_LISTEN_FDS_START}
    if settings.listen_socket is not None:
        return {"uds": str(settings.listen_socket)}
    return {"host": settings.listen_host, "port": settings.listen_port}


def main() -> None:
    settings = get_settings()
    configure_logging(
        settings.log_level, LokiSettings(), secrets=header_secrets(os.environ)
    )
    try:
        app = create_app(settings)
    except CredentialError as exc:
        raise SystemExit(f"nsls2api-graph-lookup: {exc}") from exc
    # The access log is off: its lines hold the URL, which holds the identifier looked up.
    uvicorn.run(
        app,
        log_config=None,
        access_log=False,
        **listen_options(settings, os.environ, os.getpid()),
    )


if __name__ == "__main__":
    main()
