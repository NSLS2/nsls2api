import gzip
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.metrics.v1.metrics_pb2 import AggregationTemporality

from nsls2api_graph_lookup.logs import configure_logging
from nsls2api_graph_lookup.metrics import Metrics
from nsls2api_graph_lookup.redaction import header_secrets

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


class Capture:
    def __init__(self) -> None:
        self.requests: list[
            tuple[str, dict[str, str], ExportMetricsServiceRequest]
        ] = []

    def metrics(self) -> dict:
        found = {}
        for _, _, request in self.requests:
            for resource_metrics in request.resource_metrics:
                for scope in resource_metrics.scope_metrics:
                    for metric in scope.metrics:
                        found[metric.name] = metric
        return found

    def resource(self) -> dict:
        resource = self.requests[0][2].resource_metrics[0].resource
        return {a.key: a.value.string_value for a in resource.attributes}


@pytest.fixture
def otlp_server(monkeypatch):
    capture = Capture()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            request = ExportMetricsServiceRequest()
            request.ParseFromString(body)
            headers = {k.lower(): v for k, v in self.headers.items()}
            capture.requests.append((self.path, headers, request))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05), daemon=True
    ).start()
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        f"http://127.0.0.1:{server.server_port}/v1/metrics",
    )
    yield capture
    server.shutdown()


def test_nothing_is_pushed_unless_an_endpoint_is_set():
    metrics = Metrics()
    assert metrics.exports_otlp is False
    metrics.shutdown()


def test_the_generic_endpoint_alone_does_not_turn_pushing_on(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    assert Metrics().exports_otlp is False


def test_prometheus_names_end_in_total_and_carry_no_otel_labels():
    metrics = Metrics()
    metrics.lookup("life_number", "found")
    metrics.graph_request("ok")
    metrics.failure("graph_error")
    text = metrics.render().decode()
    assert 'graph_lookup_lookups_total{kind="life_number",result="found"} 1.0' in text
    assert 'graph_lookup_graph_requests_total{outcome="ok"} 1.0' in text
    assert 'graph_lookup_failures_total{reason="graph_error"} 1.0' in text
    assert "otel_scope" not in text
    assert "target_info" not in text


def test_each_instance_has_its_own_counts():
    one, two = Metrics(), Metrics()
    one.lookup("username", "found")
    assert "graph_lookup_lookups_total" not in two.render().decode()


def test_pushes_cumulative_counters_over_otlp_with_the_headers_from_the_environment(
    otlp_server, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "x-push-secret=value-1234")
    metrics = Metrics()
    assert metrics.exports_otlp is True
    metrics.lookup("username", "found")
    metrics.lookup("username", "found")
    metrics.shutdown()  # sends what is pending

    path, headers, _ = otlp_server.requests[0]
    assert path == "/v1/metrics"
    assert headers["x-push-secret"] == "value-1234"
    lookups = otlp_server.metrics()["graph_lookup_lookups"]
    assert lookups.sum.is_monotonic
    assert (
        lookups.sum.aggregation_temporality
        == AggregationTemporality.AGGREGATION_TEMPORALITY_CUMULATIVE
    )
    point = lookups.sum.data_points[0]
    assert point.as_int == 2
    assert {a.key: a.value.string_value for a in point.attributes} == {
        "kind": "username",
        "result": "found",
    }


def test_temporality_stays_cumulative_whatever_the_environment_says(
    otlp_server, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "delta")
    metrics = Metrics()
    metrics.lookup("email", "not_found")
    metrics.shutdown()
    lookups = otlp_server.metrics()["graph_lookup_lookups"]
    assert (
        lookups.sum.aggregation_temporality
        == AggregationTemporality.AGGREGATION_TEMPORALITY_CUMULATIVE
    )


def test_the_resource_names_the_service_and_the_instance(otlp_server):
    metrics = Metrics()
    metrics.lookup("email", "found")
    metrics.shutdown()
    assert otlp_server.resource() == {
        "service.name": "nsls2api-graph-lookup",
        "service.instance.id": socket.getfqdn(),
    }


def test_the_environment_overrides_the_resource(otlp_server, monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "other-name")
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        "service.instance.id=api-dev1.example.org,service.namespace=group,host=api-dev1.example.org",
    )
    metrics = Metrics()
    metrics.lookup("email", "found")
    metrics.shutdown()
    assert otlp_server.resource() == {
        "service.name": "other-name",
        "service.instance.id": "api-dev1.example.org",
        "service.namespace": "group",
        "host": "api-dev1.example.org",
    }


def test_header_values_are_found_for_masking():
    environ = {
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "x-push-secret=abc%2Fdef12345,other=plain-value",
        "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer token-value",
    }
    assert header_secrets(environ) == [
        "abc/def12345",
        "plain-value",
        "Bearer token-value",
    ]
    assert header_secrets({}) == []


def test_the_otlp_header_secret_is_masked_in_logs(caplog):
    import logging

    secret = "otlp-header-secret-9876"
    environ = {"OTEL_EXPORTER_OTLP_METRICS_HEADERS": f"x-push-secret={secret}"}
    configure_logging("INFO", secrets=header_secrets(environ))
    logging.getLogger("nsls2api_graph_lookup").error(
        "export failed: header %s and %s", secret, JWT
    )
    assert "export failed" in caplog.text
    assert secret not in caplog.text
    assert JWT not in caplog.text
