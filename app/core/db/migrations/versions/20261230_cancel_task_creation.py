"""Remember cancelled drafts so late saves cannot commit."""

from alembic import op
import sqlalchemy as sa

revision = "52ea37873a10"
down_revision = "bc772ec83daf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cancelled_task_creations",
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.telegram_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("creation_id", sa.Uuid(), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("cancelled_task_creations")
