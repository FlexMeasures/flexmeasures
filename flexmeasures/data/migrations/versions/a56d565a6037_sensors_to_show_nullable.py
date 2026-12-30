"""let sensors_to_show be NULL, to tell graphs that were never chosen from no graphs

A NULL sensors_to_show means no graphs were chosen for the asset, so graphs are suggested for it,
while an empty list means no graphs.
Until now, an empty list was the default, and meant that graphs were suggested,
so every empty list becomes NULL, and keeps its suggested graphs
(as does a JSON null, which an ORM could store, and which also meant suggested graphs).
The downgrade turns NULL (and a JSON null) back into an empty list.

Revision ID: a56d565a6037
Revises: d5b8f3a1c962
Create Date: 2026-12-02 15:35:18.000000

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "a56d565a6037"
down_revision = "d5b8f3a1c962"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("generic_asset", schema=None) as batch_op:
        batch_op.alter_column(
            "sensors_to_show",
            existing_type=postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            server_default=None,
        )
    op.execute(
        "UPDATE generic_asset SET sensors_to_show = NULL "
        "WHERE sensors_to_show = '[]'::jsonb OR sensors_to_show = 'null'::jsonb"
    )


def downgrade():
    op.execute(
        "UPDATE generic_asset SET sensors_to_show = '[]'::jsonb "
        "WHERE sensors_to_show IS NULL OR sensors_to_show = 'null'::jsonb"
    )
    with op.batch_alter_table("generic_asset", schema=None) as batch_op:
        batch_op.alter_column(
            "sensors_to_show",
            existing_type=postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::json"),
        )
