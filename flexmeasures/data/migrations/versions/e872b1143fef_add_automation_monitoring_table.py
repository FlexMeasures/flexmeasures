"""Let users choose which organisations' automation failures they are emailed about

Revision ID: e872b1143fef
Revises: 38c7e373d3b4
Create Date: 2026-12-14 10:00:00.000000

`flexmeasures monitor automations` emails a digest of failed automation runs to each user
subscribed to the organisation that owns the asset, instead of the former `--notify-users` flag,
which notified every account admin and consultant.
The new `automation_monitoring` table stores only explicit choices: a row says whether the user
subscribed to that account or not. Without a row, the role decides at send time — account admins
are subscribed to their own account and consultants to each client account of theirs —
so users who get the role later are covered without any backfill.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "e872b1143fef"
down_revision = "38c7e373d3b4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "automation_monitoring",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("subscribed", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["fm_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["account.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "account_id", name="automation_monitoring_user_id_account_id_key"
        ),
    )
    op.create_index(
        "automation_monitoring_user_id_idx", "automation_monitoring", ["user_id"]
    )
    op.create_index(
        "automation_monitoring_account_id_idx", "automation_monitoring", ["account_id"]
    )


def downgrade():
    op.drop_index(
        "automation_monitoring_account_id_idx", table_name="automation_monitoring"
    )
    op.drop_index(
        "automation_monitoring_user_id_idx", table_name="automation_monitoring"
    )
    op.drop_table("automation_monitoring")
