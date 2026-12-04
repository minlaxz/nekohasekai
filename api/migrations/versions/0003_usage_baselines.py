"""Per-user upload and download totals at the last usage reset."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "usage_baselines",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("uplink", sa.Integer(), nullable=False),
        sa.Column("downlink", sa.Integer(), nullable=False),
        sa.Column("cached_uplink", sa.Integer(), nullable=False),
        sa.Column("cached_downlink", sa.Integer(), nullable=False),
        sa.Column("checkpoint", sa.String(), nullable=True),
        sa.Column("boot_offset", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("usage_baselines")
