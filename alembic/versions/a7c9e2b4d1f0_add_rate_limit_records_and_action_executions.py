"""add rate_limit_records and action_executions tables

Revision ID: a7c9e2b4d1f0
Revises: 5feeadf15e2f
Create Date: 2026-12-02 23:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a7c9e2b4d1f0"
down_revision: Union[str, Sequence[str], None] = "5feeadf15e2f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create rate_limit_records and action_executions tables."""
    op.create_table(
        "rate_limit_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("client_ip", sa.String(length=45), nullable=False),
        sa.Column("timestamp", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("rate_limit_records", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_rate_limit_records_client_ip"),
            ["client_ip"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_rate_limit_records_timestamp"),
            ["timestamp"],
            unique=False,
        )

    op.create_table(
        "action_executions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("proposal_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["action_proposals.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("action_executions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_action_executions_idempotency_key"),
            ["idempotency_key"],
            unique=True,
        )
        batch_op.create_index(
            batch_op.f("ix_action_executions_proposal_id"),
            ["proposal_id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop action_executions and rate_limit_records tables."""
    with op.batch_alter_table("action_executions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_action_executions_proposal_id"))
        batch_op.drop_index(batch_op.f("ix_action_executions_idempotency_key"))

    op.drop_table("action_executions")

    with op.batch_alter_table("rate_limit_records", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_rate_limit_records_timestamp"))
        batch_op.drop_index(batch_op.f("ix_rate_limit_records_client_ip"))

    op.drop_table("rate_limit_records")
