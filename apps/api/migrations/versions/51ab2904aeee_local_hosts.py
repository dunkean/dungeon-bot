"""Session-scoped outgoing local compute hosts."""
import sqlalchemy as sa
from alembic import op

revision = "51ab2904aeee"
down_revision = "4df2905c52ab"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "local_hosts",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("auth_session_id", sa.Uuid(as_uuid=False), sa.ForeignKey("auth_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pairing_hash", sa.String(64), unique=True),
        sa.Column("pairing_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("credential_hash", sa.String(64), unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("session_id"),
    )
    op.create_index("ix_local_hosts_session_id", "local_hosts", ["session_id"])
    op.create_index("ix_local_hosts_auth_session_id", "local_hosts", ["auth_session_id"])


def downgrade():
    op.drop_table("local_hosts")
