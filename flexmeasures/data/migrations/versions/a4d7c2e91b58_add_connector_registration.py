"""add connector registration

Revision ID: a4d7c2e91b58
Revises: e872b1143fef
Create Date: 2026-12-25 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "a4d7c2e91b58"
down_revision = "e872b1143fef"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "connector_registration",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("installation_lookup", sa.String(length=16), nullable=True),
        sa.Column("installation_key", sa.String(length=64), nullable=True),
        sa.Column("installation_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column("pairing_challenge", sa.String(length=64), nullable=True),
        sa.Column(
            "pairing_challenge_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("access_token_hash", sa.String(length=64), nullable=True),
        sa.Column("access_token_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_token_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "pending_token_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("connection_token_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "connection_token_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("connector_kind", sa.String(length=40), nullable=True),
        sa.Column("connector_version", sa.String(length=40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_session_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('awaiting_installation', 'paired', 'revoked')",
            name=op.f("connector_registration_status_ck"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["account.id"],
            name=op.f("connector_registration_account_id_account_fkey"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"],
            ["generic_asset.id"],
            name=op.f("connector_registration_asset_id_generic_asset_fkey"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["fm_user.id"],
            name=op.f("connector_registration_user_id_fm_user_fkey"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("connector_registration_pkey")),
        sa.UniqueConstraint(
            "installation_lookup",
            name=op.f("connector_registration_installation_lookup_key"),
        ),
        sa.UniqueConstraint(
            "access_token_hash",
            name=op.f("connector_registration_access_token_hash_key"),
        ),
        sa.UniqueConstraint(
            "pending_token_hash",
            name=op.f("connector_registration_pending_token_hash_key"),
        ),
        sa.UniqueConstraint(
            "connection_token_hash",
            name=op.f("connector_registration_connection_token_hash_key"),
        ),
    )

    op.create_index(
        op.f("connector_registration_asset_id_idx"),
        "connector_registration",
        ["asset_id"],
    )


def downgrade():
    op.drop_index(
        op.f("connector_registration_asset_id_idx"),
        table_name="connector_registration",
    )
    op.drop_table("connector_registration")
