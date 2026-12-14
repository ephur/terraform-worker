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

Each store reconciles in one transaction that holds its row locked, so the schedule, the CLI and other replicas take turns. An object or deployment that can't be read or stored is reported in the store's `last_error`, and the rest still land. Each reconcile logs one record per store with its counts (`deployments`, `fetched`, `discarded`, `skipped`, `removed`, `locks`, `database_errors`), `error_count` and the first 10 `errors`, at `WARN` when it had errors. Each error is also logged when it happens. `reconcile` exits 1 when any store had errors; with `--no-fail-on-store-errors` it exits 0 unless the console's own database failed.

Accounts, API tokens and the audit log are the console's own, so `--rebuild` keeps them. [Deployment groups](groups.md) live in their own file and survive it too.

## Full plans

A deployment can show its saved plans in full, output values included, from the JSON the worker keeps with the s3 handler's [`plan_json`](../reporting.md#saved-plans-and-the-apply-gate) option. It is off unless a store sets `full_plans: true`; a group's `full_plans`, when set, wins over the store's. `GET /api/v1/plans/{store}/{plan_id}/json` reads the plan's `plan.json.gz` from the store when asked, and the console keeps no copy, so the bucket's `history` [lifecycle rule](../reporting.md#retention) sets how long full plans can be read. It answers 404 where full plans are off or the plan has no JSON. The top-level `full_plans` block caps what is read: `max_size` (gzipped, default 5MiB) and `max_json_size` (unpacked, default 100MiB). Every body is unpacked within `max_json_size` before it is sent, gzipped as kept to clients that accept gzip; a larger one is refused with 413. At most four full plans are read at once. The JSON holds what terraform does not mark sensitive, so turn it on only where everyone who can view the group may see those values.

```yaml
full_plans:
  max_size: 5MiB
stores:
  - name: prod
    bucket: tf-state-prod
    region: us-east-1
    full_plans: true
```

## Permissions

The reconciler never reads state files. It needs `s3:ListBucket` on the prefix, and `s3:GetObject` on `<prefix>/_tfworker/*`, `*.tflock` and `*.tfworker-lease.*`. [Plan and lock actions](actions.md#permissions) need more.
