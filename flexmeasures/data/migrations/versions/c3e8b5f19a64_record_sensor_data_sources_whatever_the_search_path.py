"""let the trigger on timed_belief find its table whatever the search path is

The function behind the trigger named sensor_data_source without its schema.
pg_restore works with an empty search path, so there the function did not find the table,
and restoring a dump brought back everything except the beliefs.

This only replaces the function, and the trigger keeps calling it by the same name,
so it touches no rows and takes no lock on timed_belief.

Revision ID: c3e8b5f19a64
Revises: a4d7c2e91b58
Create Date: 2026-12-30

"""

from alembic import op
import sqlalchemy as sa

from flexmeasures.data.models.time_series import RECORD_SENSOR_DATA_SOURCES_FUNCTION

# revision identifiers, used by Alembic.
revision = "c3e8b5f19a64"
down_revision = "a4d7c2e91b58"
branch_labels = None
depends_on = None


PREVIOUS_FUNCTION = """
CREATE OR REPLACE FUNCTION record_sensor_data_sources() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO sensor_data_source (sensor_id, source_id)
    SELECT DISTINCT sensor_id, source_id FROM inserted_beliefs
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$
"""


def upgrade():
    op.execute(sa.text(RECORD_SENSOR_DATA_SOURCES_FUNCTION))


def downgrade():
    op.execute(sa.text(PREVIOUS_FUNCTION))
