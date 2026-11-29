# Screens and API

Each screen has the same data as JSON under `/api/v1`, with the OpenAPI description at `/docs`. Every view takes `store` and `deployment` query parameters, repeatable, to narrow it, and `group` to scope it to [deployment groups](groups.md). The pickers at the top of each screen set them.

| Screen | API | Shows |
| --- | --- | --- |
| `/` | `GET /api/v1/fleet` | health counts, then every definition that is failing, drifted, pending or locked. Unreported ones are counted, and listed too with `?unreported=true` |
| `/deployments` | `GET /api/v1/deployments` | each deployment, its record name and its health counts |
| `/definitions/{name}` | `GET /api/v1/definitions/{name}` and `.../timeline` | one definition across deployments: health, pending plan, previews, lock, recent runs, module versions and skew, and a timeline of phases and plan changes |
| `/plans` | `GET /api/v1/plans` | plan manifests, filtered by `status` and `definition` |
| `/locks` | `GET /api/v1/locks` | held locks, `live` or `stale` |
| `/runs` | `GET /api/v1/runs`, `GET /api/v1/runs/{store}/{record_id}` | run records, and the full record |
| `/groups` | `GET /api/v1/groups` | each group's policy, members and health counts |
| `/audit` | `GET /api/v1/audit` | [plan and lock actions](actions.md#audit-log), newest first |
| `/tracking/local-modules` | `GET /api/v1/tracking/local-modules` | the weekly share of applies that used a module from a local path |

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
