"""Character sheet and initiative plugin storage."""
import sqlalchemy as sa
from alembic import op

revision = "95df6348eccc"
down_revision = "84ce5237dbbb"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("character_sheets",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("character_id", sa.Uuid(as_uuid=False), sa.ForeignKey("characters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("data_json", sa.JSON(), nullable=False), sa.UniqueConstraint("character_id"))
    op.create_index("ix_character_sheets_character_id", "character_sheets", ["character_id"])
    op.create_table("initiatives",
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("round_number", sa.Integer(), nullable=False),
        sa.Column("active_entry_id", sa.String(36)))
    op.create_table("initiative_entries",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("character_id", sa.Uuid(as_uuid=False), sa.ForeignKey("characters.id", ondelete="SET NULL")),
        sa.Column("name", sa.String(100), nullable=False), sa.Column("initiative", sa.Integer(), nullable=False),
        sa.Column("tie_break", sa.Integer(), nullable=False), sa.Column("hidden", sa.Boolean(), nullable=False))
    for key in ("session_id", "character_id"):
        op.create_index("ix_initiative_entries_" + key, "initiative_entries", [key])


def downgrade():
    for table in ("initiative_entries", "initiatives", "character_sheets"):
        op.drop_table(table)
