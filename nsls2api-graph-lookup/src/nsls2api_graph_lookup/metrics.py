"""Metrics, defined once and exposed two ways.

``/metrics`` serves them in the Prometheus text format. When
``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` is set they are also pushed over OTLP/HTTP, with
the standard OpenTelemetry settings: ``OTEL_EXPORTER_OTLP_METRICS_HEADERS``,
``OTEL_RESOURCE_ATTRIBUTES``, ``OTEL_SERVICE_NAME`` and ``OTEL_METRIC_EXPORT_INTERVAL``.
Nothing is pushed unless that endpoint is set.

The counters are named without ``_total``: both exporters add it, so that the Prometheus
name and the name a backend stores for the OTLP metric are the same, for example
``graph_lookup_lookups_total``.
"""

import os
import socket

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.sdk.metrics import (
    Counter,
    Histogram,
    MeterProvider,
    ObservableCounter,
    ObservableGauge,
    ObservableUpDownCounter,
    UpDownCounter,
)
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import OTELResourceDetector, Resource
from prometheus_client import CollectorRegistry, generate_latest

SERVICE_NAME = "nsls2api-graph-lookup"
OTLP_METRICS_ENDPOINT = "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"

# Cumulative values only: the receiving side refuses delta metrics, and the environment
# must not be able to switch this.
_CUMULATIVE = {
    kind: AggregationTemporality.CUMULATIVE
    for kind in (
        Counter,
        Histogram,
        ObservableCounter,
        ObservableGauge,
        ObservableUpDownCounter,
        UpDownCounter,
    )
}


def bucket(count: int) -> str:
    return str(count) if count < 3 else "3+"


def make_resource() -> Resource:
    """The service name and instance, which the OpenTelemetry environment variables override.

    ``service.instance.id`` is the host name, so that the same service on two hosts is two
    series, and a restart does not start a new one.
    """
    defaults = Resource(
        {"service.name": SERVICE_NAME, "service.instance.id": socket.getfqdn()}
    )
    return defaults.merge(OTELResourceDetector().detect())


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        readers: list = [
            PrometheusMetricReader(
                registry=self.registry,
                disable_target_info=True,
                scope_info_enabled=False,
            )
        ]
        self.exports_otlp = bool(os.environ.get(OTLP_METRICS_ENDPOINT))
        if self.exports_otlp:
            exporter = OTLPMetricExporter(preferred_temporality=_CUMULATIVE)
            readers.append(PeriodicExportingMetricReader(exporter))
        # The provider is not made the global one, so each app (and each test) has its own.
        self._provider = MeterProvider(resource=make_resource(), metric_readers=readers)
        meter = self._provider.get_meter("nsls2api_graph_lookup")
        self._lookups = meter.create_counter(
            "graph_lookup_lookups",
            description="Lookups answered, by kind and result (found, not_found, failed).",
        )
        self._graph_requests = meter.create_counter(
            "graph_lookup_graph_requests",
            description="Requests to Microsoft Graph, by outcome.",
        )
        self._failures = meter.create_counter(
            "graph_lookup_failures",
            description="Failed lookups, by reason.",
        )
        self._selections = meter.create_counter(
            "graph_lookup_selections",
            description=(
                "Graph queries, by how many accounts matched, how many of those had an "
                "on-premises username (usable) and how one was chosen (choice)."
            ),
        )

    def lookup(self, kind: str, result: str) -> None:
        self._lookups.add(1, {"kind": kind, "result": result})

    def graph_request(self, outcome: str) -> None:
        self._graph_requests.add(1, {"outcome": outcome})

    def failure(self, reason: str) -> None:
        self._failures.add(1, {"reason": reason})

    def selection(self, kind: str, matched: int, usable: int, choice: str) -> None:
        """One Graph query's matches. The counts are bucketed (0, 1, 2, 3+) to bound the labels."""
        self._selections.add(
            1,
            {
                "kind": kind,
                "matched": bucket(matched),
                "usable": bucket(usable),
                "choice": choice,
            },
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)

    def shutdown(self) -> None:
        """Send what is pending over OTLP, and stop the exporter."""
        self._provider.shutdown()
