import logging

# These libraries log request URLs, and the URLs hold the identifiers being looked up
# (life numbers, usernames, e-mail addresses), so they stay at WARNING or above.
QUIET_LOGGERS = ("httpx2", "httpcore2", "msal", "urllib3")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(levelname)s %(name)s: %(message)s",  # journald adds the time
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
