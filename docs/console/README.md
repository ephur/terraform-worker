# Console

The console is a web UI and JSON API for the runs, saved plans and state locks the worker records beside each deployment's state. It reads that data and curates it (discarding plans, force-unlocking dead locks); it never runs terraform. It is the `tfworker-console` package in `console/`, released on its own `console-v*` tags, and it depends on the worker from the same commit.

## How it works

The worker's [run reporting](../reporting.md) writes run records, status snapshots and plan manifests under each deployment's backend prefix, and [locking](../locking.md) writes leases beside the state locks. The console is pointed at those backend buckets ("stores") and reconciles them into a database on a schedule. That database is a projection: every row can be rebuilt from the stores, except accounts, tokens and the audit log, which are the console's own. To follow runs as they happen instead of every few minutes, the worker can also stream events to a queue the console reads.

## Pages

- [Installing](install.md): Docker, the Helm chart, the database and health probes.
- [Stores and the projection](stores.md): pointing the console at state buckets, and how reconciling works.
- [Events](events.md): following runs as they happen from an SQS queue.
- [Deployment groups](groups.md): Production, Sandbox and so on, with per-group plan TTLs and unlock policy.
- [Sign-in and roles](access.md): local accounts, single sign-on, roles per group and API tokens.
- [Screens and API](screens.md): what each screen shows, health, and the read API.
- [Plan and lock actions](actions.md): re-checking and discarding saved plans, force-unlocking dead locks, and the audit log.
- [Metrics](metrics.md): fleet and console metrics for Prometheus or Datadog.
- [Logging](logging.md): JSON logs and how errors are reported.
- [Releasing](releasing.md): cutting a console release.

Every setting, command and configuration file is listed in the [console reference](../reference/console.md).
