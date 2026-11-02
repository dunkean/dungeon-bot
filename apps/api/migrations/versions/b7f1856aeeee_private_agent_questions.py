"""Keep private player questions outside the shared journal."""
import sqlalchemy as sa
from alembic import op

revision = "b7f1856aeeee"
down_revision = "a6e07459fddd"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("knowledge_jobs", sa.Column("visibility", sa.String(16), nullable=False,
                                             server_default="table"))


def downgrade():
    op.drop_column("knowledge_jobs", "visibility")
