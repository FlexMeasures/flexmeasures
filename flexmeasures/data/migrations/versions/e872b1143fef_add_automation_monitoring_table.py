"""Let users subscribe to the automations of an account

Revision ID: e872b1143fef
Revises: 38c7e373d3b4
Create Date: 2026-12-15 10:00:00.000000

`flexmeasures monitor automations` emails a digest of failed automation runs to each user
subscribed (in the new `automation_monitoring` table) to the organisation that owns the asset,
instead of the former `--notify-users` flag, which notified every account admin and consultant.
The table starts out with those same subscriptions, so the behaviour carries over 1:1:
each account admin is subscribed to their own account, and each consultant to all client accounts
of their account (at any depth in the consultancy chain).

Note that under a consultancy cycle the backfill's `path` guard lets the walk return to the root,
so a consultant also gets subscribed to their own organisation, while `Account.get_all_client_accounts()`
stops before the root. The own organisation is subscribable anyway, so the difference is harmless;
it is documented here so nobody "fixes" one side to match the other later.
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

    # Each account admin monitors their own account (this replaces --notify-users 1:1).
    op.execute("""
        INSERT INTO automation_monitoring (user_id, account_id)
        SELECT ru.user_id, u.account_id
        FROM roles_users ru
        JOIN role r ON r.id = ru.role_id AND r.name = 'account-admin'
        JOIN fm_user u ON u.id = ru.user_id
        ON CONFLICT DO NOTHING
        """)
    # Each consultant monitors all client accounts of their own account, at any depth.
    # The path keeps the walk cycle-safe, like Account.get_all_client_accounts.
    op.execute("""
        WITH RECURSIVE clients AS (
            SELECT a.id AS consultancy_id, c.id AS client_id, ARRAY[c.id] AS path
            FROM account a
            JOIN account c ON c.consultancy_account_id = a.id
            WHERE a.id IN (
                SELECT DISTINCT u.account_id
                FROM fm_user u
                JOIN roles_users ru ON ru.user_id = u.id
                JOIN role r ON r.id = ru.role_id AND r.name = 'consultant'
            )
            UNION ALL
            SELECT cl.consultancy_id, c.id, cl.path || c.id
            FROM account c
            JOIN clients cl ON c.consultancy_account_id = cl.client_id
            WHERE c.id <> ALL(cl.path)
        )
        INSERT INTO automation_monitoring (user_id, account_id)
        SELECT u.id, cl.client_id
        FROM clients cl
        JOIN fm_user u ON u.account_id = cl.consultancy_id
        JOIN roles_users ru ON ru.user_id = u.id
        JOIN role r ON r.id = ru.role_id AND r.name = 'consultant'
        ON CONFLICT DO NOTHING
        """)


def downgrade():
    op.drop_index(
        "automation_monitoring_account_id_idx", table_name="automation_monitoring"
    )
    op.drop_index(
        "automation_monitoring_user_id_idx", table_name="automation_monitoring"
    )
    op.drop_table("automation_monitoring")
