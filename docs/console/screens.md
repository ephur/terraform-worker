# Screens and API

Most screens have the same data as JSON under `/api/v1` (the API column), with the OpenAPI description at `/docs`. Every view takes `store` and `deployment` query parameters, repeatable, to narrow it, and `group` to scope it to [deployment groups](groups.md). The pickers at the top of each screen set them.

`definitions` narrows every view to definitions whose name matches a regular expression ([RE2 syntax](https://github.com/google/re2/wiki/Syntax), matched anywhere in the name, case-sensitive, up to 200 characters), such as `^net` or `dns|vpc`. RE2 runs in linear time, so no pattern can stall the console; it has no backreferences or lookarounds. Type it in the Definitions field beside the pickers. It follows navigation like the pickers and shows in the filter bar. On the screens, a pattern that doesn't compile matches nothing and the filter bar shows why; the API answers 422. Deployments and runs are kept when they hold a matching definition.

| Screen | API | Shows |
| --- | --- | --- |
| `/` | `GET /api/v1/fleet`, `GET /api/v1/deployments` | health counts, then every definition that is failing, has changes or is locked (unreported ones are counted, and listed too with `?unreported=true`), then each deployment by group with its record name and health counts; selecting a deployment scopes the screen to it. With `?health=changes`, `changes=outputs` or `changes=resources` keeps definitions whose pending plans all change only outputs, or the rest |
| `/definitions/{name}` | `GET /api/v1/definitions/{name}` and `.../timeline` | one definition across deployments: health, every pending plan with the newest one's riskiest changes, lock, recent runs, and a timeline of phases and plan changes |
| `/plans` | `GET /api/v1/plans` | plan manifests grouped by deployment, pending ones by default, 50 to a page; filtered by `status`, `definition`, `q` (a definition name, or part of a resource address a pending plan changes or moves a resource from), `siblings`, `deletes`, `over_ttl`, `local_modules` and `outputs_only` (plans that change or move no resources; a saved plan always has changes, so those are output changes) |
| `/plans/{store}/{plan_id}` | `GET /api/v1/plans/{store}/{plan_id}` | one plan: the resources it changes grouped by action (replace, delete, update, create, import, move), with the address a moved resource had before, the names and actions of the outputs it changes (never their values), its base serial and last re-check, the modules it was made with, kept apart from its resources (from the run record for manifests written before the worker recorded them), how its apply ended, provenance, history, and its sibling plans. Where [full plans](#full-plans) are on, the full plan too, and `GET /api/v1/plans/{store}/{plan_id}/json` downloads its JSON |
| `/locks` | `GET /api/v1/locks` | held locks, `live` or `stale` |
| `/runs` | `GET /api/v1/runs`, `GET /api/v1/runs/{store}/{record_id}` | run records, and the full record |
| `/runs/{run_id}` | — | the plans a run id made across deployments and stores, with the labels and metadata recorded with them, and [Apply all current and Re-plan all](actions.md#a-whole-run) |
| `/audit` | `GET /api/v1/audit` | [plan and lock actions](actions.md#audit-log), newest first |

Several runs can each leave a pending plan for the same definition against the same state. These are siblings: any one of them can be applied, and applying it makes the worker mark the rest stale. The screens badge each plan with its sibling count, and list a definition's pending plans together. Plans show resource addresses and actions only, unless full plans are on. Module sources are a record of what a plan or run used, not a health signal: modules can track branches, so only a plan with changes says a definition differs from its configuration.

## Full plans

Where a plan's group or store has [full plans](stores.md#full-plans) on the plan page opens on **Full plan**. The console reads the plan's JSON from the store when the page opens. It shows each resource change as an attribute diff, grouped by action like the summary:

- Each change shows old → new values, `(known after apply)` for values terraform learns on apply, and `(sensitive value)` for anything terraform marks sensitive. The worker removed those values before upload, so a value that is sensitive before and after can't be compared, and is shown on every update.
- A changed value that forces a replacement is marked. Unchanged attributes are counted, or shown with **All attributes**.
- Lists are compared as sequences, so reordered or repeated elements show as removed and added.
- A resource that only moves is listed under Move with its old address and no changes; one that moves and changes stays in its action's group with "moved from" and its old address. The filter matches old addresses too, and so does the Plans search.
- Changed outputs show with their values.
- Changes are collapsible, and the filter matches addresses.
- The page shows the first 200 resource changes in that order, and the filter matches only those. A change over 400 lines is cut. **Download JSON** has all of it.

**Summary** shows the manifest's view as before. When the store has no JSON for the plan (it wasn't saved, or the bucket's lifecycle rule expired the plan's history), the JSON is over the `full_plans` limits, or it can't be read, the page says why and shows the summary. The console reads at most four plans' JSON at once; a page that waits more than 10 seconds says so and shows the summary, and the download answers 503. The Full plan fact names the group or store whose setting applies.

The JSON download is the redacted JSON from the store, for anyone who can see the plan. It answers 404 when full plans are off for the plan's group or store, or the store has no JSON for the plan.

Times are stored and returned in UTC on every database.

## Health

A definition's health is the worst that applies:

- **failing**: its newest failure is newer than its newest successful plan or apply.
- **changes**: a saved plan is pending and unexpired, or its newest successful plan found changes that no successful apply has made since.
- **locked**: its state lock is held.
- **unreported**: it has a state file but no status snapshot from the worker, because run reporting is off for it, its runs don't keep plans in the backend (`backend_plans_only`), or no configuration runs it any more.
- **ok**: none of the above.

A lock is `live` while its holder's [lease](../locking.md) is fresh, and `stale` once the lease stops beating or, for a lock with no lease, once it is older than `TFWORKER_CONSOLE_LOCK_STALE_AFTER` (two hours). Lock state is judged as of the reconcile that saw it, and each lock shows how long ago that was.

## Reconciling now

`POST /api/v1/reconcile[?store=NAME]` reconciles now instead of waiting for the schedule, and returns each store's summary. It needs the admin role on every group.
