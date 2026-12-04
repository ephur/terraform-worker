# AWS setup for the event stream

The worker can publish its run records, status snapshots, plan manifests and lock waits as CloudEvents (see [Streaming events](reporting.md#streaming-events)), and the [management console](console/events.md) can read them from a queue so its screens follow runs as they happen. This page lists the AWS resources and permissions that takes, and ends with a [Terraform example](#terraform-example) that creates all of them.

None of this is needed for reporting itself. Records are written beside each state whether or not events are sent, and the console's reconciler reads them from the bucket on its own. Events only make the console, or any other consumer, see changes sooner.

## Topology

There are two ways to get events into a queue, and the console reads both:

``` text
direct:       worker --SendMessage--> SQS queue --ReceiveMessage--> console
                                          |
                                          +--> dead-letter queue

EventBridge:  worker --PutEvents--> event bus --rule--> SQS queue --> console
                                              \--rule--> other targets
```

- **Direct** is the simplest: one queue, one queue policy, and the worker sends to it. Use it when the console is the only consumer.
- **EventBridge** suits more than one consumer. The worker sends each event once, and a rule per consumer routes it to that consumer's queue, Lambda or other target. It also keeps every consumer's queue out of the worker's configuration.

An SQS queue gives each message to one reader. The console's replicas share a queue on purpose, so each event is applied once, but anything else that reads the same queue, such as an Argo Events sensor or an alerting job, takes events away from the console. Give every consumer its own queue: list several queues in the handler, each with its own `types`, or add a rule per consumer on the bus.

Sending to the same queue both directly and through a rule delivers every event twice. The console applies events idempotently, so this is harmless but wasteful; pick one path per queue.

## Worker

The `sqs` handler publishes with the worker's main AWS session: the `--aws-access-key-id`, `--aws-profile` or ambient credentials, through `--aws-role-arn` when it is set, in `--aws-region`. The backend session (`--backend-region`) is not used. See the [CLI reference](reference/cli.md).

``` yaml
terraform:
  handlers:
    sqs:
      format: cloudevents
      queues:
        - https://sqs.us-east-1.amazonaws.com/123456789012/tfworker-events
      # or, through EventBridge:
      # event_bus: tfworker
```

When the handler starts, it checks its targets, and a run whose targets fail the check stops before any definition runs:

- Each queue is checked with `GetQueueAttributes`. A queue that does not exist stops the run, named in the error. When the worker may not call `GetQueueAttributes` on a queue, it logs a warning and sends anyway, so a queue whose owner grants only `sqs:SendMessage` still works; allowing `GetQueueAttributes` too lets a missing queue be caught at startup.
- The bus is checked with `DescribeEventBus`. When `event_bus` is an ARN and that call is denied, as it may be for a bus in another account, the worker logs a warning and publishes anyway; any real problem shows on the first publish. A denied bus name still stops the run.

Queues and buses can be in any account and region. Each queue is reached in the region its URL names, such as `eu-west-1` in `https://sqs.eu-west-1.amazonaws.com/...`, and a bus ARN in the region it names; a bus name, or a URL without a region, uses `--aws-region`. Another account needs no assumed role: the target's resource policy lets the worker's role in (see [Cross-account queues](#cross-account-queues) and [EventBridge](#eventbridge)).

After that, a failed send is logged and never fails the run.

Use a standard queue. The handler sends no message group id, so a FIFO queue rejects every message.

The worker's policy:

``` json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "SendEvents",
      "Effect": "Allow",
      "Action": ["sqs:GetQueueAttributes", "sqs:SendMessage"],
      "Resource": "arn:aws:sqs:us-east-1:123456789012:tfworker-events"
    },
    {
      "Sid": "PublishToBus",
      "Effect": "Allow",
      "Action": ["events:DescribeEventBus", "events:PutEvents"],
      "Resource": "arn:aws:events:us-east-1:123456789012:event-bus/tfworker"
    }
  ]
}
```

Keep only the statements for the targets you use. When a queue is encrypted with a customer managed KMS key, sending to it also needs `kms:GenerateDataKey` and `kms:Decrypt` on that key (see [Encryption](#encryption)).

## Queue

| Setting | Value | Why |
| --- | --- | --- |
| Type | standard | The handler sends no message group id. |
| Visibility timeout | 30 seconds (the default) or more | A received batch of up to 10 events is applied well within it. A message whose store is reconciling is put back after 10 seconds regardless. |
| Receive wait time | any | The console long-polls for 20 seconds on every receive. |
| Message retention | 1 day is plenty | An event older than the store's last reconcile is skipped, since the reconcile already read the object. Retention only matters while the console is down, and its first reconcile catches up. |
| Maximum message size | 1 MiB (1,048,576 bytes, the largest SQS allows) | Set it explicitly, since older queues and tools default to 256 KiB. A larger run record is rejected and logged; it is still in the bucket. Through EventBridge, its own per-entry limit (256 KiB) applies first. |
| Redrive policy | dead-letter queue, `maxReceiveCount` of 10 or more | A message that keeps failing, for example while the database is down, stops coming back. Allow for a few long reconciles, since a message waiting on one is received again. |
| Encryption | SSE-SQS, or a customer managed key | See [Encryption](#encryption). |

The dead-letter queue needs no consumer. Give it a longer retention, such as 14 days, so failed messages can be inspected, and alarm on its `ApproximateNumberOfMessagesVisible`.

Anyone who can send to the queue can put rows in the console's projection until the next reconcile removes them, so allow `sqs:SendMessage` only to the worker roles, or to the EventBridge rule. The queue policy for the direct path:

``` json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "WorkersSend",
      "Effect": "Allow",
      "Principal": {"AWS": "arn:aws:iam::123456789012:role/tfworker"},
      "Action": ["sqs:GetQueueAttributes", "sqs:SendMessage"],
      "Resource": "arn:aws:sqs:us-east-1:123456789012:tfworker-events"
    }
  ]
}
```

A queue policy is optional for principals in the queue's own account, whose IAM policy is enough. It is what keeps other principals out when combined with a narrow IAM setup, and what lets EventBridge in.

### Cross-account queues

For a queue in another account, both sides must allow the send: the worker's IAM policy (as above, naming the queue's ARN), and the queue policy, naming the worker's role. In this example the worker runs in account `210987654321` and the queue lives in account `123456789012`, in `eu-west-1`:

``` json
{
  "Sid": "WorkerAccountSends",
  "Effect": "Allow",
  "Principal": {"AWS": "arn:aws:iam::210987654321:role/tfworker"},
  "Action": ["sqs:GetQueueAttributes", "sqs:SendMessage"],
  "Resource": "arn:aws:sqs:eu-west-1:123456789012:tfworker-events"
}
```

With a customer managed key, the key policy in the queue's account must also grant that role `kms:GenerateDataKey` and `kms:Decrypt`, and the worker's IAM policy must allow both on the key's ARN. SSE-SQS needs neither.

## EventBridge

Use a custom bus, such as `tfworker`, rather than the account's default bus, so the rules and the bus's resource policy only concern these events. The worker puts each event with:

- `Source`: `tfworker`, or the handler's `event_source`
- `DetailType`: the event type, such as `io.tfworker.run.v1`
- `Detail`: the whole CloudEvents envelope

A rule that routes every worker event to the console's queue:

``` json
{
  "source": ["tfworker"],
  "detail-type": [{"prefix": "io.tfworker."}]
}
```

Narrow `detail-type` for a consumer that only wants some events, for example `["io.tfworker.plan.v1"]`. The console needs run, status, plan and lock events to keep every screen current; it ignores types it does not know.

The queue receives EventBridge's own event with the CloudEvent as its `detail`; the console unwraps it. Use the default input on the target, not an input transformer, so the body keeps that shape.

The rule's target queue needs a policy statement that lets EventBridge send for that rule only:

``` json
{
  "Sid": "EventBridgeSends",
  "Effect": "Allow",
  "Principal": {"Service": "events.amazonaws.com"},
  "Action": "sqs:SendMessage",
  "Resource": "arn:aws:sqs:us-east-1:123456789012:tfworker-events",
  "Condition": {
    "ArnEquals": {
      "aws:SourceArn": "arn:aws:events:us-east-1:123456789012:rule/tfworker/tfworker-console"
    }
  }
}
```

The bus can be in another account, such as a central events account: set `event_bus` to its ARN (here a bus in account `123456789012`, published to by a worker in `210987654321`), and give the bus a resource policy that allows `events:PutEvents` from the worker's role, with `events:PutEvents` on the bus ARN in the worker's IAM policy too. The startup check then usually just warns that it could not describe the bus.

``` json
{
  "Sid": "WorkerAccountPuts",
  "Effect": "Allow",
  "Principal": {"AWS": "arn:aws:iam::210987654321:role/tfworker"},
  "Action": "events:PutEvents",
  "Resource": "arn:aws:events:us-east-1:123456789012:event-bus/tfworker"
}
```

When the console's queue is in another account in the same region, the rule can target it directly: give the target an execution role allowed `sqs:SendMessage` on the queue, and let that role in through the queue policy. For another region, a rule on the worker's bus targets a bus in the console's region (with a role allowed to put events there, and that bus's resource policy allowing it), and a rule on that bus targets the queue.

## Encryption

SSE-SQS (`sqs_managed_sse_enabled`) encrypts the queue with keys SQS manages, and needs no KMS permissions from anyone. It works with EventBridge.

With a customer managed KMS key:

- the worker needs `kms:GenerateDataKey` and `kms:Decrypt` on the key to send directly
- EventBridge needs the same two actions, granted in the key policy to `events.amazonaws.com`, to deliver from a rule
- the console needs `kms:Decrypt` to receive
- the dead-letter queue needs its own key, or the same one, with the same grants for the console if anything reads it

The AWS managed key `aws/sqs` cannot be used with an EventBridge target, since its key policy cannot be changed to admit EventBridge. Use SSE-SQS or a customer managed key instead.

## Console

The console reads the queue from its web pods. It uses the pods' ambient credentials (IRSA on EKS, or the default profile in the files from `awsProfiles.existingSecret`; a store's named `profile` does not apply here), through the base role when `awsRoleArn` sets one, and with `events.roleArn` it assumes that role first, again every 15 minutes and after a failed receive or delete. The region comes from the queue URL unless `events.region` sets it.

``` yaml
events:
  enabled: true
  queueUrl: https://sqs.us-east-1.amazonaws.com/123456789012/tfworker-events
  roleArn: ""   # optional: a role to assume to read the queue
  region: ""    # only when the URL does not name one
```

The reader's policy goes on the role that reads the queue: the one named by `roleArn`, otherwise the base role when `awsRoleArn` sets one, otherwise the IRSA role. Roles it is assumed from need none of it:

``` json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadEvents",
      "Effect": "Allow",
      "Action": [
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility"
      ],
      "Resource": "arn:aws:sqs:us-east-1:123456789012:tfworker-events"
    }
  ]
}
```

Add `kms:Decrypt` on the queue's key when it uses a customer managed key. With `roleArn`, the pods' own credentials (or the base role) also need `sts:AssumeRole` on that role, and the role's trust policy must allow them. With `awsRoleArn`, the same applies to the base role: the pods' own credentials need `sts:AssumeRole` on it, and its trust policy must allow them. The console can read a queue in another account this way, unlike the worker.

These permissions are only for events. The reconciler's S3 permissions are listed in the console's [Stores and the projection](console/stores.md#permissions).

## Terraform example

A queue and dead-letter queue fed both ways, for a worker role and a console IRSA role that already exist. Drop the EventBridge resources and the `EventBridgeSends` statement for a direct-only setup, or the `WorkersSend` statement and the worker's SQS permissions for EventBridge only.

``` hcl
variable "worker_role_name" {
  description = "The role the worker runs as (--aws-role-arn, or its ambient role)."
  type        = string
}

variable "console_role_name" {
  description = "The console's IRSA role."
  type        = string
}

data "aws_iam_role" "worker" {
  name = var.worker_role_name
}

data "aws_iam_role" "console" {
  name = var.console_role_name
}

resource "aws_sqs_queue" "events_dlq" {
  name                      = "tfworker-events-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "events" {
  name                       = "tfworker-events"
  visibility_timeout_seconds = 30
  message_retention_seconds  = 86400
  receive_wait_time_seconds  = 20
  max_message_size           = 1048576
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.events_dlq.arn
    maxReceiveCount     = 10
  })
}

resource "aws_cloudwatch_event_bus" "tfworker" {
  name = "tfworker"
}

resource "aws_cloudwatch_event_rule" "console" {
  name           = "tfworker-console"
  event_bus_name = aws_cloudwatch_event_bus.tfworker.name
  event_pattern = jsonencode({
    source        = ["tfworker"]
    "detail-type" = [{ prefix = "io.tfworker." }]
  })
}

resource "aws_cloudwatch_event_target" "console" {
  rule           = aws_cloudwatch_event_rule.console.name
  event_bus_name = aws_cloudwatch_event_bus.tfworker.name
  arn            = aws_sqs_queue.events.arn
}

data "aws_iam_policy_document" "events_queue" {
  statement {
    sid       = "WorkersSend"
    actions   = ["sqs:GetQueueAttributes", "sqs:SendMessage"]
    resources = [aws_sqs_queue.events.arn]
    principals {
      type        = "AWS"
      identifiers = [data.aws_iam_role.worker.arn]
    }
  }

  statement {
    sid       = "EventBridgeSends"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.events.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.console.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "events" {
  queue_url = aws_sqs_queue.events.id
  policy    = data.aws_iam_policy_document.events_queue.json
}

data "aws_iam_policy_document" "worker_events" {
  statement {
    sid       = "SendEvents"
    actions   = ["sqs:GetQueueAttributes", "sqs:SendMessage"]
    resources = [aws_sqs_queue.events.arn]
  }

  statement {
    sid       = "PublishToBus"
    actions   = ["events:DescribeEventBus", "events:PutEvents"]
    resources = [aws_cloudwatch_event_bus.tfworker.arn]
  }
}

resource "aws_iam_role_policy" "worker_events" {
  name   = "tfworker-events"
  role   = data.aws_iam_role.worker.name
  policy = data.aws_iam_policy_document.worker_events.json
}

data "aws_iam_policy_document" "console_events" {
  statement {
    sid = "ReadEvents"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
    ]
    resources = [aws_sqs_queue.events.arn]
  }
}

resource "aws_iam_role_policy" "console_events" {
  name   = "tfworker-console-events"
  role   = data.aws_iam_role.console.name
  policy = data.aws_iam_policy_document.console_events.json
}

output "events_queue_url" {
  description = "events.queueUrl for the console, and a queue for the sqs handler."
  value       = aws_sqs_queue.events.url
}
```

With this in place, configure the worker with either the queue URL (`queues`) or `event_bus: tfworker`, not both, since both would deliver each event to this queue twice. Then set `events.enabled` and `events.queueUrl` in the console's Helm values.

## Checking it works

- The worker logs `Failed to send ... event to <queue>`, `Failed to put ... event on <bus>` or `EventBridge rejected ...` at error level when a send fails, and a run with an unreachable queue or bus stops at startup with `SQS queues not available` (naming each queue and why) or `EventBridge bus ... not available`.
- On the console, `tfworker_console_events_total` (see [Metrics](console/metrics.md)) counts messages by type and outcome. `applied` and `unchanged` mean events are arriving. A steady `ignored` usually means no configured store holds the events' deployments (it also counts unknown event types and plans kept on a worker's disk), `dropped` counts messages that are not CloudEvents, do not parse or do not fit the database, and `failed` with a growing dead-letter queue points at the database.
- The queue's `ApproximateAgeOfOldestMessage` stays near zero while the console keeps up.
