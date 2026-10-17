"""Selected system snapshot and durable, independent knowledge agents."""
import sqlalchemy as sa
from alembic import op

revision = "62ac3015bfff"
down_revision = "51ab2904aeee"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sessions", sa.Column("knowledge_base_id", sa.String(100)))
    op.add_column("sessions", sa.Column("knowledge_revision", sa.String(100)))
    op.create_table("knowledge_jobs",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("utterance_id", sa.Uuid(as_uuid=False), sa.ForeignKey("utterances.id", ondelete="CASCADE")),
        sa.Column("person_id", sa.Uuid(as_uuid=False), sa.ForeignKey("persons.id", ondelete="CASCADE")),
        sa.Column("auth_session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("auth_sessions.id", ondelete="SET NULL")),
        sa.Column("dedupe_key", sa.String(64), unique=True, nullable=False),
        sa.Column("base_id", sa.String(100), nullable=False), sa.Column("base_revision", sa.String(100), nullable=False),
        sa.Column("agent", sa.String(20), nullable=False), sa.Column("question", sa.Text, nullable=False),
        sa.Column("source_hash", sa.String(64), nullable=False), sa.Column("source_revision", sa.Integer),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)), sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("result_json", sa.JSON), sa.Column("failure", sa.String(100)),
    )
    for column in ("session_id", "utterance_id", "person_id", "auth_session_id"):
        op.create_index("ix_knowledge_jobs_" + column, "knowledge_jobs", [column])
    op.create_index("ix_knowledge_jobs_status_available", "knowledge_jobs", ["status", "available_at"])


def downgrade():
    op.drop_table("knowledge_jobs")
    op.drop_column("sessions", "knowledge_revision")
    op.drop_column("sessions", "knowledge_base_id")
