# tfworker-console

A web console for the runs, plans and locks that terraform-worker records
beside each deployment's state. It reads and curates that data; it never runs
terraform. It lives in the terraform-worker repository as its own package, so
installing `terraform-worker` never pulls in web dependencies. It ships on its
own `console-v*` tags, but depends on the worker from the same commit.

Develop from the repository root, without an identity provider:

    uv sync --all-packages
    TFWORKER_CONSOLE_AUTH=none uv run --package tfworker-console tfworker-console serve --reload

`TFWORKER_CONSOLE_AUTH=none` is development mode: everyone is an admin and
every screen shows a banner saying so. See [Sign-in and roles](#sign-in-and-roles).

Settings come from `TFWORKER_CONSOLE_*` environment variables, for example
`TFWORKER_CONSOLE_PORT=8080`.

## Try it with Docker

The image runs on its own: it keeps its database in SQLite on the `/data`
volume (`TFWORKER_CONSOLE_DATABASE_URL=sqlite:////data/console.db`) and
applies migrations at startup (`TFWORKER_CONSOLE_AUTO_MIGRATE=true`). Build it
from the repository root:

    docker build -f console/Dockerfile -t tfworker-console .

**With sample data**, no AWS needed. The demo seeds two stores, a week of
runs, saved plans and locks, so every screen has something on it:

    docker run --rm -p 127.0.0.1:8000:8000 \
      -e TFWORKER_CONSOLE_AUTH=none \
      -e TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true \
      -e TFWORKER_CONSOLE_DEMO=true \
      tfworker-console

Then open http://127.0.0.1:8000. Development mode only listens on loopback,
and inside a container the console listens on `0.0.0.0`, so
`TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true` allows that. Publishing the port
on `127.0.0.1` keeps it to your machine. The demo seeds only an empty
database and refuses one with other data in it. It has no stores to read, so
it doesn't reconcile, and it can't be combined with a stores file. Starting
without the demo flag removes a demo left in the database, so sample data
never passes for real data. Outside Docker, `tfworker-console serve --demo`
does the same with any database URL; the demo creates the schema itself.

**With your own stores**, mount a stores file (and optionally a groups file)
and give the container AWS credentials through the environment. The console
runs as its own user, which can't read a mounted `~/.aws` on Linux. The
schedule reconciles the stores:

    eval "$(aws configure export-credentials --profile readonly --format env)"
    docker run --rm -p 127.0.0.1:8000:8000 \
      -e TFWORKER_CONSOLE_AUTH=none \
      -e TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true \
      -e TFWORKER_CONSOLE_STORES_FILE=/config/stores.yaml \
      -v "$PWD/stores.yaml:/config/stores.yaml:ro" \
      -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN \
      -v tfworker-console:/data \
      tfworker-console

Stores with a `role_arn` assume it from those credentials. Temporary
credentials expire, so restart the container to refresh them.

For anything shared, turn sign-in on (see [Sign-in and roles](#sign-in-and-roles))
and point `TFWORKER_CONSOLE_DATABASE_URL` at Postgres. The image migrates the
schema at startup; replicas take turns on a Postgres advisory lock, so only
one migrates. To migrate as a separate step of a rollout instead, set
`TFWORKER_CONSOLE_AUTO_MIGRATE=false` and run `tfworker-console db upgrade`.

### Probes

Two endpoints answer without a session or a token, for a load balancer or
Kubernetes:

| Endpoint | Use it for | Answers |
| --- | --- | --- |
| `/livez` | liveness | `200` whenever the process is serving. It does no I/O, so a slow database never gets a healthy pod restarted. The body carries the console's version and the record schemas it reads. |
| `/readyz` | readiness | `200` when the database answers within 0.8 seconds and its schema is at this console's migration head, `503` otherwise. The body names each check, for example `{"status": "unavailable", "checks": {"database": "ok", "schema": "not migrated"}}`. |

Both answers fit inside the default one-second probe timeout. `/livez` runs on
the event loop, so it answers even when every request thread is waiting on a
hung database.

`/readyz` caches its answer for a second, so frequent probes don't load the
database. Probes that arrive while a check is running share it. A check that
hangs, for example on a half-open connection after a failover, is waited on
for 30 seconds and then left behind, so the console turns ready again once
the database is back. `/readyz` never reads the stores, so a slow or broken
store shows on the screens without taking the console out of rotation. A
failing database check names only the error type, so the body never carries
hostnames. Without a database (development mode only) the database check
reads `not configured` and the console is ready.

The schema must match exactly, so a rollout that changes it briefly has no
ready replicas:

- With `TFWORKER_CONSOLE_AUTO_MIGRATE=false`, a new console stays unready
  until `tfworker-console db upgrade` brings the schema to its head. Run the
  upgrade as the first step of the rollout.
- Once the schema is ahead of an old console, that console turns unready
  within a second. When the first new replica migrates at startup, the old
  ones leave rotation together, and the console is unavailable until the new
  ones pass. Expect a short gap on any release that adds a migration.

## Helm chart

`console/chart` deploys the console to Kubernetes. Released charts are
published with their image (see [Releasing](#releasing)). Until there is a
release, or to run your own build, build `console/Dockerfile`, push it to your
registry and set `image.repository` and `image.tag`. Installed from the repository, the
chart's version is `0.0.0-dev` and the image tag defaults to that too, so set
`image.tag`. A release packages the chart with its `console-v*` version:
`helm package console/chart --version 0.3.0 --app-version 0.3.0`. The chart bundles no database. Give it
Postgres through a Secret holding the SQLAlchemy URL, plus a Secret for the
session key:

    kubectl create secret generic console-db \
      --from-literal=database-url='postgresql+psycopg://console:password@db:5432/console'
    kubectl create secret generic console-session \
      --from-literal=secret-key="$(openssl rand -base64 48)"
    helm install console console/chart -f values.yaml

A values file for SSO, with stores read through IRSA:

    image:
      repository: registry.example.com/tfworker-console
      tag: 0.3.0
    database:
      existingSecret: console-db
    auth:
      mode: oidc
      publicUrl: https://console.example.com
      secretKey:
        existingSecret: console-session
      oidc:
        issuer: https://sso.example.com
        clientId: console
        clientSecret:
          existingSecret: console-oidc
      roles:
        role_mappings:
          - claim: platform
            role: admin
    serviceAccount:
      annotations:
        eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/console
    stores:
      stores:
        - name: prod
          region: us-east-1
          bucket: tfstate-prod
          prefix: terraform/{deployment}
    ingress:
      enabled: true
      className: nginx
      hosts:
        - host: console.example.com

[`values.yaml`](chart/values.yaml) documents every value. In short:

- **Config files.** `stores`, `groups` and `auth.roles` take the file's YAML
  inline, rendered into a ConfigMap. Changing one rolls the pods. Or name an
  existing ConfigMap with `storesConfigMap`, `groupsConfigMap` or
  `auth.rolesConfigMap`, holding `stores.yaml`, `groups.yaml` or `roles.yaml`.
  The chart can't see a change to your own ConfigMap. The next CronJob run
  picks it up, but the web pods read their files at startup, so restart them
  (`kubectl rollout restart`).
- **AWS credentials.** Use IRSA (annotate the service account), or put an AWS
  `config` and `credentials` file in a Secret named by
  `awsProfiles.existingSecret`. That Secret is mounted read-only, and the
  stores file names the profile.
- **Migrations.** A `pre-install,pre-upgrade` hook Job runs
  `tfworker-console db upgrade` before the new pods start, and the pods
  themselves never migrate. Set `migrations.enabled=false` to migrate another
  way; the pods stay unready until the schema is at their head (see
  [Probes](#probes)). There are no down-migrations. Once an upgrade has
  migrated, the last release's pods can't turn ready again, so `helm rollback`
  (or `--atomic`) across a migration leaves the console unready. Back up the
  database before an upgrade that migrates, and recover by rolling forward
  or by restoring that backup.
- **Reconciling.** With `reconcile.mode: cronJob` (the default), the web pods
  only serve, and a CronJob runs `tfworker-console reconcile` on
  `reconcile.schedule`. It is never run twice at once. A run is skipped if
  it can't start within `reconcile.startingDeadlineSeconds`, and stopped
  after `reconcile.activeDeadlineSeconds`, so a hung one can't hold up the
  rest. Each run also forgets stores no longer in the stores file. With
  `inPod`, every web replica reconciles every `reconcile.interval` seconds,
  taking turns per store. Each replica lists every store, so the S3 cost
  grows with replicas. The CronJob's own reconcile metrics aren't scraped, but
  `tfworker_console_store_last_reconcile_timestamp_seconds` and
  `tfworker_console_store_reconcile_ok` come from the projection and report either way.
- **Events.** `events.enabled` with `events.queueUrl` (and `roleArn` and
  `region` when needed) turns on [event ingest](#events) in the web pods.
- **Metrics.** `metrics.mode: port` serves `/metrics` on a separate container
  port (9090) behind its own ClusterIP Service, `<release>-metrics`, so a
  LoadBalancer or NodePort console never exposes it. The pods get
  `prometheus.io/*` annotations unless a ServiceMonitor is enabled. `token`
  serves it on the console's port to a metrics-role token. With
  `metrics.serviceMonitor.enabled`, the chart adds a Prometheus Operator
  ServiceMonitor. In token mode it reads the token from
  `metrics.serviceMonitor.tokenSecret`. Every replica reports the same fleet
  metrics, so deduplicate on the `instance` label or aggregate with `max`.
- **Probes.** Liveness is `/livez` and readiness is `/readyz`. A startup
  probe on `/livez` gives the pod `startupFailureThreshold` × 5 seconds
  (5 minutes by default) to start. A console that can't reach its database
  doesn't start serving, so this keeps an unreachable database from being
  read as a dead pod and restarted over and over.
- **Extras.** `extraEnv`, `extraVolumes` and `extraVolumeMounts` reach every
  console container, the migration Job included, for example `PGSSLMODE`
  and a CA bundle.
- **Hardening.** Pods run as uid 10001 with a read-only root filesystem, no
  capabilities and the runtime's default seccomp profile, and without a
  Kubernetes API token. `/tmp` is an emptyDir limited to `tmpSizeLimit`.

The chart refuses, at install time, settings the console would refuse:

- no database Secret
- `auth.mode: none` without `auth.allowNone: true`
- OIDC without an issuer, client id or public URL
- a ServiceMonitor with metrics off, or in token mode without a token Secret
- events without stores
- a file set both inline and by ConfigMap
- an ingress with no hosts

After installing, create the first admin from a pod, as the install notes
show:

    kubectl exec -it deploy/console-tfworker-console -- \
      tfworker-console users create admin --role admin --break-glass

The chart's tests render it with `helm template` and check the manifests. Run
them from `console/` with helm on `PATH`:

    uv run pytest chart/tests -p no:cacheprovider --no-cov

## Stores and the projection

The console reads the run records, status snapshots, plan manifests and
state locks the worker writes beside each deployment's state. List the
backend stores in a YAML file and point `TFWORKER_CONSOLE_STORES_FILE` at it:

    stores:
      - name: prod
        region: us-east-1
        bucket: prod-terraform-state
        prefix: terraform/state/{deployment}
        credentials:
          role_arn: arn:aws:iam::123456789012:role/tfworker-console-read
      - name: dev
        region: us-west-2
        bucket: dev-terraform-state
        # prefix left out: the worker's default, terraform/state/{deployment}
        credentials:
          profile: dev          # or leave credentials out for the ambient ones

`prefix` is the worker's `--backend-prefix` with `{deployment}` where the
deployment's name sits. Left out, it is the worker's own default,
`terraform/state/{deployment}`, so a store for workers run without
`--backend-prefix` needs none. Left-out credentials use boto3's usual chain,
so `AWS_PROFILE` and the standard environment variables work.

What the console knows lives in Postgres (`TFWORKER_CONSOLE_DATABASE_URL`,
for example `postgresql+psycopg://console@db/console`). It is a projection:
every row can be rebuilt from the stores.

    tfworker-console db upgrade              # create or migrate the schema
    tfworker-console reconcile               # every store; forgets removed stores
    tfworker-console reconcile --store prod  # one store
    tfworker-console reconcile --rebuild     # empty the projection, then reconcile

Migrations fill new columns from the rows already projected. When a schema
was migrated with offline SQL, or console pods of an older version kept
writing during a rolling upgrade, run `reconcile --rebuild` afterwards so
every row is projected by the new version.

While serving, the console reconciles every `TFWORKER_CONSOLE_RECONCILE_INTERVAL`
seconds (300 by default, 0 turns it off). Deployments are found by listing the
segment where `{deployment}` sits, and that segment is the deployment's
identity; the name its newest run record gives is shown beside it. Objects
whose ETag has not changed are skipped. A deployment whose prefix is gone or
holds nothing the worker wrote, a state that was deleted, and a store removed
from the stores file all leave the projection on the next reconcile.

Each store reconciles in one transaction that holds its row locked, so the
schedule, the CLI and other replicas take turns. An object or deployment that
cannot be read or stored is reported in the store's `last_error` and the rest
still land.

The reconciler never reads state files. It needs `s3:ListBucket` on the
prefix, and `s3:GetObject` on `<prefix>/_tfworker/*`, `*.tflock` and
`*.tfworker-lease.*`.

### Events

Reconciling on a schedule leaves the screens up to five minutes behind a run.
To follow runs as they happen, have the worker's `sqs` handler send its
CloudEvents (`format: cloudevents`, see
[Streaming events](../docs/reporting.md#streaming-events)) to a queue, and
point `TFWORKER_CONSOLE_EVENTS_QUEUE_URL` at it:

| Setting | Default | Meaning |
| --- | --- | --- |
| `TFWORKER_CONSOLE_EVENTS_QUEUE_URL` | | The SQS queue to read. Unset, the console only reconciles. |
| `TFWORKER_CONSOLE_EVENTS_ROLE_ARN` | | A role to assume to read the queue; the ambient credentials otherwise. |
| `TFWORKER_CONSOLE_EVENTS_REGION` | from the URL | The queue's region, when its URL does not name one. |

Each replica long-polls the queue and applies every run record, status
snapshot, plan manifest and lock wait as it arrives. The queue can be fed by
the handler directly or by an EventBridge rule; the console reads either
message shape.

The reconciler stays the source of truth, and events only ever get ahead of
it:

- An event is placed in a store by its state's bucket and key, or, for an
  event without them, by the deployment's name when exactly one projected
  deployment has it. An event no configured store holds is dropped.
- Applying an event is idempotent. A duplicate changes nothing, and so does an
  event older than what is projected: a status snapshot older than the
  current one, a plan manifest with no more history than the current one, or
  a wait on a lock already shown. Run records never change once written.
- An event written before the store's last reconcile began is skipped, since
  that reconcile already read the object, or found it gone. A late or
  redelivered event never brings back a released lock or a deleted plan.
- Every object an event writes is marked unread, so the next reconcile reads
  it from the bucket, and removes the row if the object is gone. A lock from a
  lock wait leaves on the next reconcile if it is no longer held, and the
  reconcile reads its holder's lease. Plans kept only on a worker's disk
  (`--plan-file-path`) are ignored, since the console cannot read them.
- The comparisons use the worker's clocks for what it wrote and the console's
  for when a reconcile began, so keep both on NTP. Skew only delays a change
  until the next reconcile.

An event waits while its store reconciles, so the two never write the store
at once: the message is put back and tried again 10 seconds later. A message
is deleted once it is applied, or when it can never be (it is not a
CloudEvent, its data is unreadable, or it does not fit the database). Any
other failure, such as the database being down, leaves it on the queue to
come back after the visibility timeout. Give the queue a redrive policy whose
`maxReceiveCount` allows for a few long reconciles (10 or more), and a
dead-letter queue, so a message that keeps failing stops coming back. Every
replica reads the same queue, and SQS gives each message to one of them.

Anyone who can send to the queue can put rows in the projection until the
next reconcile removes them, so allow `sqs:SendMessage` only to the workers.
Reading needs `sqs:ReceiveMessage`, `sqs:DeleteMessage` and
`sqs:ChangeMessageVisibility` on the queue (and `kms:Decrypt` on its key when
it is encrypted). With `TFWORKER_CONSOLE_EVENTS_ROLE_ARN`, the role is assumed
again every 15 minutes and after a failed receive or delete, so its sessions never expire
under the consumer. [AWS setup for the event stream](../docs/aws-events.md)
walks through the queue, dead-letter queue, EventBridge rule, encryption and
policies for both sides, with a Terraform example.

## Logging

Every `tfworker-console` command, and the server, logs to stderr, one JSON
record per line. Records use the worker's JSON field names, so the two read
the same in a log collector:

```json
{"error_type": "OperationalError", "level": "ERROR", "logger": "tfworker_console.errors", "message": "database error on GET /: connection failed: ... password authentication failed for user \"console\"", "method": "GET", "path": "/", "timestamp": "2026-11-28T23:31:40.776306+00:00"}
```

| Field | Holds |
| --- | --- |
| `timestamp` | when, in UTC (ISO 8601) |
| `level` | `TRACE`, `DEBUG`, `INFO`, `WARN` or `ERROR` |
| `message` | what happened, with the reason |
| `logger` | the module that logged it; `uvicorn.error` and `uvicorn.access` are the server's |
| `error_type` | the error's class, on a failure |
| `traceback` | only on an error that is the console's own fault, never on a database or AWS failure |
| anything else | the record's context, such as `method`, `path` and `status` on access lines, `store` on a reconcile failure or `checks` on a readiness change |

| Setting | Default | |
| --- | --- | --- |
| `TFWORKER_CONSOLE_LOG_FORMAT` | `json` | `text` writes `<time> <level> <logger>: <message>` lines instead |
| `TFWORKER_CONSOLE_LOG_LEVEL` | `INFO` | `TRACE`, `DEBUG`, `INFO`, `WARN` or `ERROR`. Libraries (boto, httpx) log at `WARN` and up unless the level is lower. |

No error reaches the output as a bare traceback:

- A database that can't be reached (a wrong password, a host it refuses, a
  timeout) answers a request with `503` and logs one record with the driver's
  message. A missing table says to run `tfworker-console db upgrade`. Any
  other error a request raises answers `500` and is logged once, with its
  traceback in `traceback`. The API answers JSON (`{"detail": ...}`), the
  screens plain text.
- A background worker that can't start (for example the metrics listener on
  a port already in use) is logged and the server exits non-zero.
- `/readyz` logs when the console turns unready or ready again, with the
  reason its answer leaves out (the answer only names the error type).
- Scheduled reconciles, event ingest and admin actions log a failure and
  carry on.
- A command's configuration or database error is one `ERROR` record and exit
  status 1.
- Python warnings, an error that escapes a thread, and the worker library's
  own log lines (from reading plans and events) go through the same log, in
  the same format and at the same level.

## Metrics

`GET /metrics` serves fleet and console metrics in the Prometheus text format,
for Prometheus, the Datadog agent's `openmetrics` check or the OpenTelemetry
collector. It is off by default:

| Setting | Default | Meaning |
| --- | --- | --- |
| `TFWORKER_CONSOLE_METRICS` | `off` | `token`: served on the console's port to a bearer token with the `metrics` role. `port`: served without auth on a separate listener, and not on the console's port. |
| `TFWORKER_CONSOLE_METRICS_HOST` | `0.0.0.0` | Where the `port` listener binds. |
| `TFWORKER_CONSOLE_METRICS_PORT` | `9090` | The `port` listener's port. Keep it inside the cluster. |
| `TFWORKER_CONSOLE_METRICS_DEFINITION_LABEL` | `true` | `false` drops the `definition` label for very large fleets. |
| `TFWORKER_CONSOLE_METRICS_CACHE_SECONDS` | `30` | How long a computed set of fleet metrics is served before the projection is read again. |

Fleet metrics come from the projection when scraped, so every replica reports
the same values: scrape one replica, or deduplicate. They are cached (30
seconds by default), and the endpoint never reconciles or reads the stores.
Every deployment reports every health, both lock states and a pending plan
count, so a recovery reads as 0 rather than as a series that went away. Labels are
`store`, `deployment`, `group` and `definition` only, so cardinality is bounded
by the fleet; run ids, plan ids, users and resource addresses never become
labels.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `tfworker_console_definitions` | store, deployment, group, health | Definitions by health: `failing`, `drifted`, `pending`, `locked`, `unreported` or `ok`, as on the screens. |
| `tfworker_console_pending_plans` | store, deployment, group | Saved plans waiting to be applied (not previews or expired ones). |
| `tfworker_console_oldest_pending_plan_age_seconds` | store, deployment, group | Age of the oldest of them. |
| `tfworker_console_locks` | store, deployment, group, state | Held state locks, `live` or `stale`. |
| `tfworker_console_last_apply_age_seconds` | store, deployment, group, definition | Seconds since the last successful apply. When the last apply failed, the run records the console still holds say when one last succeeded; with none, there is no sample. Without the definition label, the oldest in the deployment. |
| `tfworker_console_applies` | store | Definition applies in the last 7 days; 0 for a store with none. |
| `tfworker_console_local_module_applies` | store | Of those, applies that used a module from a local path: a trend to watch, not an alert. |
| `tfworker_console_store_last_reconcile_timestamp_seconds` | store | When the store last finished reconciling, on any replica. |
| `tfworker_console_store_reconcile_ok` | store | 1 when that reconcile had no errors. |
| `tfworker_console_projection_up` | | 1 when the projection could be read; the fleet metrics are left out otherwise. |

Console metrics are each replica's own:

| Metric | Labels | Meaning |
| --- | --- | --- |
| `tfworker_console_http_requests_total` | route, method, status | Requests answered, by route template such as `/definitions/{name:path}` (`unmatched` for no route). Methods other than the standard ones are counted as `other`. Probes and scrapes are counted too. |
| `tfworker_console_http_request_duration_seconds` | route, method | Latency histogram, measured to the start of the response (a streamed body isn't included). |
| `tfworker_console_reconcile_last_duration_seconds` | store | How long this replica's last reconcile of the store took, not counting time waiting for another reconcile of it. |
| `tfworker_console_reconcile_objects_read_total` | store | Objects read while reconciling. |
| `tfworker_console_reconcile_errors_total` | store | Objects, deployments or whole reconciles that failed, including a reconcile that stopped with an error. |
| `tfworker_console_events_total` | type, outcome | [Events](#events) taken from the queue: `applied`, `unchanged`, `ignored`, `dropped`, `busy` or `failed`. |

In `token` mode a scrape answers 503 when the database can't be reached to
check the token. With `port`, a port that is already in use stops the console
from starting rather than leaving it without metrics.

A Datadog agent check, with the token in a secret:

    instances:
      - openmetrics_endpoint: https://console.example.com/metrics
        namespace: tfworker
        metrics: ["tfworker_console_.*"]
        headers:
          Authorization: "Bearer ENC[console_metrics_token]"

A Prometheus scrape of the separate listener:

    scrape_configs:
      - job_name: tfworker-console
        static_configs:
          - targets: ["tfworker-console.tools.svc:9090"]

## Screens and the read API

The console serves a screen for each view, and the same data as JSON under
`/api/v1` (OpenAPI at `/docs`). Every view takes `store` and `deployment`
query parameters, repeatable, to narrow it; the picker at the top of each
screen sets them, and htmx swaps the content in place.

| Screen | API | Shows |
|---|---|---|
| `/` | `GET /api/v1/fleet` | health counts, then every definition that is failing, drifted, pending or locked; unreported ones are counted, and listed too with `?unreported=true` |
| `/deployments` | `GET /api/v1/deployments` | each deployment, its record name and its health counts |
| `/definitions/{name}` | `GET /api/v1/definitions/{name}` and `.../timeline` | one definition across deployments: health, every pending plan with the newest one's riskiest changes, previews, lock, recent runs, module versions and skew, and a timeline of phases and plan changes |
| `/plans` | `GET /api/v1/plans` | plan manifests grouped by deployment, pending ones by default, 50 to a page; filtered by `status`, `definition`, `q` (a definition name, or part of a resource address a pending plan changes), `siblings`, `deletes`, `over_ttl` and `local_modules` |
| `/plans/{store}/{plan_id}` | `GET /api/v1/plans/{store}/{plan_id}` | one plan: the resources it changes grouped by action (replace, delete, update, create, import), its base serial and last re-check, how its apply ended, provenance, history, and its sibling plans |
| `/locks` | `GET /api/v1/locks` | held locks; `live` when the holder's lease is fresh, `stale` when it stopped or, without a lease, after `TFWORKER_CONSOLE_LOCK_STALE_AFTER` seconds (7200) |
| `/runs` | `GET /api/v1/runs`, `GET /api/v1/runs/{store}/{record_id}` | run records, and the full record |
| `/tracking/local-modules` | `GET /api/v1/tracking/local-modules` | the weekly share of applies that used a module from a local path |

Several runs can each leave a pending plan for the same definition against
the same state. These are siblings: any one of them can be applied, and
applying it makes the worker mark the rest stale. The screens badge each
plan with its sibling count, and list a definition's pending plans together.
Plans show resource addresses and actions only; the worker records no
attribute values.

Health is worst first. A definition is *failing* when its newest failure is
newer than its newest successful plan or apply, *drifted* while a drift check
found changes, *pending* while a saved plan is pending and unexpired, and
*unreported* when it has a state file but no status snapshot from the worker
(run reporting is off for it, or no configuration runs it any more). Lock
state is judged as of the reconcile that saw it, and each lock shows how long
ago that was. Times are stored and returned in UTC on every database.

`POST /api/v1/reconcile[?store=NAME]` reconciles now instead of waiting for
the schedule and returns each store's summary. It needs the admin role on
every group.

## Deployment groups

Groups such as Production, Non-prod and Sandbox are defined in a YAML file
named by `TFWORKER_CONSOLE_GROUPS_FILE`. It lives beside the stores file
rather than in the database, so a rebuild of the projection keeps it.

```yaml
groups:                 # listed in fleet sort order
  - name: Production
    plan_ttl: 1d        # pending saved plans older than this are flagged
    force_unlock: admins
  - name: Sandbox
    force_unlock: operators
rules:                  # first match wins
  - match: "prod-*"     # a case-sensitive glob: *, ? and [...]
    group: Production
  - store: dev          # optionally only in one store
    match: "*"
    group: Sandbox
deployments:            # by hand; wins over every rule
  prod/legacy-app: Production
```

Group names are compared without regard to case. Each deployment belongs to exactly one group, and its group is stored
with it at startup and on every reconcile, so scoping by group filters in the
database. A deployment that no
assignment or rule names goes into **Unassigned**, which sorts last and gets
the default policy: no plan TTL, and only admins may force-unlock.

Groups affect the console in these ways:
- Every view can be scoped with `group`, and the screens have a group picker.
- Within each health level, the fleet sorts by group order.
- `GET /api/v1/groups` and `/groups` list each group's policy, members and
  health counts.
- A group's plan TTL flags older pending saved plans as `over_ttl`, with their
  `ttl_expires_at`, for cleanup. The worker still applies them, so they still
  count as pending. A plan's own `expires_at` and `expired` are the
  manifest's. Previews have no TTL.
- Each lock shows who may force-unlock it, and roles can be granted on
  only some groups (see below).


## Sign-in and roles

There are three roles. Viewers read everything they can see, operators also
act on plans, and admins also manage locks, the projection, accounts and
tokens. A role is granted on every group or only on named groups, so a person
can be an operator in Sandbox and a viewer everywhere else; they see only the
groups some grant names. `GET /api/v1/me` shows the caller and their grants.

`TFWORKER_CONSOLE_AUTH` picks how people sign in:

| Mode | Who signs in |
|---|---|
| `local` (default) | accounts in the console's database, with a password and an optional one-time code |
| `oidc` | single sign-on through an OpenID Connect provider such as Okta, Entra ID, Keycloak or Dex; local accounts still work unless SSO is enforced |
| `none` | nobody: everyone is an admin. For development only |

Every mode but `none` needs `TFWORKER_CONSOLE_SECRET_KEY`, a long random
string that signs the session cookie, and a database for the accounts. Sessions last
`TFWORKER_CONSOLE_SESSION_MAX_AGE` seconds (8 hours). The cookie is sent only
over HTTPS unless `TFWORKER_CONSOLE_SECURE_COOKIES=false`, which plain-HTTP
testing needs.

Every request checks the account behind its session, so disabling an account
ends its sessions at once. Signing out, `users set-password` and
`users sign-out` end every session of that account, on every browser. Forms
and API calls that change something are refused when a browser sends them
from another site; requests with a bearer token are not affected.

### Development mode

With `TFWORKER_CONSOLE_AUTH=none` the console refuses to start unless it
listens on loopback (`127.0.0.1`, `::1` or `localhost`). In a container that
must listen on `0.0.0.0`, set `TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true`
and publish the port on loopback only, such as `-p 127.0.0.1:8000:8000`.

### Local accounts

Create the first admin from the command line, then sign in at `/login`:

    tfworker-console users create alice --role admin           # prompts for a password
    tfworker-console users create bob --role operator --group Sandbox --totp
    tfworker-console users grant bob --role viewer             # add a grant
    tfworker-console users grant bob --role admin --replace    # replace every grant
    tfworker-console users set-password bob     # also lifts a lockout
    tfworker-console users sign-out bob         # end bob's open sessions
    tfworker-console users disable bob
    tfworker-console users list

Passwords are hashed with argon2id. `--totp` prints a secret and an
`otpauth://` URI for an authenticator app, and sign-in then needs the code;
each code is accepted once. A wrong password and a wrong code give the same
message, and five failures in a row lock the account for 15 minutes.
`--group` takes the names in the groups file, in any case. Role changes take
effect on the account's next request.

### Single sign-on

Register the console with the provider as a web application using the
authorization code flow, with the redirect URI `<public URL>/auth/callback`
(`TFWORKER_CONSOLE_PUBLIC_URL` is required),
and have it put the user's groups in the ID token. Then:

    TFWORKER_CONSOLE_AUTH=oidc
    TFWORKER_CONSOLE_PUBLIC_URL=https://console.example.com
    TFWORKER_CONSOLE_OIDC_ISSUER=https://example.okta.com/oauth2/default
    TFWORKER_CONSOLE_OIDC_CLIENT_ID=...
    TFWORKER_CONSOLE_OIDC_CLIENT_SECRET=...     # leave out for a public client
    TFWORKER_CONSOLE_ROLES_FILE=/etc/tfworker-console/roles.yaml

The console uses PKCE, and checks the ID token's signature against the
provider's published keys, its issuer, audience, expiry and nonce. The name
comes from `TFWORKER_CONSOLE_OIDC_USERNAME_CLAIM` (`preferred_username`,
falling back to `sub`) and the groups from `TFWORKER_CONSOLE_OIDC_GROUPS_CLAIM`
(`groups`). The scopes requested are `TFWORKER_CONSOLE_OIDC_SCOPES`
(`openid profile email groups`).

The roles file maps values of the groups claim to roles:

```yaml
role_mappings:
  - claim: tf-admins
    role: admin
  - claim: tf-sandbox
    role: operator
    groups: [Sandbox]   # only these deployment groups; leave out for every group
  - claim: engineering
    role: viewer
```

Someone whose groups map to no role cannot sign in. Roles are read from the
groups claim at each sign-in, so after changing someone's groups at the
provider, run `users sign-out` to apply it now. A person's account belongs to
the provider's subject (`iss` and `sub`) and keeps the name it was first
recorded under, even if the username claim changes later. An SSO sign-in
cannot take a name another account already has. Group names in the roles
file must be groups from the groups file.

With `TFWORKER_CONSOLE_SSO_ENFORCED=true`, local passwords work only for
accounts created with `--break-glass`, for when the provider is down. Give
those accounts a one-time code too.

### API tokens

Integrations send `Authorization: Bearer <token>` to `/api/v1`:

    tfworker-console tokens create backstage --role viewer --expires-in 90d
    tfworker-console tokens create ci --role operator --group Sandbox
    tfworker-console tokens list
    tfworker-console tokens revoke backstage
    tfworker-console tokens create datadog --role metrics

A `metrics` token can only scrape `/metrics` (see [Metrics](#metrics)); it
signs in to nothing else. The token is printed once; the console keeps only its SHA-256 hash.
Rebuilding the projection keeps accounts and tokens.

## Plan and lock actions

Operators curate saved plans from `/plans` and each plan's page, or with the API. Each action
reads the plan's manifest again from the store and moves it with the same
conditional write the worker uses, so a run taking the plan at the same
moment either wins or makes the action fail cleanly. The move is recorded in
the manifest's history with who made it and why.

| Action | API | What it does |
|---|---|---|
| Re-check | `POST /api/v1/plans/{store}/{plan_id}/recheck` | compares the plan with its state now; marks it `stale` when the state moved on or is gone, `expired` past its expiry, and leaves it pending otherwise |
| Expire | `POST /api/v1/plans/{store}/{plan_id}/expire` | marks a plan `expired` once it is past its own expiry or its group's plan TTL |
| Discard | `POST /api/v1/plans/{store}/{plan_id}/discard` with `{"reason": "..."}` | marks a pending plan `discarded`; the reason is required |

Each action needs the operator role on the plan's group, and works only on
a pending plan. A plan that leaves pending also loses its plan file and log,
as when the worker retires one; its manifest stays as the record. The console
only deletes a plan file that sits under the plan's own definition in its
deployment, and a re-check only reads that definition's own state, whatever
the manifest names, so a forged manifest can't reach another deployment.

A state lock can be force-unlocked from `/locks`, or with
`POST /api/v1/locks/{store}/{deployment}/{definition}/force-unlock` and
`{"lock_id": "...", "confirm": "<definition>"}`, only when it is provably
dead:
- its holder's worker lease stopped beating, or
- it has no lease and is older than `TFWORKER_CONSOLE_LOCK_STALE_AFTER`.

The console reads the lock and lease from the store again rather than
trusting the last reconcile, and removes the lock only if it is still the
same object, so a lock taken in the meantime is left alone. The dead
holder's lease is removed with it if it is unchanged; if that fails, the
unlock still counts as done and says so. The group's `force_unlock` policy says
whether operators or only admins may do it, and the person must type the
definition's name to confirm.

Every attempt is written to the audit log, including those refused for a
role, a live lock or a plan that is no longer pending. The entry is written
as `started` before the store is touched and then given its outcome, so an
entry left `started` means the console stopped partway through.
`GET /api/v1/audit` and `/audit` show it, newest first, to whoever may see
the deployment's group. The audit log is kept when the projection is rebuilt.

The console writes only plan manifests and their index entries under
`<prefix>/_tfworker/`, retired plan files and logs, `*.tflock` objects and
`*.tfworker-lease.*` objects. Re-checking a plan reads its state file. The
console's role needs `s3:GetObject` on the state files for re-checks, and
`s3:PutObject` and `s3:DeleteObject` on those keys. The read-only reconciler
needs none of these. Actions are refused while the console shows the demo. On the screens, each
action sends the browser back to the screen it came from with the outcome, so
reloading doesn't repeat it.

## Releasing

The console is released from its own tags, `console-v<semver>`, separate
from the worker's `v*` tags. Pushing one runs `.github/workflows/console-release.yml`,
which:

1. Checks the tag is `console-v<major>.<minor>.<patch>`, optionally with
   `-alpha.N`, `-beta.N` or `-rc.N` (`console-v0.3.0`, `console-v0.3.0-rc.1`),
   and that the tagged commit is on `master`. The image and chart use that
   version; the Python packages use its PEP 440 form (`0.3.0rc1`).
2. Runs the console's CI: lint, tests on SQLite and Postgres, the chart
   tests and the image smoke test.
3. Pushes the image, for amd64 and arm64, to
   `ghcr.io/<owner>/tfworker-console:<version>`. `:latest` moves only for the
   highest final release, so neither a pre-release nor a fix tagged for an
   older line moves it.
4. After the image is pushed, packages the chart with `version` and `appVersion` set to the tag's version
   and `image.repository` set to that image, and pushes it to
   `oci://ghcr.io/<owner>/charts/tfworker-console`.
5. Creates a GitHub release named "Console <version>" that holds the chart,
   the wheel and the sdist. Its notes give the image and install command,
   followed by GitHub's generated list of every pull request merged since the
   previous console release, worker ones included (a final release counts from
   the previous final release; the first console release has no list). A
   pre-release tag makes a pre-release, and a console release is never marked
   as the repository's latest release, which stays the worker's. Re-running a
   failed release job uploads what is missing to the existing release.

To cut a release, update the CHANGELOG, then tag a commit on `master`:

    git tag console-v0.3.0 origin/master
    git push origin console-v0.3.0

Then install it with:

    helm install console oci://ghcr.io/<owner>/charts/tfworker-console \
      --version 0.3.0 -f values.yaml

A pull request that changes the release workflow, and a manual run from the
Actions tab (even one started from a tag), do a dry run: everything except
logging in, pushing and releasing, with the version `0.0.0-alpha.<run number>`.
The release job prints the release it would create.

GHCR makes a new package private. After the first release, make the
`tfworker-console` image and `charts/tfworker-console` chart packages public
(or grant access) in the owner's package settings. A fork releases to its own
owner's GHCR namespace. A package of the same name that already exists under
the owner must be linked to this repository (its "Manage Actions access"
settings), or the push is refused.
