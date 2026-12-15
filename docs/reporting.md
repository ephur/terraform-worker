# Run reporting

Run reporting leaves a durable record of each run next to the state it touched (by default, each run with `--backend-plans`), so a dashboard, Backstage or a script can answer questions such as when a definition was last applied, how long a plan took, what changes are pending and which runs failed. The worker only writes these records; it does not serve them.

``` yaml
terraform:
  reporting:
    resources: true           # record changed resource addresses and output names in run records
    state_serials: true       # read state lineage and serial around plan and apply
    status_retries: 5
    backend_plans_only: true  # record only runs with --backend-plans
    metadata:                 # recorded verbatim with each run and saved plan
      pipeline: {{ env.CI_PIPELINE_ID | default(none) | tojson }}
```

Reporting is part of the worker, configured by a `reporting` block under `terraform:` (beside `worker_options` and `definitions`, like `locking`), and off when the block is absent. A `reporting` key at the root of the file, outside `terraform:`, belongs to whatever else shares the file and is ignored (see [Configuration](configuration.md)). All fields are optional; `reporting: {}` under `terraform:` turns it on with the defaults. It needs a backend that can store reports (S3); with another backend the worker warns and runs without it. Handlers are not involved, and a failure to record never changes the outcome of a run.

Fleet runs usually keep their plans in the backend (`--backend-plans`), while local runs keep them in a `--plan-file-path` directory or don't save them at all. By default only runs with `--backend-plans` are recorded (`backend_plans_only: true`), so a local run doesn't leave records in the bucket; any other run, including a CI job that plans and applies in one invocation without saving the plan, writes no run record, status update or run and status events, and logs that it is not being recorded. Saved plan manifests and the apply gate work the same either way. Set `backend_plans_only: false` to record every run. Because a run that isn't recorded leaves the status untouched, an apply or destroy made from a local run doesn't clear the definition's `pending_plan` or update its last apply; the status catches up at the next recorded plan, apply or destroy, and `worker plans gc` reports the state as changed outside a recorded run.

To leave out other runs, such as a scheduled check, gate the block in the config template instead of the worker deciding what a run is for:

``` yaml
terraform:
  {% if env.TFWORKER_REPORT is defined %}
  reporting: {}
  {% endif %}
```

## Where records live

Each recorded run writes beside its own state, using its own credentials, under the rendered backend prefix:

``` text
<prefix>/_tfworker/history/YYYY/MM/runs/<record_id>.json                      # one immutable record per invocation
<prefix>/_tfworker/history/YYYY/MM/plans/<definition>/<plan_id>/manifest.json  # each saved plan's record
<prefix>/_tfworker/history/YYYY/MM/plans/<definition>/<plan_id>/plan.log       # terraform's plan output
<prefix>/_tfworker/history/YYYY/MM/plans/<definition>/<plan_id>/plan.json.gz   # its changes as JSON, with plan_json
<prefix>/_tfworker/live/status/<definition>.json                              # latest snapshot per definition
<prefix>/_tfworker/live/pending/<definition>/<plan_id>                        # index of pending backend plans
<prefix>/_tfworker/live/plans/<definition>/<plan_id>.tfplan                   # saved plan files
<prefix>/_tfworker/live/slots/<definition>/default                            # the plan a run without --run-id applies
<prefix>/_tfworker/live/slots/<definition>/run/<run_id>                       # the plan a run with --run-id applies
```

The worker splits what it keeps under `_tfworker/` by how long it lives. `live/` holds small objects that are rewritten or removed, so it grows with the number of definitions and pending plans, not runs. `history/YYYY/MM/` holds what is kept, by the month its id was made (record and plan ids are ULIDs). Nothing under `history/` is moved. Run records are never rewritten; a plan record is rewritten in place each time its plan's status changes. See [Retention](#retention) for how long it is kept.

Nothing assumes a single bucket. Fleets often keep state in many accounts and buckets, so every record names its full location (backend, account id, region, bucket and state key), and that location, not the definition name, identifies a state. Definition names starting with `_` are reserved, and `worker clean` keeps the `_tfworker/` history.

The run record is written at teardown, which runs whether the run succeeded or failed, and is never replaced. Each invocation gets its own `record_id`, so a plan job and its apply job that share one `--run-id` each leave a record. A phase that started but never finished (the run stopped under it) is recorded as failed. A run that stops before any definition starts writes no record.

Each status file is updated with a conditional write; when two runs update the same definition at once, the one that loses re-reads, merges and retries with backoff, so neither update is lost. A status field never moves back to an older event, and a plan made before the last recorded apply never comes back as pending. A status written by a newer schema version is left alone, and fields this worker does not know are kept.

## Retention

The worker never deletes history; a bucket lifecycle rule does. S3 lifecycle prefixes are literal, so a rule on `<prefix>/_tfworker/history/` would be needed for every deployment. Instead the worker tags what it writes under `_tfworker/` with `tfworker-retention`, and one rule per bucket for each tag value covers every deployment in it. The `history` rule also sets how far back the [management console](console/README.md) can show runs and plans, since it reads history from the bucket.

| Objects | Tag | What removes them |
| --- | --- | --- |
| Run records, plan records, plan logs and plan JSON, `_tfworker/history/YYYY/MM/` | `tfworker-retention=history` | A lifecycle rule on the tag |
| Pending plan index entries, saved plan files and slot pointers, `_tfworker/live/pending/`, `plans/` and `slots/` | `tfworker-retention=plan` | The worker or the console when a plan is applied, superseded, marked stale, discarded or retired by [`worker plans gc`](running.md#worker-plans-gc); a lifecycle rule on the tag removes any left behind |
| Status snapshots, `_tfworker/live/status/` | none | Nothing; each is rewritten in place, one per definition |
| State, `.tflock` and `.tfworker-lease.*` objects | none | Never expired; terraform and the worker manage them |

```hcl
resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id

  rule {
    id     = "tfworker-history"
    status = "Enabled"
    filter {
      tag {
        key   = "tfworker-retention"
        value = "history"
      }
    }
    expiration {
      days = 400
    }
    # on a versioned bucket, expiring only adds a delete marker
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }
}
```

Lifecycle age counts from an object's last write, so a plan record is kept for the rule's days after its plan last changed. Set the `history` rule's days well past the longest `--plan-ttl` in use: a rule that expires the record of a plan still pending leaves its plan file and slot pointer behind, and the plan can no longer be applied.

A `plan` rule is a safety net for objects the worker left behind, such as when a run was killed or a delete failed. Set its days well past the longest `--plan-ttl` in use: it would otherwise remove a pending plan's file or slot, and a pending plan whose index entry it removes is no longer found by `worker plans gc` (except with `--all-records`) or marked stale by later applies. Write it like the rule above, with `value = "plan"`.

A bucket holds one lifecycle configuration, so add the rules beside any it already has. Tagging needs `s3:PutObjectTagging`. When a tagged write is refused with `AccessDenied`, the worker logs a warning and writes the object without the tag, so the run goes on but no tag-filtered rule will expire that object; add the permission and tag older objects by hand if needed.

## Moving an existing bucket

Workers write only the layout above, which replaced an older one. For one release they also read pending saved plans that 2.x workers keep writing at the old keys, so the bucket doesn't need every run stopped to switch over:

- An apply uses a plan from the old slot (`[<run_id>/]<definition>/terraform.tfplan.manifest.json`) when it is newer than any plan in the new slot, and supersedes the older one. It goes through the same apply gate.
- A new or forced plan supersedes a pending plan in either layout, and an apply marks pending plans in both layouts stale.
- Retiring an old-layout plan removes its file, `terraform.log`, slot pointer and pending index entry. An old slot naming a finished or missing record is cleared the first time a worker reads it.
- `worker plans list`, `discard` and `gc` include old-layout plans.

Old-layout pending plans are not moved: they are applied, superseded or expire within their TTL. A 2.x worker does not read the new layout, so a plan saved by a new worker is skipped by a 2.x apply job ("no saved plan"). Upgrade apply jobs before plan jobs, or drain queued apply jobs first. Plans saved without a manifest by workers older than 2.0 are never applied.

`migrate_bucket_layout.py`, attached to the GitHub release that changed the layout, moves the rest. It can run while workers run, and again later for what 2.x workers wrote since:

```sh
pip install terraform-worker==<that release>
python migrate_bucket_layout.py --bucket my-state --prefix terraform/state/east --prefix terraform/state/west --dry-run
python migrate_bucket_layout.py --bucket my-state --prefix terraform/state/east --prefix terraform/state/west
```

Each `--prefix` is a deployment's rendered `--backend-prefix`; deployments nested below it are left alone. The script copies run records to `history/YYYY/MM/runs/`, status snapshots merged into `live/status/` event by event (the newer last plan, apply, failure and pending plan of the two), with conditional writes and deletes so a snapshot a worker rewrote meanwhile is left for the next run, and records of finished plans to the history, deleting their old pending index entries. Records of plans still pending or applying are listed and left for the workers. Objects get the tags the worker gives them; when tagging is denied it warns and writes them untagged. A `terraform.tfplan` without a slot pointer, saved by a worker older than 2.0, is listed and kept unless `--delete-orphans` is given, which deletes it and the `terraform.log` beside it, since a 2.x worker would apply it without the apply gate. A `terraform.log` with neither a plan nor a slot pointer beside it, in a folder where workers saved plans (`<definition>/` or `<run_id>/<definition>/` below the prefix), is treated the same way, since a worker or an earlier `--delete-orphans` removed its plan. Each orphan's folder is checked for a slot pointer again just before it is deleted, and left if one appeared. The size of every object the script writes is checked before any old key is deleted, and an object already at its new key is kept. `--keep-old` leaves the old keys in place. The script exits 1 when a copy doesn't check out, an old key can't be deleted, or S3 returns an error. It needs `s3:ListBucket`, `s3:GetObject`, `s3:PutObject`, `s3:PutObjectTagging` and `s3:DeleteObject` on the prefixes.

Then run `tfworker-console reconcile --rebuild` for each console that reads the bucket. The console reads only the new layout, so old-layout pending plans appear there once they are finished and moved.

## What is recorded

Records hold resource addresses, output names, actions, counts and timings. They never hold attribute values or output values from plans or state, sensitive or not.

### `tfworker.run/v1`

The run id (`--run-id`, or a generated ULID), deployment, start and finish, overall status, the requested actions, provenance, and per definition:

- where its state lives
- each phase (init, plan, apply, destroy) with status, start, finish, duration, exit code, time spent waiting for the state lock, and the first error line on failure; phases the worker passed over are recorded as skipped with the reason. The failure reason is only the summary line of terraform's first error; the detail lines, which can carry provider values, are left out
- plan change counts, changed resource addresses (a moved resource also records the address it moved from, in `moved_from`, and a move with no other change is listed with its `no-op` action; moves are counted apart from the others, in `move`, which `resources: false` keeps), and the names of changed outputs with their list of actions (`create`, `update` or `delete`); `resources: false` keeps counts only, including `output_changes`, the number of changed outputs
- the state lineage and serial the plan was based on, and the serial after apply
- the modules terraform installed, with their source kind, ref and commit

### `tfworker.status/v1`

The latest plan, apply or destroy, and failure for a definition, plus:

- `pending_plan`: a successful plan with changes to resources, outputs or resource addresses (moves), stored in the backend (`--backend-plans`). A later successful apply or destroy, or a later plan with no changes, clears it. A plan whose changes could not be read leaves it alone.

## Provenance

The worker can't reliably know why a plan was made: people validate locally with module sources pointing at local paths, and then open pull requests from that same work. Runs therefore record observable facts instead of a purpose:

- labels from `--run-label key=value` (repeatable or comma separated; `WORKER_RUN_LABELS`), such as `origin=ci` or `origin=laptop`
- `metadata` from the `reporting` block (see [Metadata](#metadata))
- where plans are kept: `backend`, a `local` plan file path, or only for the `run`
- the git commit and branch of the checkout holding the config, and whether it has local changes (untracked files included; local git data only, nothing is fetched)
- each module's source: `git` (with the ref asked for and the commit fetched), `registry` (with version), `bundled` (a path inside the definition or inside a fetched module), or `local` (a path outside the definition, such as a mounted module checkout)
- the worker and terraform versions, host and user

A definition applied while any of its modules came from a `local` path is tagged `local-module-paths`. The tag is meant for tracking a trend over time, not for alerting.

### Metadata

`metadata` is a map of facts the worker can't know by itself, such as the pipeline or job that started a run, a link back to it, or a pull request number. The worker never interprets it: the map is rendered with the rest of the configuration and recorded verbatim as `provenance.metadata` in each run record and in the manifest of each plan the run saves, so it also travels in the run and plan events, and anything acting on a saved plan later can read it back.

``` yaml
terraform:
  reporting:
    metadata:
      pipeline: {{ env.CI_PIPELINE_ID | default(none) | tojson }}
      pull_request: {{ env.PR_NUMBER | default(none) | tojson }}
      requested_by: {{ env.BUILD_USER | default('') | tojson }}
{% if 'TICKET' in env %}
      ticket: {{ env.TICKET | tojson }}
{% endif %}
```

- Values are strings, numbers or booleans; a mapping or list is refused when the configuration loads.
- A key whose value is null is dropped, so `default(none)` leaves no key behind when the variable is unset. An empty string is kept as a value; `default(none, true)` also drops a variable that is set but empty, which CI systems often export.
- The configuration is rendered with strict undefined variables, so an `env.X` that may be unset needs `default(...)` or an `{% if 'X' in env %}` guard.
- `tojson` quotes the value so YAML reads it back as the same string whatever characters it holds. Without it, YAML decides the type (`4821` becomes a number, a date is refused) and values holding `: `, ` #` or a newline break the file.
- Keys must be strings, numbers must be finite, and a date must be quoted.
- Metadata is stored in plain text in the state bucket and sent on the event bus. Never put secrets in it.

`--run-label` is the command line's way to tag a run; `metadata` is the configuration's.

## JSON Schema

The models live in `tfworker.report` and have no web or cloud dependencies, so other tools can import the same contract. JSON Schema exports are published with these docs:

- [run-v1.schema.json](schemas/run-v1.schema.json)
- [status-v1.schema.json](schemas/status-v1.schema.json)
- [plan-v1.schema.json](schemas/plan-v1.schema.json)

Regenerate them with `python -m tfworker.report.schema docs/schemas`; a test fails when they are out of date.

## Saved plans and the apply gate

Every plan the worker saves, in the backend with `--backend-plans` or on disk with `--plan-file-path`, gets a `tfworker.plan/v1` manifest. The manifest records the run that made the plan and its provenance, the definition, whether it is a destroy plan, the lineage, serial and S3 version id of the state it was made against, the plan's sha256 and size, its change counts, changed resource addresses and changed output names (never values), the modules it was made with (`module_sources`, shaped like the run record's; `null` when they could not be read, as in manifests from older workers), when it was made and when it expires (`--plan-ttl`, default `7d`; `0` means it never expires), and its status with a history of every change.

In the backend each manifest is a record of its own at `<prefix>/_tfworker/history/YYYY/MM/plans/<definition>/<plan_id>/manifest.json`, so a plan's history survives a newer plan made for the same definition, and terraform's plan output is kept beside it as `plan.log`. The plan file itself is at `<prefix>/_tfworker/live/plans/<definition>/<plan_id>.tfplan`, and the slot of the run that made it, `live/slots/<definition>/run/<run_id>` (or `default` without `--run-id`), holds a small pointer naming its record; an apply with the same `--run-id` finds the plan there. The plan file is uploaded before its record is written and the slot points to the record last, so a record never names a missing file and a slot never names a missing record. Retiring a plan removes its file and any slot pointer that still names it. On disk the manifest sits beside the plan as `<definition>.tfplan.manifest.json`.

With the s3 handler's `plan_json` option (`handlers: {s3: {plan_json: true}}`), once a plan saved in the backend is in its slot, the worker also keeps its changes as `plan.json.gz` beside its record, for the console's full plan view. It is terraform's JSON plan reduced to `format_version`, `terraform_version`, `resource_changes` and `output_changes`, and within those to an allow-list of keys, gzipped. A value terraform marks in `before_sensitive` or `after_sensitive` is replaced with null on both sides of the change, as terraform's text plan hides it on both; of an import, only its id is kept, and `generated_config`, the HCL terraform writes for an import, is left out. That hides what terraform knows is sensitive (provider schemas, `sensitive` variables and outputs); anything else, such as a secret in an attribute that isn't marked sensitive, is uploaded as it is. It is history, kept after the plan is applied or retired until the `history` lifecycle rule expires it. If it can't be read or uploaded, the worker logs a warning and saves the plan without it.

A plan starts out `pending`. From there it becomes `applying` and then `applied` or `failed`, or it is retired as `stale` (the state changed), `superseded` (a newer plan replaced it), `expired` or `discarded` (its file no longer matches the manifest). When terraform never started, for example because a PRE hook failed, the plan is released from `applying` back to `pending` so a later run can still apply it. A plan is only applied when:

1. it is `pending`
2. it has not expired
3. its file matches the manifest's sha256
4. it is a destroy plan exactly when the run is destroying
5. its lineage and serial still match the state
6. this run won the conditional write that moves it from `pending` to `applying`

The last step means two runs never apply the same plan at the same time; the one that loses is refused. A refused plan counts as that definition's apply failure and follows `--apply-failures`. Expiry is judged by the clock of the machine applying the plan, so keep worker clocks in sync. The state version id in the manifest is advisory; the lineage and serial check is what refuses an out of date plan.

After a successful apply or destroy, every other pending backend plan for that definition is marked `stale` straight away, rather than waiting for a later run to find its lineage out of date, and its plan file is removed. Pending backend plans are found through small index entries under `<prefix>/_tfworker/live/pending/<definition>/`, so this never lists the whole bucket. `--force-plan` marks the plan it replaces `superseded`. Records stay behind for reporting, and `worker plans` lists, discards and sweeps them (see [Saved plan commands](running.md#saved-plan-commands)). Preview plans saved by older workers under `<prefix>/_tfworker/previews/` are never applied; remove them, or expire them with a bucket lifecycle rule on that prefix.

Plans on disk are never pending fleet wide, since only the holder of the file can apply them, but they are gated and taken the same way, and applying one still marks the definition's pending backend plans stale.

A backend plan is found only through its slot, so one with no manifest, made by a worker older than 2.0, is never applied: a run with `--plan` plans again, and an apply-only run skips the definition. A plan file in `--plan-file-path` with no manifest is still applied with a warning; `--require-plan-manifest` (`WORKER_REQUIRE_PLAN_MANIFEST`) refuses it instead.

## Streaming events

The records can also be pushed as [CloudEvents](https://cloudevents.io) 1.0, for dashboards, Argo Events sensors or alerting that should not poll the bucket. Set `format: cloudevents` on the `sqs` handler and give it queues, an EventBridge bus, or both:

``` yaml
handlers:
  sqs:
    format: cloudevents
    queues:
      https://sqs.us-east-1.amazonaws.com/123456789012/all-events:
        types: ["*"]
      https://sqs.us-east-1.amazonaws.com/123456789012/plans:
        types: ["io.tfworker.plan.*"]
    event_bus: tfworker
    types: ["io.tfworker.run.v1", "io.tfworker.status.v1"]
```

Each event's `data` is exactly what was written, and an event is only sent after that write succeeded, so the bucket stays the source of truth and a consumer that missed events can reconcile from it. Plan events also cover manifests kept on disk with `--plan-file-path`, which only the run's own machine has. Run and status events need `reporting` configured and a recorded run (`--backend-plans`, or `backend_plans_only: false`), and lock events need `locking` configured (see [State locks](locking.md)). The event types are:

- `io.tfworker.run.v1`: a `tfworker.run/v1` record, once per run.
- `io.tfworker.status.v1`: a `tfworker.status/v1` snapshot, after each update. The `subject` is the definition.
- `io.tfworker.plan.v1`: a `tfworker.plan/v1` manifest, each time it is written or changes status.
- `io.tfworker.lock.waiting`: the worker started waiting for a held state lock. `data` has the deployment, definition, the lock's details and how long the worker will wait.

Every event has `source` `urn:tfworker:deployment:<deployment>` and a `tfworkerrunid` extension attribute naming the run that caused it. `types` (shell-style patterns) filters which events are sent; the top-level `types` applies to the bus and to every queue without its own `types`, and a queue rule's own `types` replaces it for that queue. An empty list is rejected. SQS messages carry a `content-type` message attribute of `application/cloudevents+json`. On the bus, events are sent with `Source` `tfworker` (`event_source` changes it) and the event type as `DetailType`, with the whole envelope as `Detail`.

A failure to publish is logged and never fails the run. Events are sent as they happen, so the clients give up after a 5 second connect timeout, a 10 second read timeout and two attempts. EventBridge limits an entry to 256 KiB, and SQS a message to the queue's maximum size (up to 1 MiB), so a very large run record may be rejected; it is still in the bucket. Without `format: cloudevents`, the `sqs` handler keeps sending its original per-stage messages. Publishing needs `sqs:SendMessage` (and, to catch a missing queue at startup, `sqs:GetQueueAttributes`) on the queues, and `events:PutEvents` on the bus, plus `events:DescribeEventBus` when `event_bus` is a name (for an ARN it only avoids a startup warning). Queues and buses may be in other accounts and regions. [AWS setup for the event stream](aws-events.md) covers the queues, bus, rules, encryption and policies end to end, with a Terraform example.

The [management console](console/events.md) can read the events from a queue, so its screens follow runs as they happen instead of waiting for its next reconcile.

## IAM

On top of what terraform needs, the backend credentials need `s3:GetObject`, `s3:PutObject` and `s3:PutObjectTagging` (for the [retention tags](#retention)) on `<prefix>/_tfworker/*` (plus `s3:DeleteObject` and `s3:ListBucket` there for saved plans, their slots, the pending plan index and plan records), `s3:GetObject` on the state (for lineage and serial), and `sts:GetCallerIdentity` for the account id. Applying a plan from `--plan-file-path` with an S3 backend needs the `_tfworker` permissions too, since it marks the definition's pending backend plans stale. Publishing events uses the worker's main AWS session, not the backend credentials; see [AWS setup for the event stream](aws-events.md#worker).
