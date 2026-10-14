"""Index the current privacy barrier used by streamed transcript exports."""
from alembic import op

revision = "4df2905c52ab"
down_revision = "3cb1701ee08f"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_session_events_kind_seq", "session_events", ["session_id", "type", "seq"])


def downgrade():
    op.drop_index("ix_session_events_kind_seq", table_name="session_events")
