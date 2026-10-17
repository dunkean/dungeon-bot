"""Independent player and compute capabilities alongside existing GM permissions."""
import sqlalchemy as sa
from alembic import op

revision = "73bd4126caaa"
down_revision = "62ac3015bfff"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("session_participants", sa.Column("is_player", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("session_participants", sa.Column("is_compute_provider", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute(sa.text("UPDATE session_participants SET is_player = false WHERE role IN ('owner', 'co_gm', 'moderator')"))


def downgrade():
    op.drop_column("session_participants", "is_compute_provider")
    op.drop_column("session_participants", "is_player")
