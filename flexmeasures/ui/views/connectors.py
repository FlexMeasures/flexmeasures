"""
Connector pages: manage the connector daemons configured in ``FLEXMEASURES_CONNECTORS`` through their admin API.

The pages are for platform admins. An admin reader can look, only an admin can hand out pairing codes and unpair devices.
Every call to a daemon happens here, server-side, so its admin token never reaches the browser,
and a daemon which cannot be reached shows as unreachable rather than failing the page.
"""

from __future__ import annotations

from flask import current_app, flash, redirect, url_for
from flask_classful import FlaskView, route
from flask_security import login_required, roles_accepted, roles_required
from werkzeug.exceptions import NotFound

from flexmeasures.auth.policy import ADMIN_ROLE, ADMIN_READER_ROLE
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorDeviceNotFound,
    ConnectorUnavailable,
    configured_connectors,
    get_connector,
)

#: Bootstrap badge class per health status.
HEALTH_BADGES = {
    "ok": "text-bg-success",
    "degraded": "text-bg-warning",
    "unreachable": "text-bg-danger",
}

#: Labels per connector kind, as the daemon reports it in the ``connector`` field of its health.
CONNECTOR_KIND_LABELS = {
    "s2connect": "S2 Connect",
    "s2": "S2",
    "ocpp": "OCPP",
    "matter": "Matter",
    "eebus": "EEBUS",
}


def _connector_or_404(slug: str) -> ConnectorConfig:
    connector = get_connector(slug)
    if connector is None:
        raise NotFound(f"No connector '{slug}' is configured.")
    return connector


def _client(connector: ConnectorConfig) -> ConnectorAdminClient:
    return ConnectorAdminClient(connector)


def _status(health: dict | None) -> str:
    if health is None:
        return "unreachable"
    return "degraded" if health.get("status") == "degraded" else "ok"


def _kind_label(health: dict | None) -> str:
    kind = (health or {}).get("connector")
    if not isinstance(kind, str) or not kind:
        return "connector"
    return CONNECTOR_KIND_LABELS.get(kind.lower(), kind)


def _overview(connector: ConnectorConfig) -> dict:
    """One row of the connectors list: the health of the daemon, or why it could not be asked."""
    health: dict | None = None
    problem: str | None = None
    try:
        health = _client(connector).health()
    except ConnectorUnavailable as exc:
        current_app.logger.warning(str(exc))
        problem = exc.message
    status = _status(health)
    return dict(
        connector=connector,
        health=health,
        status=status,
        badge=HEALTH_BADGES[status],
        kind=_kind_label(health),
        problem=problem,
    )


def _render_connector(
    connector: ConnectorConfig,
    pairing: dict | None = None,
    error: str | None = None,
):
    """Render a connector's page from what its daemon tells us, listing what the daemon would not tell us as problems."""
    client = _client(connector)
    problems: list[str] = []
    health: dict | None = None
    devices: list[dict] = []
    attempts: list[dict] = []
    try:
        health = client.health()
    except ConnectorUnavailable as exc:
        current_app.logger.warning(str(exc))
        problems.append(exc.message)
    if health is not None:
        # A daemon which did not answer its health check will not answer these either, so spare the page their timeouts.
        try:
            devices = client.devices()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(exc.message)
        try:
            attempts = client.pairing_attempts()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(exc.message)
    status = _status(health)
    return render_flexmeasures_template(
        "connectors/connector.html",
        connector=connector,
        health=health,
        status=status,
        badge=HEALTH_BADGES[status],
        kind=_kind_label(health),
        devices=devices,
        attempts=attempts,
        problems=problems,
        pairing=pairing,
        error=error,
    )


class ConnectorUI(FlaskView):
    """Pages under ``/connectors``."""

    route_base = "/connectors"
    trailing_slash = False

    @login_required
    @roles_accepted(ADMIN_ROLE, ADMIN_READER_ROLE)
    def index(self):
        """/connectors: every configured connector with its health."""
        return render_flexmeasures_template(
            "connectors/connectors.html",
            connectors=[_overview(connector) for connector in configured_connectors()],
        )

    @login_required
    @roles_accepted(ADMIN_ROLE, ADMIN_READER_ROLE)
    def get(self, slug: str):
        """/connectors/<slug>: the daemon's facts, its paired devices and recent pairing attempts."""
        return _render_connector(_connector_or_404(slug))

    @route("/<slug>/pairing-code", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    def pairing_code(self, slug: str):
        """POST /connectors/<slug>/pairing-code: ask the daemon for a pairing code and show it.

        The page is rendered directly rather than after a redirect, so that the code is never kept in the session.
        """
        connector = _connector_or_404(slug)
        try:
            pairing = _client(connector).create_pairing_code()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            return _render_connector(connector, error=exc.message)
        return _render_connector(connector, pairing=pairing)

    @route("/<slug>/devices/<node_id>/unpair", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    def unpair(self, slug: str, node_id: str):
        """POST /connectors/<slug>/devices/<node_id>/unpair: unpair the device at the daemon, keeping its asset."""
        connector = _connector_or_404(slug)
        try:
            _client(connector).unpair(node_id)
        except ConnectorDeviceNotFound as exc:
            flash(exc.message, "warning")
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            flash(exc.message, "danger")
        else:
            flash(
                f"Device {node_id} is unpaired from {connector.name}. Its asset in FlexMeasures is kept.",
                "success",
            )
        return redirect(url_for("ConnectorUI:get", slug=slug))
