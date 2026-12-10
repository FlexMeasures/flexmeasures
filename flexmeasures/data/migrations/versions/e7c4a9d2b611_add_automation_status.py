"""add a status to automations, saying whether their runs can start

Existing automations start out with status "unknown",
as working out their status needs the application and its plugins, which a migration does not load.
Their next run, or the next change to what they depend on, sets it.

Revision ID: e7c4a9d2b611
Revises: d5b8f3a1c962
Create Date: 2026-12-01 10:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "e7c4a9d2b611"
down_revision = "d5b8f3a1c962"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("automation", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="unknown",
            )
        )
        batch_op.add_column(
            sa.Column("status_reason", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(sa.Column("status_message", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade():
    with op.batch_alter_table("automation", schema=None) as batch_op:
        batch_op.drop_column("status_changed_at")
        batch_op.drop_column("status_message")
        batch_op.drop_column("status_reason")
        batch_op.drop_column("status")
