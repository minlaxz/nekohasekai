"""Per-user Mesh routing defaults."""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("ts_advertise_routes", sa.String()))
    op.add_column("users", sa.Column("ts_advertise_exit_node", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("ts_accept_routes", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("ts_exit_node", sa.String()))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("ts_advertise_routes")
        batch.drop_column("ts_advertise_exit_node")
        batch.drop_column("ts_accept_routes")
        batch.drop_column("ts_exit_node")
