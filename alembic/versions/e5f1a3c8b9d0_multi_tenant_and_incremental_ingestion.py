"""Add multi-tenant isolation columns and incremental ingestion tables.

Revision ID: e5f1a3c8b9d0
Revises: d4e9b2f7a6c1
Create Date: 2026-12-11 21:00:00.000000

"""

from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e5f1a3c8b9d0"
down_revision: Union[str, Sequence[str], None] = "d4e9b2f7a6c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create tenants, memory_units, ingestion_jobs and add tenant_id to existing tables."""
    tenants_table = op.create_table(
        "tenants",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="America/Los_Angeles"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)

    op.bulk_insert(
        tenants_table,
        [
            {
                "id": "default",
                "slug": "default",
                "name": "Default Workspace",
                "timezone": "America/Los_Angeles",
                "created_at": datetime.now(timezone.utc),
            }
        ],
    )

    for table_name in ("users", "action_proposals", "audit_log"):
        with op.batch_alter_table(table_name, schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "tenant_id",
                    sa.String(length=64),
                    nullable=False,
                    server_default="default",
                )
            )
            batch_op.create_index(batch_op.f(f"ix_{table_name}_tenant_id"), ["tenant_id"], unique=False)

    op.create_table(
        "memory_units",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("unit_id", sa.String(length=128), nullable=False),
        sa.Column("record_id", sa.String(length=128), nullable=False),
        sa.Column("source_type", sa.String(length=64), nullable=False),
        sa.Column("speaker", sa.String(length=255), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "unit_id", name="uq_memory_units_tenant_unit"),
    )
    op.create_index("ix_memory_units_tenant_id", "memory_units", ["tenant_id"], unique=False)
    op.create_index("ix_memory_units_unit_id", "memory_units", ["unit_id"], unique=False)
    op.create_index("ix_memory_units_record_id", "memory_units", ["record_id"], unique=False)
    op.create_index("ix_memory_units_content_hash", "memory_units", ["content_hash"], unique=False)
    op.create_index("ix_memory_units_event_time", "memory_units", ["event_time"], unique=False)

    op.create_table(
        "ingestion_jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("inserted_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("deleted_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ingestion_jobs_tenant_id", "ingestion_jobs", ["tenant_id"], unique=False)


def downgrade() -> None:
    """Drop incremental ingestion tables and tenant_id columns."""
    op.drop_index("ix_ingestion_jobs_tenant_id", table_name="ingestion_jobs")
    op.drop_table("ingestion_jobs")

    op.drop_index("ix_memory_units_event_time", table_name="memory_units")
    op.drop_index("ix_memory_units_content_hash", table_name="memory_units")
    op.drop_index("ix_memory_units_record_id", table_name="memory_units")
    op.drop_index("ix_memory_units_unit_id", table_name="memory_units")
    op.drop_index("ix_memory_units_tenant_id", table_name="memory_units")
    op.drop_table("memory_units")

    for table_name in ("audit_log", "action_proposals", "users"):
        with op.batch_alter_table(table_name, schema=None) as batch_op:
            batch_op.drop_index(batch_op.f(f"ix_{table_name}_tenant_id"))
            batch_op.drop_column("tenant_id")

    op.drop_index("ix_tenants_slug", table_name="tenants")
    op.drop_table("tenants")
