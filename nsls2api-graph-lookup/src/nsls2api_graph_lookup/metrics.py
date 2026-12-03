from prometheus_client import CollectorRegistry, Counter


class Metrics:
    """Counters on a registry of their own, so each app (and each test) starts at zero."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.lookups = Counter(
            "graph_lookup_lookups_total",
            "Lookups answered, by kind and result (found, not_found, failed).",
            ["kind", "result"],
            registry=self.registry,
        )
        self.graph_requests = Counter(
            "graph_lookup_graph_requests_total",
            "Requests to Microsoft Graph, by outcome.",
            ["outcome"],
            registry=self.registry,
        )
        self.failures = Counter(
            "graph_lookup_failures_total",
            "Failed lookups, by reason.",
            ["reason"],
            registry=self.registry,
        )
