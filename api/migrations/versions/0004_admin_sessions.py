"""Expiring browser sessions for the admin console."""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_sessions",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("expires", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("admin_sessions")
