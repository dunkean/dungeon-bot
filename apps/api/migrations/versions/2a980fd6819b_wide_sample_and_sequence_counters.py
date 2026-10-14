"""Use PostgreSQL bigint for protocol sample positions and durable ledger counters.

Revision ID: 2a980fd6819b
Revises: 0f1cd061d08a
"""

import sqlalchemy as sa
from alembic import op

revision = "2a980fd6819b"
down_revision = "0f1cd061d08a"
branch_labels = None
depends_on = None

COLUMNS = {
    "sessions": ["event_seq"],
    "session_events": ["seq"],
    "session_exports": ["snapshot_seq"],
    "utterance_sources": ["source_start_sample", "source_end_sample"],
    "retained_audio": ["start_sample", "end_sample"],
}


def upgrade():
    # SQLite INTEGER already stores signed 64-bit values. Avoid rebuilding parent
    # tables with active FKs just to change an equivalent affinity declaration.
    if op.get_bind().dialect.name == "postgresql":
        for table, columns in COLUMNS.items():
            for column in columns:
                op.alter_column(table, column, existing_type=sa.Integer(), type_=sa.BigInteger())


def downgrade():
    # PostgreSQL refuses this downgrade if existing values no longer fit int32.
    if op.get_bind().dialect.name == "postgresql":
        for table, columns in reversed(list(COLUMNS.items())):
            for column in columns:
                op.alter_column(table, column, existing_type=sa.BigInteger(), type_=sa.Integer())
