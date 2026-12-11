# Deployment groups

Groups such as Production, Non-prod and Sandbox sort the fleet, scope what people see and may do, and carry a policy for saved plans and force-unlocks. They are defined in a YAML file named by `TFWORKER_CONSOLE_GROUPS_FILE`, kept beside the stores file rather than in the database, so rebuilding the projection keeps them.

``` yaml
groups:                 # listed in fleet sort order
  - name: Production
    plan_ttl: 1d        # pending saved plans older than this are flagged
    force_unlock: admins
    full_plans: false   # unset uses the store's full_plans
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

With the Helm chart, put the same YAML under `groups:` in the values, or name an existing ConfigMap holding `groups.yaml` with `groupsConfigMap`.

Rules and assignments name deployments. A deployment's name is the `{deployment}` segment of its store's prefix template (see [stores](stores.md)), and an assignment under `deployments:` is `store/deployment`. Rules are tried in order and the first match wins; an assignment wins over every rule. A rule without `store:` applies in every store.

Group names are compared without regard to case. Each deployment belongs to exactly one group, stored with it at startup and on every reconcile, so scoping by group filters in the database. A deployment no assignment or rule names goes into **Unassigned**, which sorts last and gets the default policy: no plan TTL, and only admins may force-unlock. Every field is in the [reference](../reference/console.md#groups-file).

## What groups change

- Every view can be scoped with `group`, and the screens have a group picker.
- Within each health level, the fleet sorts by group order.
- Fleet lists deployments by group, in group order, with each group's plan TTL and who may force-unlock. A group with a problem starts expanded; with a single group, the header is left out.
- `GET /api/v1/groups` lists each group's policy, members and health counts.
- A group's `plan_ttl` flags older pending saved plans as `over_ttl`, with their `ttl_expires_at`, for cleanup. The worker still applies them, so they still count as pending. A plan's own `expires_at` and `expired` come from its manifest.
- `force_unlock` says whether operators or only admins may [force-unlock](actions.md#force-unlocking-a-lock) a dead lock in the group.
- `full_plans` keeps each saved plan's JSON in the group's deployments for full plan views; unset, the store's `full_plans` decides. See [full plans](stores.md#full-plans).
- [Roles](access.md) can be granted on only some groups.
