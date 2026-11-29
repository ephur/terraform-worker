"""index plans by definition within a deployment

Revision ID: 0008
Revises: 0007
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_plans_lookup",
        "plans",
        ["store", "deployment", "definition", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_plans_lookup", table_name="plans")
