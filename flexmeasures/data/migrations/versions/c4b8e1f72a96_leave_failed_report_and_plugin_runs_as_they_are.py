"""Leave the report and plugin runs that failed to be queued as they are

Revision ID: c4b8e1f72a96
Revises: 38c7e373d3b4
Create Date: 2026-12-16 12:00:00.000000

The runs of report automations, and of automations of a plugin's type, are from now on dispatched again after a failed dispatch.
The ones that failed before were given up on after one attempt, and may be weeks old,
while their job may have been queued under an ID that was never recorded.
So count their attempts as used up, or the first runner after the upgrade would dispatch all of them again.
Each attempt that was made is still recorded in ``automation_run_attempt``.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c4b8e1f72a96"
down_revision = "38c7e373d3b4"
branch_labels = None
depends_on = None

# The most dispatch attempts an automation can set, so that no setting revives these runs.
MAX_DISPATCH_ATTEMPTS = 20


def upgrade():
    use_up_dispatch_attempts(op.get_bind())


def use_up_dispatch_attempts(connection):
    """Count the attempts of the unfinished report and plugin runs as used up, except for runs that still wait for their upstream runs."""
    connection.execute(
        sa.text("""
            UPDATE automation_run
            SET attempt_count = :max_attempts
            WHERE automation_type NOT IN ('forecasting', 'scheduling')
              AND trigger = 'schedule'
              AND dispatch_completed_at IS NULL
              AND dispatch_state <> 'waiting'
              AND attempt_count < :max_attempts
            """),
        {"max_attempts": MAX_DISPATCH_ATTEMPTS},
    )


def downgrade():
    """The runs are not dispatched again before this revision either, so there is nothing to restore."""
