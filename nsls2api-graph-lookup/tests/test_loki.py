import gzip
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr

from nsls2api_graph_lookup.logs import configure_logging
from nsls2api_graph_lookup.loki import (
    PUSH_TIMEOUT,
    SERVICE_NAME,
    LokiSettings,
    build_loki_handler,
)

SECRET = "push-secret-value-1234"
HEADER = "x-push-secret"
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


class Capture:
    def __init__(self) -> None:
        self.pushes: list[tuple[dict[str, str], dict]] = []
        self.status = 204


@pytest.fixture
def loki_server():
    capture = Capture()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            capture.pushes.append(
                ({k.lower(): v for k, v in self.headers.items()}, json.loads(body))
            )
            self.send_response(capture.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05), daemon=True
    ).start()
    capture.url = f"http://127.0.0.1:{server.server_port}/push"
    yield capture
    server.shutdown()


def settings(url, **options):
    base = {
        "url": url,
        "push_secret": SecretStr(SECRET),
        "push_secret_header": HEADER,
        "environment": "development",
        "host": "api-dev1.example.org",
    }
    return LokiSettings(**(base | options))


@pytest.fixture
def attached(loki_server):
    """The Loki handler attached as configure_logging does, and removed again."""
    handler = configure_logging("DEBUG", settings(loki_server.url))
    yield handler
    handler.flush()
    for name in ("nsls2api_graph_lookup", "uvicorn.error"):
        logging.getLogger(name).removeHandler(handler)


def pushed_lines(capture: Capture) -> list[dict]:
    lines = []
    for _, body in capture.pushes:
        for stream in body["streams"]:
            lines += [json.loads(line) for _, line in stream["values"]]
    return lines


def pushed_text(capture: Capture) -> str:
    return json.dumps([body for _, body in capture.pushes])


def test_off_when_there_is_no_url():
    assert build_loki_handler(LokiSettings()) is None


def test_off_and_says_so_when_the_secret_or_its_header_is_missing(caplog):
    for options in ({"push_secret": SecretStr("")}, {"push_secret_header": ""}):
        with caplog.at_level("WARNING"):
            assert build_loki_handler(settings("http://x/push", **options)) is None
    assert "Loki logging is off" in caplog.text


def test_the_secret_goes_in_the_configured_header_and_the_labels_are_the_standard_three(
    attached, loki_server
):
    logging.getLogger("nsls2api_graph_lookup.app").info("hello")
    attached.flush()
    headers, body = loki_server.pushes[0]
    assert headers[HEADER] == SECRET
    assert body["streams"][0]["stream"] == {
        "service_name": SERVICE_NAME,
        "deployment_environment_name": "development",
        "host": "api-dev1.example.org",
    }


def test_the_level_is_in_the_line_not_a_label(attached, loki_server):
    logging.getLogger("nsls2api_graph_lookup").warning("careful")
    attached.flush()
    line = pushed_lines(loki_server)[0]
    assert line["level"] == "WARNING"
    assert line["message"] == "careful"
    assert "level" not in loki_server.pushes[0][1]["streams"][0]["stream"]


def test_the_host_label_defaults_to_the_hostname(loki_server):
    handler = build_loki_handler(settings(loki_server.url, host=""))
    assert handler.labels["host"]


def test_empty_labels_are_left_out(loki_server):
    handler = build_loki_handler(settings(loki_server.url, environment=""))
    assert "deployment_environment_name" not in handler.labels


def test_only_the_service_and_uvicorn_error_loggers_are_pushed(attached, loki_server):
    logging.getLogger("some.other.library").error("not ours")
    logging.getLogger("uvicorn.error").error("ours")
    logging.getLogger("nsls2api_graph_lookup.graph").error("ours too")
    attached.flush()
    assert [line["message"] for line in pushed_lines(loki_server)] == [
        "ours",
        "ours too",
    ]
    assert attached not in logging.getLogger().handlers


def test_secrets_never_reach_loki(attached, loki_server):
    log = logging.getLogger("nsls2api_graph_lookup.auth")
    log.error("push %s and token %s", SECRET, JWT)
    log.error("header Authorization: Bearer abcdef0123456789")
    log.error("with extra", extra={"client_secret": "hidden-value", "data": {"k": JWT}})
    try:
        raise RuntimeError(f"failed with {SECRET}")
    except RuntimeError:
        log.exception("trace")
    attached.flush()
    text = pushed_text(loki_server)
    for secret in (SECRET, JWT, "abcdef0123456789", "hidden-value"):
        assert secret not in text
    assert "RuntimeError" in text


def test_a_traceback_is_pushed_at_every_level(attached, loki_server):
    try:
        _ = 1 / 0
    except ZeroDivisionError:
        logging.getLogger("nsls2api_graph_lookup").warning("oops", exc_info=True)
    attached.flush()
    assert "ZeroDivisionError" in pushed_lines(loki_server)[0]["stacktrace"]


def test_a_value_that_cannot_be_serialized_does_not_lose_the_batch(
    attached, loki_server
):
    log = logging.getLogger("nsls2api_graph_lookup")
    log.info("fine")
    log.info("odd", extra={"thing": object()})
    attached.flush()
    assert [line["message"] for line in pushed_lines(loki_server)] == ["fine", "odd"]


def test_pushes_have_a_network_timeout(loki_server):
    handler = build_loki_handler(settings(loki_server.url))
    assert handler.request.session.request.keywords["timeout"] == PUSH_TIMEOUT


def test_concurrent_sends_do_not_hang_on_the_last_record(attached, loki_server):
    logging.getLogger("nsls2api_graph_lookup").info("one")
    threads = [threading.Thread(target=attached.flush) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
    assert len(pushed_lines(loki_server)) == 1


def test_a_failed_push_is_reported_on_stderr_without_the_secret(
    capsys, attached, loki_server
):
    loki_server.status = 500
    logging.getLogger("nsls2api_graph_lookup").info("lost")
    attached.flush()
    err = capsys.readouterr().err
    assert "Error while sending logs" in err
    assert SECRET not in err
    assert err.count("\n") == 1  # one line, no chained traceback


def test_the_journal_output_is_masked_too(loki_server, caplog):
    handler = configure_logging("INFO", settings(loki_server.url))
    try:
        logging.getLogger("nsls2api_graph_lookup").error("token %s and %s", JWT, SECRET)
    finally:
        for name in ("nsls2api_graph_lookup", "uvicorn.error"):
            logging.getLogger(name).removeHandler(handler)
        handler.flush()
    assert "token" in caplog.text
    assert JWT not in caplog.text
    assert SECRET not in caplog.text


async def test_no_identifier_reaches_loki_when_a_lookup_fails(
    attached, loki_server, make_graph
):
    import httpx2

    from nsls2api_graph_lookup.app import create_app

    graph, _, _ = make_graph(httpx2.Response(500), max_retries=0)
    app = create_app(graph=graph)
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://lookup"
    )
    response = await http.get("/v1/users/by-life-number/998877")
    assert response.status_code == 503
    attached.flush()
    text = pushed_text(loki_server)
    assert "reason=graph_error" in text
    assert "998877" not in text


async def test_buffered_lines_are_sent_when_the_application_shuts_down(
    attached, loki_server
):
    from nsls2api_graph_lookup.app import create_app
    from nsls2api_graph_lookup.graph import GraphClient

    class NoTokens:
        async def token(self, *, force_refresh=False):
            return "t"

    import httpx2

    graph = GraphClient(httpx2.AsyncClient(), NoTokens())
    app = create_app(graph=graph)
    async with app.router.lifespan_context(app):
        logging.getLogger("nsls2api_graph_lookup").warning("last words")
        assert loki_server.pushes == []
    assert [line["message"] for line in pushed_lines(loki_server)] == ["last words"]
