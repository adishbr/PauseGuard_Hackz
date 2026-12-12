"""Retain optional evaluation details for payer review."""

from alembic import op
import sqlalchemy as sa

revision = "0008_payment_evaluation"
down_revision = "0007_v5_notification_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("evaluation", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payments", "evaluation")
