"""Identify retries of the same task draft."""

from alembic import op
import sqlalchemy as sa

revision = "bc772ec83daf"
down_revision = "992347daaf5c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("creation_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint("uq_tasks_creation_id", "tasks", ["creation_id"])


def downgrade() -> None:
    op.drop_constraint("uq_tasks_creation_id", "tasks", type_="unique")
    op.drop_column("tasks", "creation_id")
