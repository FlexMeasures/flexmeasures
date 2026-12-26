"""Announced devices: devices which a connector heard from, and which get an asset once an admin approves them."""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import JSONB

from flexmeasures.data import db

ANNOUNCED_DEVICE_STATUSES = ("pending", "approved", "rejected")


class AnnouncedDevice(db.Model):
    """A device which a paired connector heard from, such as a charge point which sent an OCPP boot notification.

    The connector says what the device is, and proposes the asset and sensors for it, as a template.
    An admin of the organisation then approves the device, which creates that asset, or rejects it.
    Each connector has its own devices, so it cannot claim, or find out about, those of another organisation's connector.
    """

    __tablename__ = "announced_device"
    __table_args__ = (
        db.UniqueConstraint(
            "registration_id",
            "protocol",
            "identifier",
            name="announced_device_registration_id_protocol_identifier_key",
        ),
        db.CheckConstraint(f"status IN {ANNOUNCED_DEVICE_STATUSES}", name="status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    registration_id = db.Column(
        db.Integer,
        db.ForeignKey("connector_registration.id", ondelete="CASCADE"),
        nullable=False,
    )
    registration = db.relationship("ConnectorRegistration")
    # The protocol the device announced itself over, such as "ocpp", "matter" or "eebus".
    protocol = db.Column(db.String(40), nullable=False)
    # The device's identifier within that protocol, such as a charge point ID or an EEBUS SKI.
    identifier = db.Column(db.String(255), nullable=False)
    # What was decided, see current_status.
    status = db.Column(db.String(16), nullable=False, default="pending")
    # What the device said about itself, such as its vendor and model.
    details = db.Column(JSONB, nullable=False, default=dict)
    # The asset and sensors which the connector proposes, see DeviceTemplateSchema.
    template = db.Column(JSONB, nullable=False)
    first_seen_at = db.Column(db.DateTime(timezone=True), nullable=False)
    last_seen_at = db.Column(db.DateTime(timezone=True), nullable=False)
    decided_at = db.Column(db.DateTime(timezone=True), nullable=True)
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("generic_asset.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    asset = db.relationship("GenericAsset", foreign_keys=[asset_id])

    @property
    def current_status(self) -> str:
        """The status, where an approved device whose asset was deleted awaits approval again."""
        if self.status == "approved" and self.asset is None:
            return "pending"
        return self.status

    def __repr__(self) -> str:
        return f"<AnnouncedDevice {self.id}: {self.protocol} {self.identifier!r} ({self.status})>"
