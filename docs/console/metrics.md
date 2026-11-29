# Metrics

`GET /metrics` serves fleet and console metrics in the Prometheus text format, for Prometheus, the Datadog agent's `openmetrics` check or the OpenTelemetry collector. It is off by default. `TFWORKER_CONSOLE_METRICS` turns it on:

- `token` serves it on the console's port to a bearer token with the `metrics` role (see [API tokens](access.md#api-tokens)). A scrape answers 503 when the database can't be reached to check the token.
- `port` serves it without auth on a separate listener (`TFWORKER_CONSOLE_METRICS_HOST` and `TFWORKER_CONSOLE_METRICS_PORT`, `0.0.0.0:9090` by default), and not on the console's port. Keep that port inside the cluster. A port already in use stops the console from starting rather than leaving it without metrics.

## Fleet metrics

Fleet metrics are read from the projection when scraped, so every replica reports the same values: scrape one replica, or deduplicate on the `instance` label or aggregate with `max`. They are cached for `TFWORKER_CONSOLE_METRICS_CACHE_SECONDS` (30), and a scrape never reconciles or reads the stores. Every deployment reports every health, both lock states and a pending plan count, so a recovery reads as 0 rather than as a series that went away. Labels are only `store`, `deployment`, `group` and `definition`, so cardinality is bounded by the fleet; `TFWORKER_CONSOLE_METRICS_DEFINITION_LABEL=false` drops `definition` for very large fleets.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `tfworker_console_definitions` | store, deployment, group, health | Definitions by [health](screens.md#health). The `changes` value replaced `drifted` and `pending`, so alerts on those need updating. |
| `tfworker_console_pending_plans` | store, deployment, group | Saved plans waiting to be applied (not expired ones). |
| `tfworker_console_oldest_pending_plan_age_seconds` | store, deployment, group | Age of the oldest of them. |
| `tfworker_console_locks` | store, deployment, group, state | Held state locks, `live` or `stale`. |
| `tfworker_console_last_apply_age_seconds` | store, deployment, group, definition | Seconds since the last successful apply. When the last apply failed, the run records the console still holds say when one last succeeded; with none, there is no sample. Without the definition label, the oldest in the deployment. |
| `tfworker_console_applies` | store | Definition applies in the last 7 days; 0 for a store with none. |
| `tfworker_console_local_module_applies` | store | Of those, applies that used a module from a local path: a trend to watch, not an alert. |
| `tfworker_console_store_last_reconcile_timestamp_seconds` | store | When the store last finished reconciling, on any replica. |
| `tfworker_console_store_reconcile_ok` | store | 1 when that reconcile had no errors. |
| `tfworker_console_projection_up` | | 1 when the projection could be read; the fleet metrics are left out otherwise. |

## Console metrics

These are each replica's own:

| Metric | Labels | Meaning |
| --- | --- | --- |
| `tfworker_console_http_requests_total` | route, method, status | Requests answered, by route template such as `/definitions/{name:path}` (`unmatched` for no route). Non-standard methods count as `other`. Probes and scrapes are counted too. |
| `tfworker_console_http_request_duration_seconds` | route, method | Latency histogram, to the start of the response (a streamed body isn't included). |
| `tfworker_console_reconcile_last_duration_seconds` | store | How long this replica's last reconcile of the store took, not counting time waiting for another reconcile of it. |
| `tfworker_console_reconcile_objects_read_total` | store | Objects read while reconciling. |
| `tfworker_console_reconcile_errors_total` | store | Objects, deployments or whole reconciles that failed. |
| `tfworker_console_events_total` | type, outcome | [Events](events.md) taken from the queue: `applied`, `unchanged`, `ignored`, `dropped`, `busy` or `failed`. |

## Scraping

A Datadog agent check, with the token in a secret:

``` yaml
instances:
  - openmetrics_endpoint: https://console.example.com/metrics
    namespace: tfworker
    metrics: ["tfworker_console_.*"]
    headers:
      Authorization: "Bearer ENC[console_metrics_token]"
```

A Prometheus scrape of the separate listener:

``` yaml
scrape_configs:
  - job_name: tfworker-console
    static_configs:
      - targets: ["tfworker-console.tools.svc:9090"]
```

In Kubernetes, the [Helm chart](install.md#helm-chart) can set up the listener, its Service and a ServiceMonitor, or the [Datadog check](install.md#datadog) by Autodiscovery.
