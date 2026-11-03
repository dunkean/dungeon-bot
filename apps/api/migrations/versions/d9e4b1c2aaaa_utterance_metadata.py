"""Keep the table pipeline's alternatives, speaker candidates and curation outcome on the projection."""
import sqlalchemy as sa
from alembic import op

revision = "d9e4b1c2aaaa"
down_revision = "c8a2967bffff"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("utterances", sa.Column("metadata_json", sa.JSON(), nullable=False, server_default="{}"))


def downgrade():
    op.drop_column("utterances", "metadata_json")
