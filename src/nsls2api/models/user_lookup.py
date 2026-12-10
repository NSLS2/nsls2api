from enum import Enum
from typing import NamedTuple


class UsernameLookupStatus(Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    FAILED = "failed"


class UsernameLookupResult(NamedTuple):
    status: UsernameLookupStatus
    username: str | None = None
    # Only the Graph lookup service reports this; None when the source does not say.
    account_enabled: bool | None = None
    # Why a FAILED lookup failed, when the source says: a short code, never an identifier.
    reason: str | None = None


def is_lookup_id(value: str | None) -> bool:
    return value is not None and value.strip().casefold() not in {"", "tbd", "idk"}


def normalize_lookup_id(value: str | None) -> str | None:
    """The ID to send to a lookup source, or None for an empty ID or a placeholder.

    Every lookup path uses this, so that each source is asked for the same ID.
    """
    return value.strip() if value is not None and is_lookup_id(value) else None
