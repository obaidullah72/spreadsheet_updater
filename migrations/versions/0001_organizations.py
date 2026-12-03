"""Add organization storage and separate sync metadata."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_organizations"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "spreadsheet_organizations",
        sa.Column("organization_id", sa.String(128), primary_key=True),
        sa.Column("ein", sa.String(9), nullable=False, unique=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.Column("is_demo", sa.Boolean(), nullable=False),
        sa.Column("db_status", sa.String(16), nullable=False),
        sa.Column("db_synced_at", sa.DateTime(timezone=True)),
        sa.Column("db_error", sa.Text()),
        sa.Column("sheet_status", sa.String(16), nullable=False),
        sa.Column("sheet_synced_at", sa.DateTime(timezone=True)),
        sa.Column("sheet_error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    raise RuntimeError("This migration retains organization data. Use a reviewed forward migration.")
