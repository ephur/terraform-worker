"""keep each saved plan's JSON for full plan views

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

from tfworker_console.sqltypes import Blob, Timestamp

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plan_json",
        sa.Column("store", sa.String(length=128), nullable=False),
        sa.Column("plan_id", sa.String(length=255), nullable=False),
        sa.Column("deployment", sa.String(length=255), nullable=False),
        sa.Column("definition", sa.String(length=255), nullable=False),
        sa.Column("written_at", Timestamp(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("unpacked", sa.BigInteger(), nullable=True),
        sa.Column("body", Blob(), nullable=True),
        sa.PrimaryKeyConstraint("store", "plan_id"),
    )
    op.create_index(
        op.f("ix_plan_json_written_at"), "plan_json", ["written_at"], unique=False
    )
    op.create_index(
        "ix_plan_json_lookup", "plan_json", ["store", "deployment", "definition"]
    )


def downgrade() -> None:
    op.drop_index("ix_plan_json_lookup", table_name="plan_json")
    op.drop_index(op.f("ix_plan_json_written_at"), table_name="plan_json")
    op.drop_table("plan_json")
