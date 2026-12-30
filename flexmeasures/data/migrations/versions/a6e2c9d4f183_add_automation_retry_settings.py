"""Let an automation choose how its failed dispatches and failed jobs are retried

Revision ID: a6e2c9d4f183
Revises: a56d565a6037
Create Date: 2026-12-03 12:00:00.000000

An automation gets four optional retry settings.
``max_dispatch_attempts`` and ``dispatch_retry_delay`` are null for every existing automation, which keeps the dispatch retries as they were.
``max_job_retries`` is 0 for every existing automation, so its failed jobs are not retried, as before.
Each job of a run records how often it was retried, and when it is next retried, while it is.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "a6e2c9d4f183"
down_revision = "a56d565a6037"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "automation", sa.Column("max_dispatch_attempts", sa.Integer(), nullable=True)
    )
    op.add_column(
        "automation", sa.Column("dispatch_retry_delay", sa.Interval(), nullable=True)
    )
    op.add_column(
        "automation",
        sa.Column(
            "max_job_retries", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "automation", sa.Column("job_retry_delay", sa.Interval(), nullable=True)
    )
    op.create_check_constraint(
        "automation_max_dispatch_attempts_ck",
        "automation",
        "max_dispatch_attempts IS NULL OR max_dispatch_attempts >= 1",
    )
    op.create_check_constraint(
        "automation_max_job_retries_ck", "automation", "max_job_retries >= 0"
    )
    op.add_column(
        "automation_run_job",
        sa.Column(
            "retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "automation_run_job",
        sa.Column("retry_due_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("automation_run_job", "retry_due_at")
    op.drop_column("automation_run_job", "retry_count")
    op.drop_constraint("automation_max_job_retries_ck", "automation", type_="check")
    op.drop_constraint(
        "automation_max_dispatch_attempts_ck", "automation", type_="check"
    )
    op.drop_column("automation", "job_retry_delay")
    op.drop_column("automation", "max_job_retries")
    op.drop_column("automation", "dispatch_retry_delay")
    op.drop_column("automation", "max_dispatch_attempts")
