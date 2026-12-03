"""Push logs to Loki, as JSON lines, when it is configured.

Configured from the environment, with nothing site-specific in the code:

``LOKI_URL``                 push endpoint; empty turns pushing off
``LOKI_PUSH_SECRET``         the secret that authorises a push
``LOKI_PUSH_SECRET_HEADER``  name of the request header that carries the secret
``LOKI_ENVIRONMENT``         value of the ``deployment_environment_name`` label
``LOKI_HOST``                value of the ``host`` label (default: this host's name)

Only ``service_name``, ``deployment_environment_name`` and ``host`` are labels. The
level and everything else stay in the JSON line, where Loki can filter on them.
Credentials are masked in every line before it leaves the process.
"""

import functools
import logging
import socket
import sys
import threading
import traceback
from collections.abc import Callable
from typing import Any

from loki_logger_handler.formatters.logger_formatter import LoggerFormatter
from loki_logger_handler.loki_logger_handler import LokiLoggerHandler
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from nsls2api_graph_lookup.redaction import MaskingFilter, make_redactor, redact_value

log = logging.getLogger(__name__)

SERVICE_NAME = "nsls2api-graph-lookup"

# (connect, read) seconds for each push.
PUSH_TIMEOUT = (5.0, 10.0)

# Record attributes meant for the console, which the library would copy into every line.
_CONSOLE_ONLY_FIELDS = ("asctime", "color_message")


class LokiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LOKI_", extra="ignore")

    url: str = ""
    push_secret: SecretStr = SecretStr("")
    push_secret_header: str = ""
    environment: str = ""
    host: str = ""


class SerializedLokiHandler(LokiLoggerHandler):
    """LokiLoggerHandler whose queue drains run one at a time, and that flushes.

    The library drains with ``while not buffer.empty(): buffer.get()``. When its sender
    thread and the send at exit both see the last record, one takes it and the other
    blocks in ``get()`` forever, so shutdown hangs. It also never flushes on
    ``logging.shutdown()``.

    Overrides the private ``_send()`` of loki-logger-handler 1.1.2 (pinned): recheck
    this on an upgrade.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Before super().__init__(), which starts the sender thread.
        self._send_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def _send(self) -> None:
        with self._send_lock:
            super()._send()

    def flush(self) -> None:
        self._send()


class RedactingFormatter(LoggerFormatter):
    """The library's formatter, with credentials masked and a traceback at every level.

    Every field is made JSON-serializable and masked, nested values included. The
    library adds a traceback only to records whose level starts with "ER"; here any
    record with an exception gets one.
    """

    def __init__(self, redact: Callable[[str], str]) -> None:
        super().__init__()
        self._redact = redact

    def format(
        self, record: logging.LogRecord
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        formatted, loki_metadata = super().format(record)
        for key in _CONSOLE_ONLY_FIELDS:
            formatted.pop(key, None)
        if record.exc_info or record.exc_text:
            formatted["stacktrace"] = record.exc_text or "".join(
                traceback.format_exception(*record.exc_info)
            )
        return redact_value(formatted, self._redact), loki_metadata


class _StderrHandler(logging.StreamHandler):
    """A stream handler that looks up ``sys.stderr`` each time, so it never holds a stale one."""

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self):
        return sys.stderr


class _OneLine(logging.Filter):
    """The library logs a failed push with a chained traceback; one line says what failed."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = " ".join(record.getMessage().split())
        record.args = None
        record.exc_info = None
        record.exc_text = None
        return True


def build_loki_handler(
    settings: LokiSettings, redact: Callable[[str], str] | None = None
) -> logging.Handler | None:
    """The handler to attach, or None when pushing is off or not fully configured."""
    if not settings.url:
        return None
    secret = settings.push_secret.get_secret_value()
    if not (secret and settings.push_secret_header):
        log.warning(
            "Loki logging is off: LOKI_URL is set, but LOKI_PUSH_SECRET and "
            "LOKI_PUSH_SECRET_HEADER are not both set"
        )
        return None

    redact = redact or make_redactor([secret])
    labels = {
        "service_name": SERVICE_NAME,
        "deployment_environment_name": settings.environment,
        "host": settings.host or socket.getfqdn(),
    }
    handler = SerializedLokiHandler(
        url=settings.url,
        labels={key: value for key, value in labels.items() if value},
        additional_headers={settings.push_secret_header: secret},
        default_formatter=RedactingFormatter(redact),
        enable_self_errors=True,
    )
    # Report a failed push on stderr (the journal), masked and on one line, and never
    # back into Loki.
    console = _StderrHandler()
    console.addFilter(MaskingFilter(redact))  # before the line is flattened
    console.addFilter(_OneLine())
    handler.debug_logger.propagate = False
    handler.debug_logger.handlers.clear()
    handler.debug_logger.addHandler(console)
    # The library posts without a network timeout, so a Loki that accepts the connection
    # but never answers would block its sender, and its send at exit, forever.
    session = handler.request.session
    session.request = functools.partial(session.request, timeout=PUSH_TIMEOUT)
    return handler
