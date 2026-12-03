"""Keep credentials out of log lines, whether they go to the journal or to Loki."""

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import quote, quote_plus, unquote

REDACTED = "[REDACTED]"

# Shorter values are not masked: replacing them would mangle ordinary text.
MIN_SECRET_LENGTH = 8

# Credentials that have a recognisable shape, whether or not they were configured.
_PATTERNS = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
        REDACTED,
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        REDACTED,
    ),
)

# A field with a name like this is masked whole, whatever it holds.
_SENSITIVE_FIELD = re.compile(
    r"secret|token|password|passwd|authorization|private_key|api_key", re.IGNORECASE
)


def header_secrets(environ: Mapping[str, str]) -> list[str]:
    """The values of the OTLP header settings (``name=value,name=value``): they carry a credential."""
    secrets = []
    for name in ("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS"):
        for pair in environ.get(name, "").split(","):
            _, found, value = pair.partition("=")
            if found and value.strip():
                secrets.append(unquote(value.strip()))
    return secrets


def secret_forms(secrets: Iterable[str]) -> list[str]:
    """Every form a configured secret can take in a log line, longest first.

    As given, stripped, URL-decoded, URL-encoded, and escaped as in a repr (a
    library may quote a header value it rejects). Longest first, so a longer form is
    replaced before a shorter one inside it.
    """
    forms: set[str] = set()
    for secret in secrets:
        for raw in {secret, unquote(secret)}:
            forms.update(
                {
                    raw,
                    raw.strip(),
                    repr(raw)[1:-1],
                    quote(raw),
                    quote(raw, safe=""),
                    quote_plus(raw),
                }
            )
    return sorted(
        (form for form in forms if len(form) >= MIN_SECRET_LENGTH),
        key=len,
        reverse=True,
    )


def make_redactor(secrets: Iterable[str] = ()) -> Callable[[str], str]:
    forms = secret_forms(secrets)

    def redact(text: str) -> str:
        for form in forms:
            text = text.replace(form, REDACTED)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    return redact


def redact_value(value: Any, redact: Callable[[str], str]) -> Any:
    """``value`` as JSON-serializable data, with ``redact`` applied to all text.

    Goes into dicts, lists and tuples. A value under a field with a sensitive name is
    replaced whole. Anything that is not a JSON scalar becomes its ``str()``, because
    the Loki library serializes a whole batch at once and one value it cannot serialize
    would lose every record in that batch.
    """
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {
            redact(str(key)): (
                REDACTED
                if _SENSITIVE_FIELD.search(unquote(str(key)))
                else redact_value(item, redact)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_value(item, redact) for item in value]
    return redact(str(value))


class MaskingFilter(logging.Filter):
    """Mask credentials in a record's message, traceback and stack before any handler sees it."""

    def __init__(self, redact: Callable[[str], str]) -> None:
        super().__init__()
        self._redact = redact

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.getMessage())
        record.args = None
        if record.exc_info or record.exc_text:
            # Format the traceback now, so that it is masked too.
            record.exc_text = self._redact(
                record.exc_text or logging.Formatter().formatException(record.exc_info)
            )
            record.exc_info = None
        if record.stack_info:
            # The standard formatter appends this on its own, after the traceback.
            record.stack_info = self._redact(record.stack_info)
        return True
