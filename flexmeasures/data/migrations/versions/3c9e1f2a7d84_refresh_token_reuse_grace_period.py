"""Let the previous refresh token be retried once, shortly after a rotation.

Revision ID: 3c9e1f2a7d84
Revises: 815a391a0445
"""

from alembic import op
import sqlalchemy as sa

revision = "3c9e1f2a7d84"
down_revision = "815a391a0445"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "refresh_token_tracker",
        sa.Column("reuse_grace_until", sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column("refresh_token_tracker", "reuse_grace_until")
