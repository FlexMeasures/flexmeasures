"""Store asset audit log events of any length, so that changes to attributes are logged in full

Revision ID: 37d63761afbe
Revises: e872b1143fef
Create Date: 2026-12-19 22:00:00.000000

Each change to an asset's or sensor's attributes is logged per namespace (top-level key, such as `s2`),
with its full old and new value, which may well exceed the 500 characters the column held so far.
Downgrading cuts longer events to 500 characters.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "37d63761afbe"
down_revision = "e872b1143fef"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("asset_audit_log", schema=None) as batch_op:
        batch_op.alter_column(
            "event",
            existing_type=sa.String(length=500),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade():
    with op.batch_alter_table("asset_audit_log", schema=None) as batch_op:
        batch_op.alter_column(
            "event",
            existing_type=sa.Text(),
            type_=sa.String(length=500),
            existing_nullable=True,
            postgresql_using="left(event, 500)",
        )
