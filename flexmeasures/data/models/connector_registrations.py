"""Connector registrations: connector daemons which paired with FlexMeasures by an installation code, and check in."""

from __future__ import annotations

from sqlalchemy import false

from flexmeasures.data import db
from flexmeasures.utils.connector_admin import slugify

CONNECTOR_REGISTRATION_STATUSES = ("awaiting_installation", "paired", "revoked")


class ConnectorRegistration(db.Model):
    """A connector daemon (such as an S2 Connect CEM) which pairs the devices of an asset, and which an admin of its organisation registered.

    The admin creates the registration and hands its one-time installation code to whoever installs the connector.
    The connector proves it knows the code in a challenge-response, so the code itself never travels,
    and receives an access token in return, which it renews at the start of every session.
    From then on, the connector checks in with FlexMeasures every few seconds, and FlexMeasures' admin requests travel with these check-ins.
    This way FlexMeasures is always the server, and a connector behind a home router needs no open port.

    Secrets are kept as SHA-256 digests only, apart from the installation key,
    which the challenge-response needs as an HMAC key; it is deleted once used, refused or expired.
    """

    __tablename__ = "connector_registration"
    __table_args__ = (
        db.CheckConstraint(
            f"status IN {CONNECTOR_REGISTRATION_STATUSES}",
            name="status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    account_id = db.Column(
        db.Integer, db.ForeignKey("account.id", ondelete="CASCADE"), nullable=False
    )
    account = db.relationship("Account", foreign_keys=[account_id])
    # The asset whose devices the connector pairs, on whose Connectors page it shows.
    # A connector whose asset is deleted is left to platform admins, who can still revoke it.
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("generic_asset.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    asset = db.relationship("GenericAsset", foreign_keys=[asset_id])
    # The user the connector acts as towards FlexMeasures, created on pairing as a member of the organisation.
    user_id = db.Column(
        db.Integer, db.ForeignKey("fm_user.id", ondelete="SET NULL"), nullable=True
    )
    user = db.relationship("User", foreign_keys=[user_id])
    status = db.Column(db.String(24), nullable=False, default="awaiting_installation")

    # The installation code is "<lookup>-<secret>": the lookup identifies the registration and may travel, the secret never does.
    installation_lookup = db.Column(db.String(16), nullable=True, unique=True)
    # The HMAC key derived from the code's secret, see flexmeasures.data.services.connector_pairing.installation_key.
    installation_key = db.Column(db.String(64), nullable=True)
    installation_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    # The challenge FlexMeasures sent in a pairing attempt, which the connector must answer before it expires.
    pairing_challenge = db.Column(db.String(64), nullable=True)
    pairing_challenge_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)

    access_token_hash = db.Column(db.String(64), nullable=True, unique=True)
    # When the connector last used its access token (or got a new one), from which it expires after FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE; precise to a minute.
    access_token_used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # A renewed access token, which replaces the current one only once the connector confirms it has stored it.
    pending_token_hash = db.Column(db.String(64), nullable=True, unique=True)
    pending_token_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # What the connector said about itself when it paired, such as {"kind": "s2connect", "version": "0.10.0"}.
    connector_kind = db.Column(db.String(40), nullable=True)
    connector_version = db.Column(db.String(40), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    paired_at = db.Column(db.DateTime(timezone=True), nullable=True)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Whether a device which the connector announces gets its asset right away, rather than once an admin approves it, see flexmeasures.data.services.announced_devices.
    approves_devices_automatically = db.Column(
        db.Boolean, nullable=False, default=False, server_default=false()
    )
    # When a device of the connector was last approved or rejected, which the connector hears at every check-in.
    devices_decided_at = db.Column(db.DateTime(timezone=True), nullable=True)

    @property
    def slug(self) -> str:
        """The connector's part in the address of its page.

        It holds the ID, as names are unique within an organisation only,
        after two dashes, which the slug of a connector in ``FLEXMEASURES_CONNECTORS`` never has.
        """
        return f"{slugify(self.name)}--{self.id}"

    def __repr__(self) -> str:
        return f"<ConnectorRegistration {self.id}: {self.name!r} ({self.status})>"
