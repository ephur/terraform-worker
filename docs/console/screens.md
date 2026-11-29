# Screens and API

Each screen has the same data as JSON under `/api/v1`, with the OpenAPI description at `/docs`. Every view takes `store` and `deployment` query parameters, repeatable, to narrow it, and `group` to scope it to [deployment groups](groups.md). The pickers at the top of each screen set them.

| Screen | API | Shows |
| --- | --- | --- |
| `/` | `GET /api/v1/fleet` | health counts, then every definition that is failing, drifted, pending or locked. Unreported ones are counted, and listed too with `?unreported=true` |
| `/deployments` | `GET /api/v1/deployments` | each deployment, its record name and its health counts |
| `/definitions/{name}` | `GET /api/v1/definitions/{name}` and `.../timeline` | one definition across deployments: health, every pending plan with the newest one's riskiest changes, previews, lock, recent runs, module versions and skew, and a timeline of phases and plan changes |
| `/plans` | `GET /api/v1/plans` | plan manifests grouped by deployment, pending ones by default, 50 to a page; filtered by `status`, `definition`, `q` (a definition name, or part of a resource address a pending plan changes), `siblings`, `deletes`, `over_ttl` and `local_modules` |
| `/plans/{store}/{plan_id}` | `GET /api/v1/plans/{store}/{plan_id}` | one plan: the resources it changes grouped by action (replace, delete, update, create, import), its base serial and last re-check, how its apply ended, provenance, history, and its sibling plans |
| `/locks` | `GET /api/v1/locks` | held locks, `live` or `stale` |
| `/runs` | `GET /api/v1/runs`, `GET /api/v1/runs/{store}/{record_id}` | run records, and the full record |
| `/groups` | `GET /api/v1/groups` | each group's policy, members and health counts |
| `/audit` | `GET /api/v1/audit` | [plan and lock actions](actions.md#audit-log), newest first |
| `/tracking/local-modules` | `GET /api/v1/tracking/local-modules` | the weekly share of applies that used a module from a local path |

Several runs can each leave a pending plan for the same definition against the same state. These are siblings: any one of them can be applied, and applying it makes the worker mark the rest stale. The screens badge each plan with its sibling count, and list a definition's pending plans together. Plans show resource addresses and actions only; the worker records no attribute values.

Times are stored and returned in UTC on every database.

## Health

A definition's health is the worst that applies:

- **failing**: its newest failure is newer than its newest successful plan or apply.
- **drifted**: a drift check found changes.
- **pending**: a saved plan is pending and unexpired.
- **locked**: its state lock is held.
- **unreported**: it has a state file but no status snapshot from the worker, because run reporting is off for it or no configuration runs it any more.
- **ok**: none of the above.

A lock is `live` while its holder's [lease](../locking.md) is fresh, and `stale` once the lease stops beating or, for a lock with no lease, once it is older than `TFWORKER_CONSOLE_LOCK_STALE_AFTER` (two hours). Lock state is judged as of the reconcile that saw it, and each lock shows how long ago that was.

## Reconciling now

`POST /api/v1/reconcile[?store=NAME]` reconciles now instead of waiting for the schedule, and returns each store's summary. It needs the admin role on every group.
