"""Source-bound campaign memory and private GM assistant state."""
import sqlalchemy as sa
from alembic import op

revision = "a6e07459fddd"
down_revision = "95df6348eccc"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("campaign_memories",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("campaign_id", sa.Uuid(as_uuid=False), sa.ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author_person_id", sa.Uuid(as_uuid=False), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_id", sa.String(36), nullable=False),
        sa.Column("title", sa.String(160), nullable=False), sa.Column("body", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False), sa.Column("status", sa.String(16), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("aliases_json", sa.JSON(), nullable=False), sa.Column("sources_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("campaign_id", "author_person_id", "client_id"))
    for key in ("campaign_id", "source_session_id", "author_person_id"):
        op.create_index("ix_campaign_memories_" + key, "campaign_memories", [key])
    op.create_table("memory_recipients",
        sa.Column("memory_id", sa.Uuid(as_uuid=False), sa.ForeignKey("campaign_memories.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("person_id", sa.Uuid(as_uuid=False), sa.ForeignKey("persons.id", ondelete="CASCADE"), primary_key=True))
    op.create_index("ix_memory_recipients_person_id", "memory_recipients", ["person_id"])
    op.create_table("assistant_states",
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("quiet", sa.Boolean(), nullable=False),
        sa.Column("decisions_json", sa.JSON(), nullable=False), sa.Column("discovered_json", sa.JSON(), nullable=False),
        sa.Column("recap_json", sa.JSON()), sa.Column("recap_version", sa.Integer(), nullable=False))


def downgrade():
    for name in ("assistant_states", "memory_recipients", "campaign_memories"):
        op.drop_table(name)
