"""Stable User record references and names that may have surviving tunnels."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite needs a table rebuild for a per-row expression default.
    with op.batch_alter_table("users", recreate="always") as batch:
        batch.add_column(sa.Column("identity_ref", sa.String(), nullable=False,
                                   server_default=sa.text("(lower(hex(randomblob(16))))")))
    op.create_table(
        "ambiguous_names",
        sa.Column("name", sa.String(), primary_key=True),
        sa.Column("boot_offset", sa.Integer(), nullable=False),
        sa.Column("revision", sa.String(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("ambiguous_names")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("identity_ref")
