"""
Connector pages: manage the connector daemons configured in ``FLEXMEASURES_CONNECTORS`` through their admin API.

The pages are for platform admins. An admin reader can look, only an admin can hand out pairing codes and unpair devices.
Every call to a daemon happens here, server-side, so its admin token never reaches the browser,
and a daemon which cannot be reached shows as unreachable rather than failing the page.
Every form on these pages carries a CSRF token, which each action checks before it calls the daemon.
"""

from __future__ import annotations

from functools import wraps

from flask import current_app, flash, redirect, request, url_for
from flask_classful import FlaskView, route
from flask_security import login_required, roles_accepted, roles_required
from flask_wtf.csrf import CSRFError, generate_csrf, validate_csrf
from wtforms import ValidationError
from werkzeug.exceptions import NotFound

from flexmeasures.auth.policy import ADMIN_ROLE, ADMIN_READER_ROLE
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorDeviceNotFound,
    ConnectorInvalidPairingCode,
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


def csrf_protected(view):
    """Refuse a form POST without a valid CSRF token, as a 400.

    FlexMeasures has no platform-wide ``CSRFProtect``, so these routes check the token themselves;
    the check runs whatever ``WTF_CSRF_ENABLED`` says, since these actions pair and unpair devices.
    Put it below the login and role decorators, so that a visitor without access is refused for that reason first.
    """

    @wraps(view)
    def wrapper(*args, **kwargs):
        try:
            validate_csrf(request.form.get("csrf_token"))
        except ValidationError as exc:
            current_app.logger.warning(
                f"Refused a connector action without a valid CSRF token: {exc}"
            )
            raise CSRFError(
                "This form has expired or did not come from FlexMeasures. Reload the page and try again."
            )
        return view(*args, **kwargs)

    return wrapper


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
    problem_details: str | None = None
    try:
        health = _client(connector).health()
    except ConnectorUnavailable as exc:
        current_app.logger.warning(str(exc))
        problem = exc.message
        problem_details = exc.details
    status = _status(health)
    return dict(
        connector=connector,
        health=health,
        status=status,
        badge=HEALTH_BADGES[status],
        kind=_kind_label(health),
        problem=problem,
        problem_details=problem_details,
    )


def _render_connector(
    connector: ConnectorConfig,
    pairing: dict | None = None,
    error: str | None = None,
    error_details: str | None = None,
    candidate_errors: dict[str, str] | None = None,
):
    """Render a connector's page from what its daemon tells us, listing what the daemon would not tell us as problems.

    :param error_details:    The whole text behind ``error``, shown on hover.
    :param candidate_errors: Messages to show inline with a waiting device, by node id.
    """
    client = _client(connector)
    # Each problem is a ConnectorUnavailable, whose message the page shows, and whose details (when any) on hover.
    problems: list[ConnectorUnavailable] = []
    health: dict | None = None
    devices: list[dict] = []
    attempts: list[dict] = []
    candidates: list[dict] | None = None
    try:
        health = client.health()
    except ConnectorUnavailable as exc:
        current_app.logger.warning(str(exc))
        problems.append(exc)
    if health is not None:
        # A daemon which did not answer its health check will not answer these either, so spare the page their timeouts.
        try:
            devices = client.devices()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(exc)
        try:
            attempts = client.pairing_attempts()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(exc)
        try:
            candidates = client.pairing_candidates()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(exc)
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
        candidates=candidates,
        candidate_errors=candidate_errors or {},
        problems=problems,
        pairing=pairing,
        error=error,
        error_details=error_details,
        csrf_token=generate_csrf(),
    )


def _device_label(node_id: str) -> str:
    """How to name a waiting device in a message: by the name its row on the page gave it, else by its node ID."""
    name = (request.form.get("device_name") or "").strip()
    return f"{name} ({node_id})" if name else node_id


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
    @csrf_protected
    def pairing_code(self, slug: str):
        """POST /connectors/<slug>/pairing-code: ask the daemon for a pairing code and show it.

        The page is rendered directly rather than after a redirect, so that the code is never kept in the session.
        """
        connector = _connector_or_404(slug)
        try:
            pairing = _client(connector).create_pairing_code()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            return _render_connector(
                connector, error=exc.message, error_details=exc.details
            )
        return _render_connector(connector, pairing=pairing)

    @route("/<slug>/pairing-code", methods=["GET"])
    @login_required
    @roles_required(ADMIN_ROLE)
    def pairing_code_address(self, slug: str):
        """GET /connectors/<slug>/pairing-code: lead back to the connector's page, as when the page of a shown code is reloaded or its address opened.

        A pairing code is only shown as the answer to asking for one, and never kept, so there is nothing to show again;
        asking for a new code takes the button, which also carries the CSRF token.
        """
        _connector_or_404(slug)
        flash(
            "A pairing code is shown only once. Press New pairing code to get another one.",
            "info",
        )
        return redirect(url_for("ConnectorUI:get", slug=slug))

    @route("/<slug>/devices/<node_id>/unpair", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    @csrf_protected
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

    @route("/<slug>/candidates/<node_id>/pair", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    @csrf_protected
    def pair_candidate(self, slug: str, node_id: str):
        """POST /connectors/<slug>/candidates/<node_id>/pair: pair a waiting device with the code typed from it.

        A refused code is shown inline with the device, since the admin will want to retype it right there.
        The daemon accepts any code of the right format at once (202) and passes it on to the device on its next poll,
        which only then checks it: so the page says the code was sent, not that the device paired,
        and a wrong code only shows up later, as a failed or expired pairing attempt.
        """
        connector = _connector_or_404(slug)
        pairing_code = (request.form.get("pairing_code") or "").strip()
        if not pairing_code:
            return _render_connector(
                connector,
                candidate_errors={node_id: "Type the pairing code the device shows."},
            )
        try:
            _client(connector).pair_candidate(node_id, pairing_code)
        except ConnectorInvalidPairingCode as exc:
            return _render_connector(connector, candidate_errors={node_id: exc.message})
        except ConnectorDeviceNotFound:
            flash(f"Device {node_id} stopped waiting to be paired.", "warning")
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            flash(exc.message, "danger")
        else:
            flash(
                f"Code sent to device {_device_label(node_id)}. It pairs on its next poll if the code is right: see Recent pairing attempts below.",
                "info",
            )
        return redirect(url_for("ConnectorUI:get", slug=slug))

    @route("/<slug>/candidates/<node_id>/prepare", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    @csrf_protected
    def prepare_candidate(self, slug: str, node_id: str):
        """POST /connectors/<slug>/candidates/<node_id>/prepare: ask a waiting device to show its pairing code, for the admin to type in its row.

        The daemon passes the request on to the device on its next poll (S2 Connect ``preparePairing``); the connector issues no code itself.
        """
        connector = _connector_or_404(slug)
        try:
            _client(connector).prepare_candidate(node_id)
        except ConnectorDeviceNotFound:
            flash(f"Device {node_id} stopped waiting to be paired.", "warning")
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            flash(exc.message, "danger")
        else:
            flash(
                f"Asked device {_device_label(node_id)} to show its pairing code. Type it in its row when it does.",
                "info",
            )
        return redirect(url_for("ConnectorUI:get", slug=slug))

    @route("/<slug>/candidates/<node_id>/prepare/cancel", methods=["POST"])
    @login_required
    @roles_required(ADMIN_ROLE)
    @csrf_protected
    def cancel_prepare(self, slug: str, node_id: str):
        """POST /connectors/<slug>/candidates/<node_id>/prepare/cancel: withdraw the code offered to a device which asked for one (S2 Connect ``cancelPreparePairing``)."""
        connector = _connector_or_404(slug)
        try:
            _client(connector).cancel_prepare(node_id)
        except ConnectorDeviceNotFound:
            flash(f"Device {node_id} stopped waiting to be paired.", "warning")
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            flash(exc.message, "danger")
        return redirect(url_for("ConnectorUI:get", slug=slug))
