# Installing the console

In production the console needs a database (MySQL or Postgres for anything shared), a [stores file](stores.md) naming the state buckets to read, and read access to those buckets. The demo below needs none of them. Settings come from `TFWORKER_CONSOLE_*` environment variables; see the [reference](../reference/console.md#settings).

## Local development

From the repository root, without an identity provider:

    uv sync --all-packages
    TFWORKER_CONSOLE_AUTH=none uv run --package tfworker-console tfworker-console serve --reload

`TFWORKER_CONSOLE_AUTH=none` is development mode: everyone is an admin, every screen shows a banner saying so, and the console only listens on loopback. See [Sign-in and roles](access.md#development-mode).

## Docker

The image keeps its database in SQLite on the `/data` volume and applies migrations at startup. Build it from the repository root:

    docker build -f console/Dockerfile -t tfworker-console .

With sample data, no AWS needed. The demo seeds two stores, a week of runs, saved plans and locks:

    docker run --rm -p 127.0.0.1:8000:8000 \
      -e TFWORKER_CONSOLE_AUTH=none \
      -e TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true \
      -e TFWORKER_CONSOLE_DEMO=true \
      tfworker-console

Then open http://127.0.0.1:8000. Inside a container the console listens on `0.0.0.0`, which development mode refuses unless `TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true`; publishing the port on `127.0.0.1` keeps it to your machine. The demo refuses a database that already holds other data. It has no stores to reconcile and can't be combined with a stores file. Starting without the demo flag removes a demo left in the database, so sample data never passes for real data. Outside Docker, `tfworker-console serve --demo` does the same with any database URL; the demo creates the schema itself.

With your own stores, mount a stores file (and optionally a groups file) and pass AWS credentials through the environment. The console runs as its own user, which can't read a mounted `~/.aws` on Linux:

    eval "$(aws configure export-credentials --profile readonly --format env)"
    docker run --rm -p 127.0.0.1:8000:8000 \
      -e TFWORKER_CONSOLE_AUTH=none \
      -e TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true \
      -e TFWORKER_CONSOLE_STORES_FILE=/config/stores.yaml \
      -v "$PWD/stores.yaml:/config/stores.yaml:ro" \
      -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN \
      -v tfworker-console:/data \
      tfworker-console

Stores with a `role_arn` assume it from those credentials. Temporary credentials expire, so restart the container to refresh them.

## The database

For anything shared, turn sign-in on and point `TFWORKER_CONSOLE_DATABASE_URL` at MySQL 8 (Aurora MySQL included), for example `mysql+pymysql://console@db/console`. Postgres works too, with `postgresql+psycopg://console@db/console`. The image ships both drivers. With `TFWORKER_CONSOLE_AUTO_MIGRATE=true` (the image's default) each replica migrates at startup, taking turns on a database lock (`GET_LOCK` on MySQL, an advisory lock on Postgres). To migrate as a separate rollout step, set it to `false` and run `tfworker-console db upgrade` first.

### Secrets from AWS Secrets Manager

The console can read its secrets from AWS Secrets Manager itself, with the same AWS credentials as its stores, including a [base role](stores.md#a-base-role):

| Setting | Read |
| --- | --- |
| `TFWORKER_CONSOLE_DATABASE_PASSWORD_SECRET` | The database password, used with a `TFWORKER_CONSOLE_DATABASE_URL` that leaves it out. |
| `TFWORKER_CONSOLE_SECRET_KEY_SECRET` | The session key, in place of `TFWORKER_CONSOLE_SECRET_KEY`. |
| `TFWORKER_CONSOLE_OIDC_CLIENT_SECRET_SECRET` | The OIDC client secret, in place of `TFWORKER_CONSOLE_OIDC_CLIENT_SECRET`. |

Each names a secret by name or ARN. For a JSON secret, the matching `_FIELD` setting (`TFWORKER_CONSOLE_DATABASE_PASSWORD_FIELD`, `TFWORKER_CONSOLE_SECRET_KEY_FIELD`, `TFWORKER_CONSOLE_OIDC_CLIENT_SECRET_FIELD`) names the field to read, such as `password` for an RDS-managed secret; unset, the whole secret is the value. A secret named by ARN is read in the ARN's region; one named by name, in `TFWORKER_CONSOLE_SECRETS_REGION` or the usual AWS settings. The session key and client secret are read at startup. The database password is read when a connection opens and again, at most once a minute, after a connection fails, so a rotated password is picked up without a restart. Reading needs `secretsmanager:GetSecretValue` on each secret, and `kms:Decrypt` on its key when it uses a customer managed key.

On MySQL, the console creates its tables with `utf8mb4` and the `utf8mb4_bin` collation, whatever the database's default is, so names that differ only in case stay distinct.

There are no down-migrations. Once an upgrade has migrated, the previous release's pods can't turn ready again (see [Probes](#probes)), so `helm rollback`, or a failed `helm upgrade --atomic` rolling itself back, leaves the console unready across a migration. Back up the database before an upgrade that migrates, and recover by rolling forward or restoring the backup. On MySQL this matters more: its schema changes commit as they run, so a migration that fails partway leaves the changes it made, and the next start fails until the backup is restored. On Postgres a failed upgrade rolls back whole.

## Helm chart

`console/chart` deploys the console to Kubernetes. Released charts are published with their image (see [Releasing](releasing.md)):

    helm install console oci://ghcr.io/<owner>/charts/tfworker-console \
      --version 1.1.0 -f values.yaml

A chart's version is its console's version, and its default image tag is that version, which follows the newest rebuild of the release. With the chart's default `image.pullPolicy: IfNotPresent`, a node keeps the build it already pulled, so pods can run different builds of the same version. To pin one build, set `image.tag` to a revision such as `1.1.0-r2`; see [Image tags](../releasing.md#image-tags).

To run your own build, install the chart from the repository instead: build and push `console/Dockerfile` to your registry and set `image.repository` and `image.tag` (an unreleased chart's version, and its default image tag, is `0.0.0-dev`).

The chart bundles no database. Give it MySQL (or Postgres) through a Secret holding the SQLAlchemy URL, and a Secret for the session key:

    kubectl create secret generic console-db \
      --from-literal=database-url='mysql+pymysql://console:password@db:3306/console'
    kubectl create secret generic console-session \
      --from-literal=secret-key="$(openssl rand -base64 48)"
    helm install console console/chart -f values.yaml

A values file for SSO, with stores read through IRSA:

``` yaml
image:
  repository: registry.example.com/tfworker-console
  tag: 1.1.0
secrets:
  database:
    existingSecret: console-db
  sessionKey:
    existingSecret: console-session
  oidcClientSecret:
    existingSecret: console-oidc
auth:
  mode: oidc
  publicUrl: https://console.example.com
  oidc:
    issuer: https://sso.example.com
    clientId: console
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
```

Then create the first admin from a pod, as the install notes show:

    kubectl exec -it deploy/console-tfworker-console -- \
      tfworker-console users create admin --role admin --break-glass

[`values.yaml`](../../console/chart/values.yaml) documents every value. The ones that need explaining:

- **Config files.** `stores`, `groups` and `auth.roles` take the file's YAML inline, rendered into a ConfigMap; changing one rolls the pods. Or name your own ConfigMap with `storesConfigMap`, `groupsConfigMap` or `auth.rolesConfigMap`, holding `stores.yaml`, `groups.yaml` or `roles.yaml`. The chart can't see changes to your own ConfigMap: the next reconcile CronJob picks them up, but restart the web pods (`kubectl rollout restart`).
- **Secrets.** `secrets.database`, `secrets.sessionKey` and `secrets.oidcClientSecret` each take a Kubernetes Secret (`existingSecret`) or an AWS Secrets Manager secret (`awsSecret`, by name or ARN). `key` is the Secret's key, defaulting to `database-url`, `secret-key` and `client-secret`, or the field of a JSON Secrets Manager secret. The database's Kubernetes Secret holds the whole URL; its Secrets Manager secret holds only the password, for `database.url`. `secrets.awsRegion` sets the region of secrets named without an ARN. See [Secrets from AWS Secrets Manager](#secrets-from-aws-secrets-manager). `secrets.database.awsSecret` goes with `database.url`, the URL without its password.
- **AWS credentials.** Use IRSA (annotate the service account), or put an AWS `config` and `credentials` file in a Secret named by `awsProfiles.existingSecret`, mounted read-only, and name the profile in the stores file. `awsRoleArn` sets a [base role](stores.md#a-base-role) that stores and the event reader assume their roles from.
- **Migrations.** A `migrate` init container on the web pods runs `tfworker-console db upgrade` before the console starts, as the chart's service account, so it reads the database password the way the console does. It checks the schema first and finishes at once when it is current; otherwise replicas starting together take turns on the database lock (see [The database](#the-database)) and the first migrates. The reconcile CronJob never migrates, and skips its run with an error until the schema is at its version's head. Once a new pod migrates, the last release's pods turn unready until they are replaced, while still running in-pod reconcile and event ingest. A failed migration leaves new pods in `Init`, so `helm upgrade` reports it only with `--wait` or `--atomic`. On MySQL, don't scale the console or start another rollout while a pod is migrating: a pod stopped mid-migration can leave a revision half applied. With `migrations.enabled=false`, migrate another way; the pods stay unready until you do. `migrations.resources` sets the init container's resources. See [The database](#the-database) before rolling back across a migration, `--atomic` included.
- **Reconciling.** With `reconcile.mode: cronJob` (the default) the web pods only serve, and a CronJob runs `tfworker-console reconcile` on `reconcile.schedule`, never twice at once. A run is skipped if it can't start within `reconcile.startingDeadlineSeconds` and stopped after `reconcile.activeDeadlineSeconds`. A run where any store had errors fails; with `reconcile.failOnStoreErrors: false` it succeeds, even when every store failed, and each store's errors are logged and recorded on the store, so alert on the `tfworker_console_store_reconcile_ok` metric. Errors of the console's database fail the run either way. With `inPod`, every replica reconciles every `reconcile.interval` seconds, taking turns per store, so S3 cost grows with replicas.
- **Events.** `events.enabled` with `events.queueUrl` (and `roleArn` and `region` when needed) turns on [event ingest](events.md) in the web pods.
- **Metrics.** `metrics.mode: port` serves `/metrics` on port 9090 behind its own ClusterIP Service, `<release>-metrics`, so a LoadBalancer or NodePort console never exposes it; the pods get `prometheus.io/*` annotations unless a ServiceMonitor is enabled. `token` serves it on the console's port to a metrics token. `metrics.serviceMonitor.enabled` adds a Prometheus Operator ServiceMonitor, which in token mode reads the token from `metrics.serviceMonitor.tokenSecret`. The CronJob's own reconcile metrics aren't scraped, but the per-store reconcile metrics come from the projection and report either way. See [Metrics](metrics.md).
- **Datadog.** See [Datadog](#datadog).
- **Probes.** Liveness is `/livez`, readiness `/readyz`, and a startup probe on `/livez` gives the pod `startupFailureThreshold` × 5 seconds (5 minutes by default). A console that can't reach its database doesn't start serving, so this keeps an unreachable database from being read as a dead pod and restarted over and over.
- **Extras.** `extraEnv`, `extraVolumes` and `extraVolumeMounts` reach every console container, the migrate init container included, for example `PGSSLMODE` and a CA bundle.
- **Hardening.** Pods run as uid 10001 with a read-only root filesystem, no capabilities, the runtime's default seccomp profile and no Kubernetes API token. `/tmp` is an emptyDir limited to `tmpSizeLimit`.

The chart refuses at install time what the console would refuse at startup: no database Secret, `auth.mode: none` without `auth.allowNone: true`, OIDC without an issuer, client id or public URL, a ServiceMonitor or Datadog check with metrics off or in token mode without a token Secret, a Datadog check without `datadog.enabled`, a Datadog tag that isn't `key:value`, events without stores, a file set both inline and by ConfigMap, and an ingress with no hosts.

The chart's tests render it with `helm template` and check the manifests. Run them from `console/` with helm on `PATH`:

    uv run pytest chart/tests -p no:cacheprovider --no-cov

### Datadog

`datadog.enabled` tags everything the Datadog Agent collects from the console's pods: the web pods and the reconcile CronJob's. The workloads and pods get the [unified service tagging](https://docs.datadoghq.com/getting_started/tagging/unified_service_tagging/) labels: `tags.datadoghq.com/env` from `datadog.env` (left off when empty), `service` from `datadog.service` (`tfworker-console` by default) and `version` from `datadog.version` (the image tag, or the chart's `appVersion`, by default). `datadog.tags` adds your own `key:value` tags through the pods' `ad.datadoghq.com/tags` annotation; a key given more than once keeps every value. The chart refuses a label value Kubernetes would refuse, such as an image tag with a digest, so set `datadog.version` in that case, quoted. A key you set yourself in `podAnnotations` wins over the chart's.

`datadog.metrics.enabled`, off by default, has the Agent scrape the [metrics](metrics.md) with its `openmetrics` check, through an [Autodiscovery](https://docs.datadoghq.com/containers/kubernetes/integrations/) annotation on the web pods (`ad.datadoghq.com/console.checks`, Agent 7.36 or later). It needs `metrics.mode` `port` or `token`:

- In `port` mode the check reads the separate listener on each pod, with no auth.
- In `token` mode it reads the console's own port with a metrics-role token. Put the whole header value, `Bearer <token>`, in a Secret named by `datadog.metrics.authorizationSecret` (key `authorization` by default): the Agent only resolves a secret when it is a field's entire value. The annotation holds only `ENC[k8s_secret@<release namespace>/<name>/<key>]`, so the Agent needs its secret backend set to `/readsecret_multiple_providers.sh` and RBAC to read that Secret.

``` yaml
metrics:
  mode: port
  # 1500 definitions make a series per definition; drop it unless you need it
  definitionLabel: false
datadog:
  enabled: true
  env: prod
  tags: ["team:platform"]
  metrics:
    enabled: true
    extraConfig:
      min_collection_interval: 60
```

`datadog.metrics.namespace` (`tfworker`) prefixes the metric names in Datadog, `datadog.metrics.metrics` (`["tfworker_console_.*"]`) picks which ones are collected, and `datadog.metrics.extraConfig` is merged into the check's instance for any other [openmetrics option](https://docs.datadoghq.com/integrations/openmetrics/). While the check is on, the pods don't get the `prometheus.io/*` annotations, so an Agent with Prometheus autodiscovery doesn't collect them twice.

Every replica reports the same fleet metrics, so query them with `max` or `avg` by their labels, not `sum`. Each fleet series counts as a Datadog custom metric, and `metrics.definitionLabel: false` keeps the count to the deployments rather than the definitions.

## Probes

Two endpoints answer without a session or token:

| Endpoint | Use | Answers |
| --- | --- | --- |
| `/livez` | liveness | `200` whenever the process is serving. It does no I/O and runs on the event loop, so a slow or hung database never gets a healthy pod restarted. The body carries the console's version and the record schemas it reads. |
| `/readyz` | readiness | `200` when the database answers within 0.8 seconds and its schema is at this console's migration head, `503` otherwise. The body names each check, for example `{"status": "unavailable", "checks": {"database": "ok", "schema": "not migrated"}}`. |

Both fit in the default one-second probe timeout. `/readyz` caches its answer for a second and concurrent probes share one check; a check that hangs (say, on a half-open connection after a failover) is abandoned after 30 seconds, so the console turns ready again once the database is back. It never reads the stores, so a broken store shows on the screens without taking the console out of rotation. A failing check names only the error type, never hostnames. Without a database (development mode only) the database check reads `not configured` and the console is ready.

The schema must match exactly, so a release that adds a migration has a short gap with no ready replicas: once the schema moves ahead, old replicas turn unready within a second, and new ones turn ready as they pass. With migrations run separately, new replicas stay unready until `tfworker-console db upgrade` runs, so run it as the first step of the rollout.
