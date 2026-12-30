"""Let hosts send notifications to the users who subscribed to their type

Revision ID: c7e15b9a3d42
Revises: a4d7c2e91b58
Create Date: 2026-12-30 12:00:00.000000

Adds the two notification types to start with: downtime and new releases.
The table with subscriptions stores only explicit choices: a row says whether the user subscribed to that type or not.
Without a row, the role decides at send time: account admins are subscribed to every type, other users to none.
So account admins are subscribed right away, as is anyone who gets the role later, without any backfill.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c7e15b9a3d42"
down_revision = "a4d7c2e91b58"
branch_labels = None
depends_on = None


def upgrade():
    notification_type = op.create_table(
        "system_notification_type",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("system_notification_type_pkey")),
        sa.UniqueConstraint("name", name=op.f("system_notification_type_name_key")),
    )
    op.bulk_insert(
        notification_type,
        [
            {
                "name": "Downtime",
                "description": "Planned maintenance and outages, during which the platform may not be available.",
            },
            {
                "name": "New releases",
                "description": "Upgrades of the platform to a new version, and what changes with them.",
            },
        ],
    )
    op.create_table(
        "users_system_notification_types",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("notification_type_id", sa.Integer(), nullable=False),
        sa.Column("subscribed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["fm_user.id"],
            name=op.f("users_system_notification_types_user_id_fm_user_fkey"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["notification_type_id"],
            ["system_notification_type.id"],
            name=op.f("users_system_notification_types_type_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "notification_type_id",
            name=op.f("users_system_notification_types_pkey"),
        ),
    )
    op.create_index(
        op.f("users_system_notification_types_notification_type_id_idx"),
        "users_system_notification_types",
        ["notification_type_id"],
    )
    op.create_table(
        "system_notification",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("type_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sending_user_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["type_id"],
            ["system_notification_type.id"],
            name=op.f("system_notification_type_id_system_notification_type_fkey"),
        ),
        sa.ForeignKeyConstraint(
            ["sending_user_id"],
            ["fm_user.id"],
            name=op.f("system_notification_sending_user_id_fm_user_fkey"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("system_notification_pkey")),
    )


def downgrade():
    op.drop_table("system_notification")
    op.drop_index(
        op.f("users_system_notification_types_notification_type_id_idx"),
        table_name="users_system_notification_types",
    )
    op.drop_table("users_system_notification_types")
    op.drop_table("system_notification_type")
