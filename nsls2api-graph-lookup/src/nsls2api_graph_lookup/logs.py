import logging
from collections.abc import Iterable

from nsls2api_graph_lookup.loki import LokiSettings, build_loki_handler
from nsls2api_graph_lookup.redaction import MaskingFilter, make_redactor

# These libraries log request URLs, and the URLs hold the identifiers being looked up
# (life numbers, usernames, e-mail addresses), so they stay at WARNING or above.
QUIET_LOGGERS = ("httpx2", "httpcore2", "msal", "urllib3")

# The loggers whose records are pushed to Loki: the service's own, and uvicorn's
# start-up and error messages. Third-party libraries are left out.
LOKI_LOGGERS = ("nsls2api_graph_lookup", "uvicorn.error")


def configure_logging(
    level: str,
    loki: LokiSettings | None = None,
    secrets: Iterable[str] = (),
) -> logging.Handler | None:
    """Log to stderr (the journal) and, when configured, to Loki. Returns the Loki handler."""
    redact = make_redactor(
        [*secrets, *([loki.push_secret.get_secret_value()] if loki else [])]
    )
    logging.basicConfig(
        level=level.upper(),
        format="%(levelname)s %(name)s: %(message)s",  # journald adds the time
    )
    # basicConfig does nothing when the root logger already has handlers.
    logging.getLogger().setLevel(level.upper())
    for handler in logging.getLogger().handlers:
        handler.addFilter(MaskingFilter(redact))
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    handler = build_loki_handler(loki, redact) if loki else None
    if handler is not None:
        for name in LOKI_LOGGERS:
            logging.getLogger(name).addHandler(handler)
    return handler


def flush_logs() -> None:
    """Send what the Loki handler has buffered.

    uvicorn re-raises SIGTERM after a clean shutdown, so Python's own exit hooks, which
    would flush the handler, never run. The application calls this as it shuts down.
    """
    for name in LOKI_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            handler.flush()
