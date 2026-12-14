"""record resource moves on plans

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "plans",
        sa.Column("move_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "plan_resources",
        sa.Column("moved_from", sa.String(length=1024), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("plan_resources") as batch:
        batch.drop_column("moved_from")
    with op.batch_alter_table("plans") as batch:
        batch.drop_column("move_count")
