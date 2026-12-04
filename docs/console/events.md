# Events

Reconciling on a schedule leaves the screens up to five minutes behind a run. To follow runs as they happen, have the worker's `sqs` handler send its CloudEvents (`format: cloudevents`; see [Streaming events](../reporting.md#streaming-events)) to a queue, and point the console at it:

| Setting | Meaning |
| --- | --- |
| `TFWORKER_CONSOLE_EVENTS_QUEUE_URL` | The SQS queue to read. Unset, the console only reconciles. |
| `TFWORKER_CONSOLE_EVENTS_ROLE_ARN` | A role to assume to read the queue; the base role (`TFWORKER_CONSOLE_AWS_ROLE_ARN`, see [Stores](stores.md#a-base-role)) or the ambient credentials otherwise. |
| `TFWORKER_CONSOLE_EVENTS_REGION` | The queue's region, when its URL does not name one. |

In the Helm chart these are `events.queueUrl`, `events.roleArn` and `events.region`, with `events.enabled`.

Each replica long-polls the queue and applies every run record, status snapshot, plan manifest and lock wait as it arrives. The queue can be fed by the handler directly or through an EventBridge rule; the console reads either message shape, and SQS gives each message to one replica.

## Events never overrule the reconciler

The reconciler stays the source of truth, and events only ever get ahead of it:

- An event is placed in a store by its state's bucket and key or, without them, by the deployment's name when exactly one projected deployment has it. An event no configured store holds is dropped.
- Applying an event is idempotent. A duplicate changes nothing, and neither does an event older than what is projected: an older status snapshot, a plan manifest with no more history than the current one, or a wait on a lock already shown. Run records never change once written.
- An event written before the store's last reconcile began is skipped, since that reconcile already read the object or found it gone. A late or redelivered event never brings back a released lock or a deleted plan.
- Every object an event writes is marked unread, so the next reconcile reads it from the bucket and removes the row if the object is gone. A lock from a lock wait leaves on the next reconcile if it is no longer held, and until then its holder's lease hasn't been read. Plans kept only on a worker's disk (`--plan-file-path`) are ignored, since the console can't read them.
- The comparisons use the worker's clock for what it wrote and the console's for when a reconcile began, so keep both on NTP. Skew only delays a change until the next reconcile.

## Delivery

An event that arrives while its store reconciles is put back and retried 10 seconds later, so the two never write a store at once. A message is deleted once it is applied, or when it never can be (it isn't a CloudEvent, its data is unreadable, or it doesn't fit the database). Any other failure, such as the database being down, leaves it on the queue to come back after the visibility timeout. Give the queue a redrive policy whose `maxReceiveCount` allows for a few long reconciles (10 or more), and a dead-letter queue, so a message that keeps failing stops coming back.

## Permissions

Anyone who can send to the queue can put rows in the projection until the next reconcile removes them, so allow `sqs:SendMessage` only to the workers. Reading needs `sqs:ReceiveMessage`, `sqs:DeleteMessage` and `sqs:ChangeMessageVisibility` on the queue, and `kms:Decrypt` on its key when it is encrypted. With `TFWORKER_CONSOLE_EVENTS_ROLE_ARN`, the role is assumed again every 15 minutes and after a failed receive or delete, so its sessions never expire under the consumer.

[AWS setup for the event stream](../aws-events.md) walks through the queue, dead-letter queue, EventBridge rule, encryption and the policies for both sides, including the Helm `events.*` values and which credentials the console uses, with a Terraform example.
