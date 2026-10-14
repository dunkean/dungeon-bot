"""Durable privacy commands and hashed replay tombstones.

Revision ID: 3cb1701ee08f
Revises: 2a980fd6819b
"""
import sqlalchemy as sa
from alembic import op

revision = "3cb1701ee08f"
down_revision = "2a980fd6819b"
branch_labels = None
depends_on = None


def entity_columns():
    return [
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade():
    op.create_table(
        "erasure_tombstones", *entity_columns(),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("target_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("kind", "target_hash"),
    )
    op.create_table(
        "worker_commands", *entity_columns(),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_failure", sa.String(80)),
    )


def downgrade():
    op.drop_table("worker_commands")
    op.drop_table("erasure_tombstones")
