"""Let the asker choose the fast or the smart cloud model per question."""
import sqlalchemy as sa
from alembic import op

revision = "c8a2967bffff"
down_revision = "b7f1856aeeee"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("knowledge_jobs", sa.Column("model_tier", sa.String(10), nullable=False, server_default="fast"))


def downgrade():
    op.drop_column("knowledge_jobs", "model_tier")
