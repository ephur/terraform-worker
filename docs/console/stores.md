# Stores and the projection

A store is a backend bucket the worker writes state to. The console reads the run records, status snapshots, plan manifests and state locks the worker writes beside each deployment's state there. List the stores in a YAML file and point `TFWORKER_CONSOLE_STORES_FILE` at it:

``` yaml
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
    credentials:
      profile: dev
```

`prefix` is the worker's `--backend-prefix`, with `{deployment}` where the deployment's name sits. Left out, it is the worker's own default, `terraform/state/{deployment}`. Left-out credentials use boto3's usual chain, so `AWS_PROFILE` and the standard environment variables work. Every field is in the [reference](../reference/console.md#stores-file).

### A base role

`TFWORKER_CONSOLE_AWS_ROLE_ARN` (`awsRoleArn` in the Helm chart) names a role the console assumes from its ambient credentials before anything else. Stores with a `role_arn` assume it from the base role, and stores without credentials use the base role itself; a store's `profile` never uses it. The event queue reader starts from it the same way. botocore assumes the base role again before its credentials expire, so long-running reconciles and the event reader keep working. The ambient credentials need `sts:AssumeRole` on the base role, and its trust policy must allow them.

This fits an EKS setup where the pod's IRSA role may only assume a working role, and the working role holds the permissions, including assuming the read roles in other accounts: the read roles then trust the working role, and every store needs only its `role_arn`.

## Reconciling

What the console knows lives in its database. It is a projection of the stores: every row can be rebuilt from them.

    tfworker-console db upgrade              # create or migrate the schema
    tfworker-console reconcile               # every store; forgets removed stores
    tfworker-console reconcile --store prod  # one store
    tfworker-console reconcile --rebuild     # empty the projection, then reconcile

Migrations fill new columns from the rows already projected. When a schema was migrated with offline SQL, or console pods of an older version kept writing during a rolling upgrade, run `reconcile --rebuild` afterwards so every row is projected by the new version.

While serving, the console reconciles every `TFWORKER_CONSOLE_RECONCILE_INTERVAL` seconds (300 by default, 0 turns it off). In Kubernetes a CronJob usually does it instead; see the [Helm chart](install.md#helm-chart). Admins can also reconcile now from the API (see [Screens and API](screens.md#reconciling-now)). To follow runs without waiting for the schedule, add [events](events.md).

Deployments are found by listing the path segment where `{deployment}` sits, and that segment is the deployment's identity; the name its newest run record gives is shown beside it. Objects whose ETag hasn't changed are skipped. A deployment whose prefix is gone or holds nothing the worker wrote, a deleted state, and a store removed from the stores file all leave the projection on the next reconcile.

Each store reconciles in one transaction that holds its row locked, so the schedule, the CLI and other replicas take turns. An object or deployment that can't be read or stored is reported in the store's `last_error`, and the rest still land. `reconcile` exits 1 when any store had errors; with `--no-fail-on-store-errors` it exits 0 unless the console's own database failed.

Accounts, API tokens, the audit log and kept plan JSON are the console's own, so `--rebuild` keeps them. Kept plan JSON can't be rebuilt once the worker's copy is gone, so back up the database to keep it. [Deployment groups](groups.md) live in their own file and survive it too.

## Full plans

Full plans are off by default. Turn them on for a store with `full_plans: true`, or for a [group](groups.md) with its own `full_plans`, which wins over the store's when set. For deployments that show full plans, the reconciler keeps a copy of each saved plan's JSON the first time it sees it. The worker writes that JSON with the s3 handler's `plan_json` option (see [reporting](../reporting.md)), with the values terraform marks sensitive removed. The console's copy outlives the worker's, so a plan stays readable after it is applied and after `worker plans gc --json-older-than` deletes the worker's copy.

``` yaml
full_plans:             # for every store
  max_size: 5MiB        # gzipped, at most 16MiB; larger plans show only their summary
  max_json_size: 100MiB # unpacked, at most 1GiB; larger plans show only their summary
  keep: 400d            # from when the worker wrote it; kept for good when unset
  fetch_limit: 500      # plan JSON read from a store on one reconcile
stores:
  - name: prod
    region: us-east-1
    bucket: prod-terraform-state
    full_plans: true
```

The console's copy is gzipped, as the worker wrote it, in its own database. A plan over `max_size`, or over `max_json_size` once unpacked, is noted with its size and its body is left out; raise the limit and the next reconcile reads it if the worker's copy is still there. On MySQL, `max_allowed_packet` must be larger than `max_size`, and InnoDB refuses a value over a tenth of its redo log (about 10MiB by default); a plan the database refuses is reported as a store error and left out, and the rest of the reconcile still lands.

Each reconcile reads at most `fetch_limit` plan JSON objects from a store, newest first in each deployment, so turning full plans on for a large fleet fills in over several reconciles. Sizes and ages come from the listing, so a worker copy older than `keep` or larger than `max_size` is never downloaded.

Kept for good, the table grows by one gzipped plan for every saved plan in the deployments that show full plans; a plan JSON is often a few KiB to a few MiB gzipped. Set `keep` to bound it. A group or store that stops showing full plans keeps what it has until `keep` removes it. A store removed from the stores file keeps its plan JSON too, which shows again if the store comes back under the same name; `keep` applies only to configured stores.

## Permissions

The reconciler never reads state files. It needs `s3:ListBucket` on the prefix, and `s3:GetObject` on `<prefix>/_tfworker/*` (which covers the plan JSON under `_tfworker/plan-json/`), `*.tflock` and `*.tfworker-lease.*`. [Plan and lock actions](actions.md#permissions) need more.
