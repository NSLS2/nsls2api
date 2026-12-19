# nsls2api-graph-lookup

A small service that runs on each NSLS-II API host. It signs in to Microsoft Graph as the
host's Entra app, looks up accounts, and returns a few fields of each to nsls2api over a
local socket. nsls2api holds no key and no Graph token, and cannot run arbitrary Graph
queries: it can only ask the questions below.

It replaces the calls nsls2api makes to the BNL People API for usernames.

## The contract

| Request | Looks up by |
| --- | --- |
| `GET /v1/users/by-life-number/{life_number}` | `employeeId` |
| `GET /v1/users/by-username/{username}` | `onPremisesSamAccountName` |
| `GET /v1/users/by-email/{email}` | `mail`, then `extensionAttribute13` when `mail` is empty |

| Status | Meaning |
| --- | --- |
| 200 | Found. The body has `username` and, when Graph has them, `life_number`, `email`, `display_name`, `first_name`, `last_name` and `account_enabled`. |
| 404 | Graph answered, and no account matches. Only this status means "not found". |
| 503 | No usable answer: no token, Graph unreachable, throttled, an error, an unexpected body, an unexpected error, or accounts that cannot be chosen from (several personal accounts, or none). The body is `{"error": "lookup_failed", "reason": "..."}`. |
| 422 | The identifier is malformed. No request is made to Graph. |

**A caller must treat 503 as "unknown" and keep what it has stored.** It must never read it
as "not found": a fault that looks like "not found" could incorrectly empty the proposal groups.

Other routes: `GET /healthz` (the process is up), `GET /readyz` (a Graph token can be
obtained, and nothing more), `GET /metrics` (Prometheus) and `GET /openapi.json`.

### Several accounts for one identifier

Graph can return more than one account for a life number: the person's own account, admin,
service or test accounts that carry the same number, and a cloud-only account. Only accounts
with an on-premises username count. Of those, the answer is the personal account, the one whose
`employeeType` is `1` (the AD account type: `2`, `4`, `5` and `6` are admin, service and other
accounts). Several personal accounts fail with reason `ambiguous`. Accounts with a username but
none that is personal (a service or admin account on its own, or an account that has no
`employeeType` in Entra) fail with reason `no_personal_account`, never as "not found", so a gap
in Entra cannot remove a person from the proposal groups. The rule is the same for lookups by
life number, username and e-mail, so a service account looked up by its own username fails.

An account in the answer that has no `onPremisesSamAccountName` field, or one that is not text or
null, makes the lookup fail with reason `bad_response`: the service selects the field, so Graph
returns it, as null for a cloud-only account.

Graph returns a long result in pages. The service collects the matches from every page
before it chooses (it follows `@odata.nextLink`, only to the Graph host), and fails with reason
`too_many_results` if there are more than 5 pages.

## Configuration

Environment variables, set by the systemd unit.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GRAPH_LOOKUP_TENANT_ID` | required | Entra tenant. |
| `GRAPH_LOOKUP_CLIENT_ID` | required | Client ID of the host's Entra app. |
| `GRAPH_LOOKUP_KEY_FILE` | required | PEM private key of the app. May also hold the certificate. |
| `GRAPH_LOOKUP_CERTIFICATE_FILE` | required | Public certificate: base64 DER (as in NSLS2/bicep) or PEM. Must match the key. |
| `GRAPH_LOOKUP_CA_BUNDLE` | system trust store | CA bundle for Entra and Graph, when the system trust store is not enough. |
| `GRAPH_LOOKUP_REQUEST_TIMEOUT` | `10` | Seconds per request to Graph. |
| `GRAPH_LOOKUP_MAX_RETRIES` | `2` | Retries on timeouts, 429 and 5xx, with `Retry-After` honoured (up to `GRAPH_LOOKUP_MAX_RETRY_WAIT`, 30 s). |
| `GRAPH_LOOKUP_MAX_CONCURRENCY` | `8` | Simultaneous requests to Graph. |
| `GRAPH_LOOKUP_LISTEN_SOCKET`, `_LISTEN_HOST`, `_LISTEN_PORT` | none, `127.0.0.1`, `8081` | Where to listen when systemd does not pass a socket (development). |
| `GRAPH_LOOKUP_LOG_LEVEL` | `INFO` | |

A missing or unusable key or certificate stops the service at start-up with a clear
message. A fault in Entra or Graph does not: lookups answer 503 and the failure counters
say so. `/readyz` reports only that a token can be obtained, so it shows an Entra or
certificate fault but not a Graph outage; it makes no request to Graph. Watch
`graph_lookup_graph_requests_total` and `graph_lookup_failures_total` for that.

## Running

The intended way is a systemd socket unit: systemd creates the socket with the right group
and mode (`SocketMode=0660`) and passes it to the service (`LISTEN_FDS`). When uvicorn
creates a unix socket itself it makes it mode 0666, so use `GRAPH_LOOKUP_LISTEN_SOCKET`
only in a directory that only the intended users can enter.

```bash
uv sync --frozen
uv run nsls2api-graph-lookup
```

Install with `uv sync --frozen` from the committed `uv.lock`, and never resolve
dependencies when the service starts.

## Metrics

Four counters, defined once with OpenTelemetry and exposed two ways:

| Name | Labels |
| --- | --- |
| `graph_lookup_lookups_total` | `kind` (`life_number`, `username`, `email`), `result` (`found`, `not_found`, `failed`) |
| `graph_lookup_graph_requests_total` | `outcome` (`ok`, `unauthorized`, `throttled`, `error`, `unreachable`) |
| `graph_lookup_failures_total` | `reason` |
| `graph_lookup_selections_total` | `kind`, `matched` and `usable` (`0`, `1`, `2`, `3+`), `choice` (`none`, `cloud_only`, `account_type`, `ambiguous`, `no_personal_account`) |

- `graph_lookup_selections_total` counts each Graph query by how many accounts matched
  (`matched`), how many of those had an on-premises username (`usable`) and how one was chosen
  (`choice`): `none` (no account), `cloud_only` (accounts, none with a username),
  `account_type` (one personal account, `employeeType` `1`), `ambiguous` (several personal
  accounts) or `no_personal_account` (accounts with a username, none personal). The last two
  are failures. It shows how often an identifier has more than one account and how the service
  resolved it. `matched` and `usable` count what Graph returned; in the e-mail fallback, accounts
  that have a `mail` are counted there but cannot be chosen, so `choice` is `none` although
  `matched` is above 0. An e-mail lookup that falls back to the second query is counted twice.
- `GET /metrics` serves them in the Prometheus text format.
- When `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` is set they are also pushed over OTLP/HTTP, with
  the standard OpenTelemetry settings: `OTEL_EXPORTER_OTLP_METRICS_HEADERS`,
  `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_SERVICE_NAME` and `OTEL_METRIC_EXPORT_INTERVAL`. Nothing is
  pushed unless that endpoint is set; the generic `OTEL_EXPORTER_OTLP_ENDPOINT` does not turn it on.
- The values are always cumulative, whatever `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE`
  says, because receivers commonly refuse delta values.
- The resource has `service.name` (`nsls2api-graph-lookup`) and `service.instance.id` (the host's
  fully qualified name), unless the environment sets them. Set `service.instance.id` to the
  host name when you override the resource: a random value starts new series at every restart.
- The counters are named without `_total`; both exporters add it, so the OTLP name and the
  Prometheus name end up the same.
- The values of the OTLP header settings are masked in logs.

## Logging to Loki

Logs always go to stderr (the journal). They are also pushed to Loki, as JSON lines, when
this is configured through the environment. Nothing site-specific is in the code.

| Variable | Meaning |
| --- | --- |
| `LOKI_URL` | Push endpoint. Empty (the default) turns pushing off. |
| `LOKI_PUSH_SECRET` | The secret that authorises a push. |
| `LOKI_PUSH_SECRET_HEADER` | Name of the request header that carries the secret. |
| `LOKI_ENVIRONMENT` | Value of the `deployment_environment_name` label. |
| `LOKI_HOST` | Value of the `host` label. Defaults to the host's fully qualified name. |

If `LOKI_URL` is set but the secret or its header name is not, pushing stays off and a
warning says so.

- The stream labels are `service_name` (`nsls2api-graph-lookup`), `deployment_environment_name`
  and `host`. The level and everything else are in the JSON line, not labels.
- Only the service's own loggers and uvicorn's error logger are pushed, not third-party
  libraries.
- Credentials are masked before a line leaves the process, in the journal and in Loki: the
  configured push secret, bearer tokens, JWTs and PEM private keys, and any field whose name
  looks like a secret. A failed push is reported on stderr, masked, in one line.
- Pushes have a network timeout. Buffered lines are sent every few seconds and when the
  application shuts down.

## What it logs and keeps

No identifier (life number, username, e-mail) and no account data is logged or kept: the
uvicorn access log is off, and `httpx2`, `httpcore2`, `msal` and `urllib3` are held at
WARNING because their request lines hold the URL. Logs and metrics carry only the kind of
lookup, the result and a short reason. An unexpected error is logged as its type only, and
the answer is 503 with reason `internal`. Nothing is cached between requests, apart from the
Graph token that MSAL keeps in memory.

## Development

```bash
uv sync --frozen
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

The tests use a mocked Graph and need no network or credentials.

Lookups use Graph "advanced queries" (`$count` and `ConsistencyLevel: eventual`), which
Graph needs for `onPremisesSamAccountName` and `extensionAttribute13`. A new account can
take a short time to appear in them.

## The certificate thumbprint

MSAL is given the SHA-1 thumbprint of the certificate, which is how Entra identifies the
certificate registered on the app. The thumbprint names the certificate; it protects
nothing. The assertion is signed with the private key.
