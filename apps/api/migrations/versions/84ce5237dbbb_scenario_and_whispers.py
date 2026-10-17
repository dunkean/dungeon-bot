"""Private campaign scenarios, session progress and direct GM messages."""
import sqlalchemy as sa
from alembic import op

revision = "84ce5237dbbb"
down_revision = "73bd4126caaa"
branch_labels = None
depends_on = None


def entity():
    return [sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False)]


def fk(name, table):
    return sa.Column(name, sa.Uuid(as_uuid=False), sa.ForeignKey(table + ".id", ondelete="CASCADE"), nullable=False)


def upgrade():
    op.create_table("scenarios", *entity(), fk("campaign_id", "campaigns"), sa.Column("title", sa.String(160), nullable=False))
    op.create_index("ix_scenarios_campaign_id", "scenarios", ["campaign_id"])
    op.create_table("scenario_documents", *entity(), fk("scenario_id", "scenarios"),
        sa.Column("filename", sa.String(200), nullable=False), sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False), sa.Column("revision", sa.String(64), nullable=False),
        sa.Column("index_json", sa.JSON(), nullable=False))
    op.create_index("ix_scenario_documents_scenario_id", "scenario_documents", ["scenario_id"])
    op.create_table("session_scenarios",
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("scenario_id", sa.Uuid(as_uuid=False), sa.ForeignKey("scenarios.id", ondelete="SET NULL")),
        sa.Column("current_scene_id", sa.String(120)),
        sa.Column("completed_json", sa.JSON(), nullable=False), sa.Column("version", sa.Integer(), nullable=False))
    op.create_index("ix_session_scenarios_scenario_id", "session_scenarios", ["scenario_id"])
    op.create_table("private_messages", *entity(), fk("session_id", "sessions"), fk("sender_person_id", "persons"),
        fk("recipient_person_id", "persons"), sa.Column("body", sa.Text(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True)), sa.Column("client_id", sa.String(36), nullable=False),
        sa.UniqueConstraint("session_id", "sender_person_id", "client_id"))
    for column in ["session_id", "sender_person_id", "recipient_person_id"]:
        op.create_index("ix_private_messages_" + column, "private_messages", [column])
    op.create_index("ix_private_messages_session_created", "private_messages", ["session_id", "created_at"])


def downgrade():
    for table in ["private_messages", "session_scenarios", "scenario_documents", "scenarios"]:
        op.drop_table(table)
