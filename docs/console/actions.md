# Plan and lock actions

The console can retire saved plans and remove dead state locks. Each action reads the object again from the store rather than trusting the last reconcile, and changes it with a conditional write, so a worker acting at the same moment either wins or makes the action fail cleanly. Actions are refused while the console shows the [demo](install.md#docker). On the screens, each action sends the browser back to the screen it came from with the outcome, so reloading doesn't repeat it.

## Saved plans

Operators curate pending saved plans from `/plans` and each plan's page, or with the API:

| Action | API | What it does |
| --- | --- | --- |
| Re-check | `POST /api/v1/plans/{store}/{plan_id}/recheck` | compares the plan with its state now: `stale` when the state moved on or is gone, `expired` past its expiry, still pending otherwise |
| Expire | `POST /api/v1/plans/{store}/{plan_id}/expire` | marks a plan `expired` once it is past its own expiry or its group's plan TTL |
| Discard | `POST /api/v1/plans/{store}/{plan_id}/discard` with `{"reason": "..."}` | marks a pending plan `discarded`; the reason is required |

Each needs the operator role on the plan's group, and only works on a pending plan. The move is recorded in the manifest's history with who made it and why. A plan that leaves pending also loses its plan file and log, as when the worker retires one; its manifest stays as the record. The console only deletes a plan file under the plan's own definition in its deployment, and a re-check only reads that definition's own state, whatever the manifest names, so a forged manifest can't reach another deployment.

## Apply and re-plan triggers

The console can ask whatever starts your worker runs to apply a saved plan, or to make a new plan with the same inputs, by sending a message to an SQS queue. It never runs terraform itself, and it never moves the plan: the worker's [apply gate](../reporting.md#saved-plans-and-the-apply-gate) still checks every plan before applying it.

``` yaml
trigger:                  # every store
  apply:
    queue_url: https://sqs.us-east-1.amazonaws.com/123456789012/tfworker-apply
    region: us-east-1
    credentials:
      role_arn: arn:aws:iam::123456789012:role/tfworker-console-trigger
  plan:
    queue_url: https://sqs.us-east-1.amazonaws.com/123456789012/tfworker-plan
    region: us-east-1

stores:
  - name: prod
    region: us-east-1
    bucket: prod-terraform-state
  - name: sandbox
    region: us-west-2
    bucket: sandbox-terraform-state
    trigger:              # merged over the top-level trigger
      apply: ~            # no applies from the console here
      plan:
        queue_url: https://sqs.us-west-2.amazonaws.com/123456789012/sandbox-plan
        region: us-west-2
        credentials: ~    # back to the base role or ambient credentials
```

A store's `trigger` is deep-merged over the top-level one when the stores file loads: mappings merge key by key, scalars and lists replace, and `~` removes an inherited key. A store's `message` replaces an inherited one whole. `trigger: ~` on a store inherits everything; set `apply: ~` and `plan: ~` to turn triggers off for it. The merged result is checked per store, and a mistake fails startup naming the store. An action left out, or with `enabled: false`, is not offered. A trigger's credentials come only from the trigger, never from the store, so a store's read-only role stays read-only and one queue can serve every store. Every field is in the [reference](../reference/console.md#triggers).

Operators see **Apply** on a pending plan and **Re-plan** on any plan, on the plan's page and on each plan of a definition's page; a definition with nothing pending offers Re-plan from its newest plan. Each opens a confirmation showing the exact message, and sends one message for that one definition. The API is `POST /api/v1/plans/{store}/{plan_id}/apply` and `.../replan`. Buttons that can't be used are greyed out with the reason.

- **Apply** reads the plan's manifest from the store again and refuses a plan that is not pending, is kept outside the backend, has expired or passed its group's plan TTL, has a newer pending plan for the same definition (read from the store's pending index, so a plan saved since the last reconcile counts), or whose state has moved since it was made (the same check as Re-check). It also holds back a second apply of the same plan for 15 minutes after one was sent, so a double click or two operators don't queue two runs; the console never marks the plan, so after that the worker's apply gate is what refuses a repeat.
- **Re-plan** works from a plan in any status. Its message carries the source plan's run id, commit, branch, labels and [metadata](../reporting.md#metadata), so the new plan replaces the source plan in its run, and handlers that track the run, such as the GitHub check run, update it. A message that should start a separate run can send `{{ new_run_id }}` instead. A second re-plan of the same plan is held back for 15 minutes too.

### A whole run

A run's page, `/runs/{run_id}` (linked from the runs list), lists every plan the run id made, grouped by deployment across stores, with the labels and metadata recorded with it. It offers two bulk actions:

- **Apply all current** sends an apply for each plan that passes the Apply checks above; the rest are skipped with the reason.
- **Re-plan all** sends a re-plan for each plan, each in its source plan's run, so the new plans replace these on the run's page. A message that sends `new_run_id` gets one id shared by every message of the batch.

A run is acted on whole: the page, the confirmation and the send ignore the store, deployment, group and definitions filters, and cover every plan of the run in the groups you can see. The counts on the buttons come from the console's database; the confirmation checks every plan against its store again, so a plan whose state has moved since the last reconcile is skipped there. The confirmation renders every message: the fields all messages share are shown once, with `‹per message›` where they differ, then one row per message with the differing fields as columns (leaving out each message's own event id and links), each row expandable to its full message. Click a column heading to sort by it, in the browser. **Columns** above the table lists every field of the rendered messages as a dotted path (`data.plan_id`, `data.metadata.team`, ...), so the fields of a custom `message` are there too, each marked "differs" or "same in all". Ticking a field adds it as a sortable column; **Reset to differing fields** goes back to the default. The fields you tick or untick are kept in this browser's local storage, as changes to that default, so a field that differs in a later batch is still shown unless you unticked it; nothing is sent to the console. Fields that differ but are not shown are listed under the table when JavaScript is off. Skipped plans are listed with why. Type `apply N` (or `replan N`) to confirm.

Each message is sent and audited on its own, like a single send, with the reason `apply all for run <run_id>` or `re-plan all for run <run_id>`. Nothing is sent when any message fails to render, or when the plans that pass the checks at send time are not exactly the ones confirmed; review the run again then. A re-plan's `new_run_id` is the one shown on the confirmation. A send that fails is reported (the first few by name; the audit log has them all) and the rest still go; the outcome is then `partial`.

The API mirrors this. `GET /api/v1/runs/{run_id}/apply/preview` (or `.../replan/preview`) sends nothing and returns the plans that would be sent, the skipped ones with why, messages that can't be rendered, and the `expected` count, `digest` and re-plan `new_run_id`. `POST /api/v1/runs/{run_id}/apply` (or `.../replan`) takes `{"expected": N}`, and optionally the preview's `digest` and `new_run_id` to send exactly what was previewed; it answers with an outcome of `done` or `partial`.

### Everything a filter matches

The plans list and Fleet offer the same two actions over everything their filters match, every page of it, not just what is on screen:

- On **Plans**, **Apply all matching** and **Re-plan all matching** cover every plan the status, toggles (such as "Outputs only") and search match. Each definition gets one message, from its newest plan that can be sent; its other plans are skipped with why, and an older sibling is skipped for apply as superseded.
- On **Fleet**, they cover every definition the health tile, the changes split and the search match, using each definition's newest current pending plan. Definitions with no pending plan are skipped. Without a health filter that is every definition Fleet lists as needing attention.

The buttons show only when a store has triggers configured. Unlike a run, the scope filters (store, deployment, group, definitions) apply here: they are part of what you filtered. One bulk action covers at most 250 matching plans (on Plans counted before the one-per-definition rule, so with `status=all` a definition's older plans count too); with more, narrow the filters. Fleet refuses an unknown `health` or `changes` value rather than widening the set. The confirmation, checks, `apply N` confirm, digest and per-message audit are the same as for a run, and the audit reason names the filters, such as `apply all matching plans (status=pending, outputs_only, deployment=east)`, scope included.

The API is `GET /api/v1/bulk/plans/{apply|replan}/preview` and `POST /api/v1/bulk/plans/{apply|replan}`, with the query parameters of `GET /api/v1/plans` (`status`, `definition`, the toggles such as `outputs_only`, and `q`) except `limit` (`status` defaults to `pending` here; `status=all` covers every status), and `GET /api/v1/bulk/fleet/{apply|replan}/preview` and `POST /api/v1/bulk/fleet/{apply|replan}` with Fleet's (`health`, `changes`, `q`, `unreported`), taking the same body as a run's.

Who may send is decided by one check, given the user, the action, and the plan's store, deployment, definition and group. Today it allows the operator role on the plan's group.

### Messages

A message is a YAML mapping. Each string value is rendered with Jinja: a value that is exactly one `{{ expression }}` keeps the expression's type (a map stays a map, a number a number), and a value that renders to null, or uses a variable or key that isn't there, is left out, so optional fields simply disappear. The result is sent as JSON. The console ships a CloudEvents default for each action that uses every variable; a `message` you set replaces it entirely. A message that fails to render is refused before anything is sent, and templates are checked when the stores file loads, including that the result is valid JSON. An unquoted YAML date or timestamp is sent as its ISO 8601 string (`2026-12-05`, `2026-12-05T10:30:00+00:00`), with no offset when the timestamp has no zone; quote a time of day, which YAML otherwise reads as a number of seconds. A map variable such as `labels` used inside other text renders as Python text; use `{{ labels | tojson }}` there, or give it a value of its own. `console_url` is only filled when `TFWORKER_CONSOLE_PUBLIC_URL` is set, never from the request's host. The variables and the defaults are listed in the [reference](../reference/console.md#message-variables).

``` yaml
trigger:
  apply:
    queue_url: https://sqs.us-east-1.amazonaws.com/123456789012/deploys
    region: us-east-1
    message:
      kind: apply
      target: "{{ deployment }}"
      limit: "{{ definition }}"
      ref: "{{ metadata.git_ref }}"        # left out when the run didn't record it
      requested_by: "{{ user }}"
```

For a FIFO queue (a URL ending in `.fifo`), `message_group_id` is a Jinja string such as `"{{ deployment }}"` (`tfworker` when left out). An apply's deduplication id is `apply-<plan_id>`, so SQS drops a repeat within its 5-minute window; a re-plan's is its `event_id`.

Every send, refused or not, is in the audit log as `plan.apply` or `plan.replan`; a sent one also records the queue and the SQS message id. The message body is not logged.

The trigger's credentials need `sqs:SendMessage` on the queue, and `kms:GenerateDataKey` and `kms:Decrypt` on its key when it is encrypted. Allow sending only to the console and whatever else may start runs.

## Force-unlocking a lock

A state lock can be force-unlocked from `/locks`, or with `POST /api/v1/locks/{store}/{deployment}/{definition}/force-unlock` and `{"lock_id": "...", "confirm": "<definition>"}`, only when it is provably dead:

- its holder's worker lease stopped beating, or
- it has no lease and is older than `TFWORKER_CONSOLE_LOCK_STALE_AFTER`.

The console removes the lock only if it is still the same object, so a lock taken in the meantime is left alone. The dead holder's lease is removed with it if unchanged; if that fails, the unlock still counts and says so. The group's `force_unlock` policy says whether operators or only admins may do it, and the person must type the definition's name to confirm.

## Audit log

Every attempt is written to the audit log, including those refused for a role, a live lock or a plan no longer pending. The entry is written as `started` before the store is touched and then given its outcome, so an entry left `started` means the console stopped partway through. `/audit` and `GET /api/v1/audit` show it, newest first, to whoever may see the deployment's group. Rebuilding the projection keeps it.

## Permissions

The console writes only plan manifests and their index entries under `<prefix>/_tfworker/`, deletes retired plan files under `<prefix>/_tfworker/live/plans/`, and writes `*.tflock` objects and `*.tfworker-lease.*` objects. On top of what the [reconciler needs](stores.md#permissions), its role needs `s3:PutObject` and `s3:DeleteObject` on those keys, `s3:PutObjectTagging` on `<prefix>/_tfworker/*` for the [retention tags](../reporting.md#retention), and `s3:GetObject` on the state files for re-checks.
