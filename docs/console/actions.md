# Plan and lock actions

The console can retire saved plans and remove dead state locks. Each action reads the object again from the store rather than trusting the last reconcile, and changes it with a conditional write, so a worker acting at the same moment either wins or makes the action fail cleanly. Actions are refused while the console shows the [demo](install.md#docker). On the screens, each action sends the browser back to `/plans` or `/locks` with the outcome, so reloading doesn't repeat it.

## Saved plans

Operators curate pending saved plans from `/plans`, or with the API:

| Action | API | What it does |
| --- | --- | --- |
| Re-check | `POST /api/v1/plans/{store}/{plan_id}/recheck` | compares the plan with its state now: `stale` when the state moved on or is gone, `expired` past its expiry, still pending otherwise |
| Expire | `POST /api/v1/plans/{store}/{plan_id}/expire` | marks a plan `expired` once it is past its own expiry or its group's plan TTL |
| Discard | `POST /api/v1/plans/{store}/{plan_id}/discard` with `{"reason": "..."}` | marks a pending plan `discarded`; the reason is required |

Each needs the operator role on the plan's group, and only works on a pending plan. The move is recorded in the manifest's history with who made it and why. A plan that leaves pending also loses its plan file and log, as when the worker retires one; its manifest stays as the record. The console only deletes a plan file under the plan's own definition in its deployment, and a re-check only reads that definition's own state, whatever the manifest names, so a forged manifest can't reach another deployment.

## Force-unlocking a lock

A state lock can be force-unlocked from `/locks`, or with `POST /api/v1/locks/{store}/{deployment}/{definition}/force-unlock` and `{"lock_id": "...", "confirm": "<definition>"}`, only when it is provably dead:

- its holder's worker lease stopped beating, or
- it has no lease and is older than `TFWORKER_CONSOLE_LOCK_STALE_AFTER`.

The console removes the lock only if it is still the same object, so a lock taken in the meantime is left alone. The dead holder's lease is removed with it if unchanged; if that fails, the unlock still counts and says so. The group's `force_unlock` policy says whether operators or only admins may do it, and the person must type the definition's name to confirm.

## Audit log

Every attempt is written to the audit log, including those refused for a role, a live lock or a plan no longer pending. The entry is written as `started` before the store is touched and then given its outcome, so an entry left `started` means the console stopped partway through. `/audit` and `GET /api/v1/audit` show it, newest first, to whoever may see the deployment's group. Rebuilding the projection keeps it.

## Permissions

The console writes only plan manifests and their index entries under `<prefix>/_tfworker/`, retired plan files and logs, `*.tflock` objects and `*.tfworker-lease.*` objects. On top of what the [reconciler needs](stores.md#permissions), its role needs `s3:PutObject` and `s3:DeleteObject` on those keys, and `s3:GetObject` on the state files for re-checks. The read-only reconciler needs none of these.
