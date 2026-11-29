"""plan summary columns and pending plans' resources

Revision ID: 0007
Revises: 0006
"""

from datetime import datetime

import sqlalchemy as sa
from alembic import context, op

from tfworker_console.sqltypes import Timestamp

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

COUNTS = ("add", "change", "destroy", "import")
BATCH = 500


def _action(actions, importing):
    if "delete" in actions and "create" in actions:
        return "replace"
    for action in ("delete", "update", "create"):
        if action in actions:
            return action
    if importing:
        return "import"
    return actions[0] if actions else "no-op"


def upgrade() -> None:
    op.add_column("plans", sa.Column("run_id", sa.String(length=255), nullable=True))
    op.add_column("plans", sa.Column("storage", sa.String(length=16), nullable=True))
    op.add_column(
        "plans",
        sa.Column("destroy", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("plans", sa.Column("expires_at", Timestamp(), nullable=True))
    op.add_column("plans", sa.Column("base_serial", sa.BigInteger(), nullable=True))
    for name in COUNTS + ("resource",):
        op.add_column(
            "plans",
            sa.Column(
                f"{name}_count", sa.Integer(), nullable=False, server_default="0"
            ),
        )
    op.create_index(op.f("ix_plans_run_id"), "plans", ["run_id"], unique=False)
    op.create_index(
        "ix_audit_log_target",
        "audit_log",
        ["action", "store", "target"],
        unique=False,
    )
    op.create_table(
        "plan_resources",
        sa.Column("store", sa.String(length=128), nullable=False),
        sa.Column("plan_id", sa.String(length=255), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("deployment", sa.String(length=255), nullable=False),
        sa.Column("address", sa.String(length=1024), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.PrimaryKeyConstraint("store", "plan_id", "position"),
    )
    if not context.is_offline_mode():
        _backfill()


def _backfill() -> None:
    bind = op.get_bind()
    plans = sa.table(
        "plans",
        sa.column("store", sa.String),
        sa.column("plan_id", sa.String),
        sa.column("deployment", sa.String),
        sa.column("status", sa.String),
        sa.column("body", sa.JSON),
        sa.column("run_id", sa.String),
        sa.column("storage", sa.String),
        sa.column("destroy", sa.Boolean),
        sa.column("expires_at", Timestamp),
        sa.column("base_serial", sa.BigInteger),
        *(sa.column(f"{name}_count", sa.Integer) for name in COUNTS + ("resource",)),
    )
    resources = sa.table(
        "plan_resources",
        sa.column("store", sa.String),
        sa.column("plan_id", sa.String),
        sa.column("position", sa.Integer),
        sa.column("deployment", sa.String),
        sa.column("address", sa.String),
        sa.column("action", sa.String),
    )
    for store, plan_id, deployment, status, body in _batches(bind, plans):
        changes = body.get("changes") or {}
        changed = changes.get("resources") or []
        expires_at = body.get("expires_at")
        bind.execute(
            plans.update()
            .where(plans.c.store == store, plans.c.plan_id == plan_id)
            .values(
                run_id=body.get("run_id"),
                storage=body.get("storage", "backend"),
                destroy=bool(body.get("destroy", False)),
                expires_at=datetime.fromisoformat(expires_at) if expires_at else None,
                base_serial=body.get("base_serial"),
                resource_count=len(changed),
                **{f"{name}_count": changes.get(name, 0) for name in COUNTS},
            )
        )
        if status != "pending" or body.get("storage") == "preview" or not changed:
            continue
        bind.execute(
            resources.insert(),
            [
                {
                    "store": store,
                    "plan_id": plan_id,
                    "position": position,
                    "deployment": deployment,
                    "address": rc.get("address", "")[:1024],
                    "action": _action(rc.get("actions") or [], rc.get("importing")),
                }
                for position, rc in enumerate(changed)
            ],
        )


def _batches(bind, plans, size=BATCH):
    """Every plan's key, status and body, a batch at a time."""
    columns = (
        plans.c.store,
        plans.c.plan_id,
        plans.c.deployment,
        plans.c.status,
        plans.c.body,
    )
    after = None
    while True:
        query = sa.select(*columns).order_by(plans.c.store, plans.c.plan_id).limit(size)
        if after is not None:
            query = query.where(sa.tuple_(plans.c.store, plans.c.plan_id) > after)
        rows = bind.execute(query).all()
        yield from rows
        if len(rows) < size:
            return
        after = (rows[-1][0], rows[-1][1])


def downgrade() -> None:
    op.drop_table("plan_resources")
    op.drop_index("ix_audit_log_target", table_name="audit_log")
    op.drop_index(op.f("ix_plans_run_id"), table_name="plans")
    with op.batch_alter_table("plans") as batch:
        for name in ("resource",) + tuple(reversed(COUNTS)):
            batch.drop_column(f"{name}_count")
        for name in ("base_serial", "expires_at", "destroy", "storage", "run_id"):
            batch.drop_column(name)
