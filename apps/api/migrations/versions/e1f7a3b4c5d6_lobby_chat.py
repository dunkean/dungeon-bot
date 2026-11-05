"""Lobby chat: one message, several recipients (a private_messages row has exactly one)."""
import sqlalchemy as sa
from alembic import op

revision = "e1f7a3b4c5d6"
down_revision = "d9e4b1c2aaaa"
branch_labels = None
depends_on = None


def person(name, nullable):
    return sa.Column(name, sa.Uuid(as_uuid=False), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=nullable)


def upgrade():
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("is_public", sa.Boolean(), nullable=False),
        person("sender_person_id", True),
        sa.Column("sender_name", sa.String(100)),
        person("about_person_id", True),
        sa.Column("client_id", sa.String(36)),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("data_json", sa.JSON(), nullable=False),
        sa.UniqueConstraint("session_id", "seq"),
        sa.UniqueConstraint("session_id", "sender_person_id", "client_id"),
    )
    for column in ["session_id", "sender_person_id", "about_person_id"]:
        op.create_index("ix_chat_messages_" + column, "chat_messages", [column])
    op.create_table(
        "chat_recipients",
        sa.Column("message_id", sa.Uuid(as_uuid=False), sa.ForeignKey("chat_messages.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("person_id", sa.Uuid(as_uuid=False), sa.ForeignKey("persons.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
    )
    op.create_index("ix_chat_recipients_person_id", "chat_recipients", ["person_id"])


def downgrade():
    op.drop_table("chat_recipients")
    op.drop_table("chat_messages")
