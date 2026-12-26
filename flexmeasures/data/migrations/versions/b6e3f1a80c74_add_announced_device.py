"""add announced device

Revision ID: b6e3f1a80c74
Revises: a4d7c2e91b58
Create Date: 2026-12-26 22:00:00.000000

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "b6e3f1a80c74"
down_revision = "a4d7c2e91b58"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "announced_device",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("registration_id", sa.Integer(), nullable=False),
        sa.Column("protocol", sa.String(length=40), nullable=False),
        sa.Column("identifier", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column("template", postgresql.JSONB(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("asset_id", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name=op.f("announced_device_status_ck"),
        ),
        sa.ForeignKeyConstraint(
            ["registration_id"],
            ["connector_registration.id"],
            name=op.f("announced_device_registration_id_connector_registration_fkey"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"],
            ["generic_asset.id"],
            name=op.f("announced_device_asset_id_generic_asset_fkey"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("announced_device_pkey")),
        sa.UniqueConstraint(
            "registration_id",
            "protocol",
            "identifier",
            name=op.f("announced_device_registration_id_protocol_identifier_key"),
        ),
    )
    op.create_index(
        op.f("announced_device_asset_id_idx"), "announced_device", ["asset_id"]
    )
    op.add_column(
        "connector_registration",
        sa.Column(
            "approves_devices_automatically",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "connector_registration",
        sa.Column("devices_decided_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("connector_registration", "devices_decided_at")
    op.drop_column("connector_registration", "approves_devices_automatically")
    op.drop_index(op.f("announced_device_asset_id_idx"), table_name="announced_device")
    op.drop_table("announced_device")
