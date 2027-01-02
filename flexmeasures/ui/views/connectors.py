"""
Connector pages: manage connector daemons through their admin API.

A connector is either configured by the host, in ``FLEXMEASURES_CONNECTORS``,
or registered on an asset's Connectors page, after which it pairs with FlexMeasures by an installation code and checks in (see ``connector_pairing``).

The server-wide pages are for platform admins. An admin reader can look, only an admin can hand out pairing codes and unpair devices.
A connector with an ``asset`` also shows on that asset's own Connectors page, to everyone who may read the asset,
where whoever has the ``manage-connectors`` permission on the asset can hand out pairing codes and unpair devices, and register and revoke connectors, too.
Every call to a daemon happens here, server-side, so its admin token never reaches the browser,
and a daemon which cannot be reached shows as unreachable rather than failing the page.
Every form on these pages carries a CSRF token, which each action checks before it calls the daemon.
"""

from __future__ import annotations

from functools import wraps

from flask import current_app, flash, redirect, request, url_for
from flask_classful import FlaskView, route
from flask_security import current_user, login_required, roles_accepted
from flask_wtf.csrf import CSRFError, generate_csrf, validate_csrf
from wtforms import ValidationError
from werkzeug.exceptions import Forbidden, NotFound

from flexmeasures.auth.policy import (
    ADMIN_ROLE,
    ADMIN_READER_ROLE,
    user_has_admin_access,
)
from flexmeasures.data import db
from flexmeasures.data.models.announced_devices import AnnouncedDevice
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.services import announced_devices, connector_pairing
from flexmeasures.ui.utils.auth_utils import user_can_access
from flexmeasures.ui.utils.breadcrumb_utils import get_breadcrumb_info
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorDeviceNotFound,
    ConnectorInvalidPairingCode,
    ConnectorUnavailable,
    configured_connectors,
    connectors_of_asset,
    get_connector,
)
from flexmeasures.utils.connector_check_in import (
    CheckInAdminClient,
    ConnectorAnswerMissing,
    ConnectorNotConnected,
    attend,
    check_in_interval,
    is_online,
    last_check_in,
)

#: Bootstrap badge class per health status.
HEALTH_BADGES = {
    "ok": "text-bg-success",
    "degraded": "text-bg-warning",
    "unreachable": "text-bg-danger",
    "connected": "text-bg-success",
    "not connected": "text-bg-danger",
    "awaiting installation": "text-bg-secondary",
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


def _registration_config(registration: ConnectorRegistration) -> ConnectorConfig:
    """A registered connector, as the pages and the admin client see a connector."""
    return ConnectorConfig(
        name=registration.name,
        slug=registration.slug,
        admin_url="",
        registration_id=registration.id,
        asset_id=registration.asset_id,
    )


def _registration_of(connector: ConnectorConfig) -> ConnectorRegistration | None:
    if connector.registration_id is None:
        return None
    return db.session.get(ConnectorRegistration, connector.registration_id)


def _find_connector(slug: str) -> ConnectorConfig | None:
    """The configured or registered connector with this slug, or None."""
    connector = get_connector(slug)
    if connector is not None:
        return connector
    registration = connector_pairing.registration_by_slug(slug)
    return _registration_config(registration) if registration is not None else None


def _connectors_of(asset: GenericAsset) -> list[ConnectorConfig]:
    """The connectors which pair the devices of this asset: the configured ones, then the registered ones."""
    return connectors_of_asset(asset.id) + [
        _registration_config(registration)
        for registration in connector_pairing.registrations(asset.id)
    ]


def _asset_of(connector: ConnectorConfig) -> GenericAsset | None:
    """The asset whose devices the connector pairs, or None if it has none, or the asset is gone."""
    if connector.asset_id is None:
        return None
    return db.session.get(GenericAsset, connector.asset_id)


def _user_may_manage(connector: ConnectorConfig | None) -> bool:
    """Whether the current user may pair and unpair devices: a platform admin always, others by their permission on the connector's asset."""
    if user_has_admin_access(current_user, "update"):
        return True
    asset = _asset_of(connector) if connector is not None else None
    return _user_may_manage_connectors_of(asset)


def _user_may_manage_connectors_of(asset: GenericAsset | None) -> bool:
    if user_has_admin_access(current_user, "update"):
        return True
    return asset is not None and user_can_access(asset, "manage-connectors")


def connector_manager_required(view):
    """Refuse a connector action to users who may not manage the connector, as a 403, also when there is no such connector."""

    @wraps(view)
    def wrapper(self, slug: str, *args, **kwargs):
        if not _user_may_manage(_find_connector(slug)):
            raise Forbidden("You may not manage this connector.")
        return view(self, slug, *args, **kwargs)

    return wrapper


def _log_on_asset(connector: ConnectorConfig, event: str) -> None:
    """Note on the audit log of the connector's asset what the current user did, if the connector has an asset."""
    asset = _asset_of(connector)
    if asset is None:
        return
    AssetAuditLog.add_record(asset, event)
    db.session.commit()


def _log_if_unanswered(
    connector: ConnectorConfig, exc: ConnectorUnavailable, event: str
) -> None:
    """Note on the asset's audit log what the user asked of the connector, if it may have been done without us hearing of it."""
    if isinstance(exc, ConnectorAnswerMissing):
        _log_on_asset(
            connector,
            f"{event} (connector '{connector.name}' did not answer in time, so this may not have been carried out)",
        )


def _explain(exc: ConnectorUnavailable) -> tuple[str, str | None]:
    """The message to show the current user, and the whole text behind it.

    What went wrong between FlexMeasures and the daemon names the daemon's address and settings, which only platform admins (and admin readers) get to see.
    The subclasses are about the device or the code at hand, so everybody gets to see those.
    """
    if type(exc) is ConnectorUnavailable and not user_has_admin_access(
        current_user, "read"
    ):
        return (
            f"FlexMeasures could not get an answer from {exc.connector}. Try again later, or ask the host of this server to check the connector.",
            None,
        )
    return exc.message, exc.details


def _connector_or_404(slug: str) -> ConnectorConfig:
    connector = _find_connector(slug)
    if connector is None:
        raise NotFound(f"There is no connector '{slug}'.")
    return connector


def _registration_or_404(slug: str) -> ConnectorRegistration:
    registration = connector_pairing.registration_by_slug(slug)
    if registration is None:
        raise NotFound(f"No connector '{slug}' is registered.")
    return registration


def _announced_device_or_404(
    registration: ConnectorRegistration, device_id: str
) -> AnnouncedDevice:
    """The device with this ID, if this connector announced it."""
    device = (
        db.session.get(AnnouncedDevice, int(device_id))
        if device_id.isascii() and device_id.isdigit() and len(device_id) < 10
        else None
    )
    if device is None or device.registration_id != registration.id:
        raise NotFound(
            f"Connector '{registration.name}' announced no device {device_id}."
        )
    return device


def _picked_parent(registration: ConnectorRegistration) -> GenericAsset | None:
    """The asset which the user picked to add a device under, or None if the page gave no choice.

    :raises DeviceNotApproved: When the device cannot go there, such as when that asset was deleted since the page was opened.
    """
    parent_id = request.form.get("parent_asset_id")
    if not parent_id:
        return None
    for parent in announced_devices.possible_parents(registration):
        if str(parent.id) == parent_id:
            return parent
    raise announced_devices.DeviceNotApproved(
        "The device cannot go under the asset you picked, or that asset was deleted. Pick another one."
    )


def _client(connector: ConnectorConfig) -> ConnectorAdminClient:
    if connector.registration_id is not None:
        return CheckInAdminClient(connector)
    return ConnectorAdminClient(connector)


def _status(
    health: dict | None, registration: ConnectorRegistration | None = None
) -> str:
    if registration is not None and registration.status == "awaiting_installation":
        return "awaiting installation"
    if health is None and registration is not None:
        return "not connected"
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


def _registration_overview(registration: ConnectorRegistration) -> dict:
    """One row of the connectors list, for a registered connector.

    It says whether the connector checks in; what the connector reports is on its own page.
    """
    if registration.status == "awaiting_installation":
        status = "awaiting installation"
    else:
        status = "connected" if is_online(registration.id) else "not connected"
    return dict(
        connector=_registration_config(registration),
        registration=registration,
        health=None,
        status=status,
        badge=HEALTH_BADGES[status],
        kind=_kind_label({"connector": registration.connector_kind}),
        problem=None,
        problem_details=None,
    )


def _connector_section(
    connector: ConnectorConfig,
    pairing: dict | None = None,
    error: str | None = None,
    error_details: str | None = None,
    candidate_errors: dict[str, str] | None = None,
    installation: connector_pairing.InstallationCode | None = None,
    announced_device_errors: dict[int, str] | None = None,
) -> dict:
    """What a page shows of one connector: what its daemon tells us, with what the daemon would not tell us as problems.

    :param error_details:    The whole text behind ``error``, shown on hover.
    :param candidate_errors: Messages to show inline with a waiting device, by node id.
    :param installation:     A new installation code, to show this once.
    :param announced_device_errors: Messages to show inline with a device which awaits approval, by the ID of its announcement.
    """
    client = _client(connector)
    registration = _registration_of(connector)
    # Each problem is a message to show, with the whole text behind it (if any) on hover.
    problems: list[tuple[str, str | None]] = []
    health: dict | None = None
    devices: list[dict] = []
    attempts: list[dict] = []
    candidates: list[dict] | None = None
    user_may_manage = _user_may_manage(connector)
    if registration is None or registration.status == "paired":
        if registration is not None and user_may_manage:
            # They may want something from the connector next, which then takes less time.
            attend(registration.id)
        try:
            health = client.health()
        except ConnectorNotConnected as exc:
            # The status says so already.
            current_app.logger.info(str(exc))
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(_explain(exc))
    if health is not None:
        # A daemon which did not answer its health check will not answer these either, so spare the page their timeouts.
        try:
            devices = client.devices()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(_explain(exc))
        try:
            attempts = client.pairing_attempts()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(_explain(exc))
        try:
            candidates = client.pairing_candidates()
        except ConnectorUnavailable as exc:
            current_app.logger.warning(str(exc))
            problems.append(_explain(exc))
    status = _status(health, registration)
    # These are kept here rather than by the connector, so they show also while it is not connected.
    unapproved_devices = [
        device
        for device in (
            announced_devices.devices_of(registration)
            if registration is not None
            else []
        )
        if device.current_status != "approved"
    ]
    return dict(
        connector=connector,
        registration=registration,
        installation=installation,
        link_origin=current_app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN"),
        asset=_asset_of(connector),
        user_may_manage=user_may_manage,
        health=health,
        last_check_in=(
            last_check_in(registration.id)
            if registration is not None and health is not None
            else None
        ),
        check_in_interval=check_in_interval() if registration is not None else None,
        status=status,
        badge=HEALTH_BADGES[status],
        kind=_kind_label(health),
        devices=devices,
        attempts=attempts,
        candidates=candidates,
        candidate_errors=candidate_errors or {},
        unapproved_devices=unapproved_devices,
        possible_parents=(
            announced_devices.possible_parents(registration)
            if unapproved_devices and user_may_manage
            else []
        ),
        announced_device_errors=announced_device_errors or {},
        problems=problems,
        pairing=pairing,
        error=error,
        error_details=error_details,
    )


def _ancestor_with_connector(asset: GenericAsset) -> GenericAsset | None:
    """The nearest asset above this one which has a connector, among those the current user may read."""
    ancestor = asset.parent_asset
    while ancestor is not None and user_can_access(ancestor, "read"):
        if _connectors_of(ancestor):
            return ancestor
        ancestor = ancestor.parent_asset
    return None


def render_asset_connectors(
    asset: GenericAsset,
    connector: ConnectorConfig | None = None,
    registration_error: str | None = None,
    **outcome,
):
    """Render the Connectors page of an asset, with a section per connector which pairs its devices.

    Without any, the page leads to the connector of an asset higher up, or else says how to get one.

    :param connector:          The connector the user just did something with, if any.
    :param registration_error: Why the connector which the user wanted to register was refused, if so.
    :param outcome:            What came out of that, see ``_connector_section``.
    """
    sections = [
        _connector_section(
            asset_connector,
            **(outcome if asset_connector == connector else {}),
        )
        for asset_connector in _connectors_of(asset)
    ]
    return render_flexmeasures_template(
        "assets/asset_connectors.html",
        asset=asset,
        sections=sections,
        ancestor_with_connector=None if sections else _ancestor_with_connector(asset),
        # A connector acts for an organisation, so none can be registered for a public asset.
        user_may_register=bool(
            current_app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN")
        )
        and asset.owner is not None
        and _user_may_manage_connectors_of(asset),
        registration_error=registration_error,
        link_origin=current_app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN"),
        origin={"origin": "asset"},
        csrf_token=generate_csrf(),
        current_page="Connectors",
    )


def _asset_acted_from(connector: ConnectorConfig) -> GenericAsset | None:
    """The asset from whose Connectors page the user acts on the connector, or None if they act from the connector's own page.

    Whoever may not open the connector's own page always acts from the asset's.
    """
    if request.args.get("origin") == "asset" or not user_has_admin_access(
        current_user, "read"
    ):
        return _asset_of(connector)
    return None


def _render_connector(connector: ConnectorConfig, **outcome):
    """Render the page the user acts from, with what came out of their action, if any (see ``_connector_section``)."""
    asset = _asset_acted_from(connector)
    if asset is not None:
        return render_asset_connectors(asset, connector, **outcome)
    asset = _asset_of(connector)
    return render_flexmeasures_template(
        "connectors/connector.html",
        breadcrumb_info=get_breadcrumb_info(asset) if asset is not None else None,
        section=_connector_section(connector, **outcome),
        origin={},
        csrf_token=generate_csrf(),
    )


def _back_to_page(connector: ConnectorConfig):
    """Redirect to the page the user acts from."""
    asset = _asset_acted_from(connector)
    if asset is not None:
        return redirect(url_for("AssetCrudUI:connectors", id=asset.id))
    return redirect(url_for("ConnectorUI:get", slug=connector.slug))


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
        """/connectors: every configured connector with its health, and every registered one with whether it is connected."""
        return render_flexmeasures_template(
            "connectors/connectors.html",
            connectors=[_overview(connector) for connector in configured_connectors()]
            + [
                _registration_overview(registration)
                for registration in connector_pairing.registrations()
            ],
        )

    @route("/register", methods=["POST"])
    @login_required
    @csrf_protected
    def register_connector(self):
        """POST /connectors/register: register a connector for an asset, and show its installation code once.

        The page is rendered directly rather than after a redirect, so that the code is never kept in the session.
        """
        asset_id = request.form.get("asset_id", type=int)
        asset = db.session.get(GenericAsset, asset_id) if asset_id else None
        # Whoever may not register a connector for the asset does not learn whether there is such an asset.
        if not _user_may_manage_connectors_of(asset):
            raise Forbidden("You may not register a connector for this asset.")
        if asset is None:
            raise NotFound("There is no such asset.")
        if not current_app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN"):
            return render_asset_connectors(
                asset,
                registration_error="Connectors cannot pair with this server, as its host did not set that up.",
            )
        try:
            registration, code = connector_pairing.create_registration(
                request.form.get("name", ""), asset
            )
        except ValueError as exc:
            db.session.rollback()
            return render_asset_connectors(asset, registration_error=str(exc))
        db.session.commit()
        return render_asset_connectors(
            asset, _registration_config(registration), installation=code
        )

    @route("/<slug>/installation-code", methods=["POST"])
    @login_required
    @connector_manager_required
    @csrf_protected
    def installation_code(self, slug: str):
        """POST /connectors/<slug>/installation-code: a new installation code, to (re)install a registered connector with.

        The connector keeps working until it pairs with the new code, which replaces its access token.
        """
        registration = _registration_or_404(slug)
        code = connector_pairing.new_installation_code(registration)
        db.session.commit()
        return _render_connector(_registration_config(registration), installation=code)

    @route("/<slug>/revoke", methods=["POST"])
    @login_required
    @connector_manager_required
    @csrf_protected
    def revoke_connector(self, slug: str):
        """POST /connectors/<slug>/revoke: invalidate the connector's tokens and deactivate its user."""
        registration = _registration_or_404(slug)
        asset = _asset_acted_from(_registration_config(registration))
        connector_pairing.revoke(registration)
        flash(
            f"Connector {registration.name} is removed, and can no longer connect. The assets of its devices are kept.",
            "success",
        )
        if asset is not None:
            return redirect(url_for("AssetCrudUI:connectors", id=asset.id))
        return redirect(url_for("ConnectorUI:index"))

    @route("/<slug>/device-approval", methods=["POST"])
    @login_required
    @connector_manager_required
    @csrf_protected
    def device_approval(self, slug: str):
        """POST /connectors/<slug>/device-approval: set whether the devices which the connector announces from now on get their asset without asking."""
        registration = _registration_or_404(slug)
        automatic = request.form.get("automatic") == "1"
        connector = _registration_config(registration)
        if registration.approves_devices_automatically != automatic:
            registration.approves_devices_automatically = automatic
            _log_on_asset(
                connector,
                f"Set connector '{connector.name}' to {'approve its devices automatically' if automatic else 'ask before it adds devices'}",
            )
            db.session.commit()
        flash(
            (
                f"Devices which {connector.name} announces from now on get an asset right away."
                if automatic
                else f"Devices which {connector.name} announces from now on get an asset once you approve them."
            ),
            "success",
        )
        return _back_to_page(connector)

    @route("/<slug>/announced-devices/<device_id>/approve", methods=["POST"])
    @login_required
    @connector_manager_required
    @csrf_protected
    def approve_device(self, slug: str, device_id: str):
        """POST /connectors/<slug>/announced-devices/<device_id>/approve: give a device which the connector announced its asset and sensors."""
        registration = _registration_or_404(slug)
        device = _announced_device_or_404(registration, device_id)
        connector = _registration_config(registration)
        name = (request.form.get("name") or "").strip() or None
        try:
            parent = _picked_parent(registration)
            asset = announced_devices.approve_device(
                device, name=name, parent_asset=parent
            )
        except announced_devices.DeviceNotApproved as exc:
            db.session.rollback()
            return _render_connector(
                connector, announced_device_errors={int(device_id): str(exc)}
            )
        db.session.commit()
        message = f"Device {asset.name} is approved. The connector hears so when it next checks in."
        if (name and asset.name != name) or (parent and asset.parent_asset != parent):
            message += f" It got back the asset which it had with an earlier connector: {asset.name}, under {asset.parent_asset.name}."
        flash(message, "success")
        return _back_to_page(connector)

    @route("/<slug>/announced-devices/<device_id>/reject", methods=["POST"])
    @login_required
    @connector_manager_required
    @csrf_protected
    def reject_device(self, slug: str, device_id: str):
        """POST /connectors/<slug>/announced-devices/<device_id>/reject: have a device which the connector announced not get an asset."""
        registration = _registration_or_404(slug)
        device = _announced_device_or_404(registration, device_id)
        connector = _registration_config(registration)
        try:
            announced_devices.reject_device(device)
        except announced_devices.DeviceNotApproved as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        else:
            db.session.commit()
            flash(
                f"Device {device.identifier} is rejected. You can still approve it later.",
                "success",
            )
        return _back_to_page(connector)

    @login_required
    @roles_accepted(ADMIN_ROLE, ADMIN_READER_ROLE)
    def get(self, slug: str):
        """/connectors/<slug>: the daemon's facts, its paired devices and recent pairing attempts."""
        return _render_connector(_connector_or_404(slug))

    @route("/<slug>/pairing-code", methods=["POST"])
    @login_required
    @connector_manager_required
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
            _log_if_unanswered(connector, exc, "Asked for a pairing code")
            message, details = _explain(exc)
            return _render_connector(connector, error=message, error_details=details)
        # The audit log is no place for the code itself.
        _log_on_asset(
            connector, f"Got a pairing code from connector '{connector.name}'"
        )
        return _render_connector(connector, pairing=pairing)

    @route("/<slug>/pairing-code", methods=["GET"])
    @login_required
    @connector_manager_required
    def pairing_code_address(self, slug: str):
        """GET /connectors/<slug>/pairing-code: lead back to the connector's page, as when the page of a shown code is reloaded or its address opened.

        A pairing code is only shown as the answer to asking for one, and never kept, so there is nothing to show again;
        asking for a new code takes the button, which also carries the CSRF token.
        """
        connector = _connector_or_404(slug)
        flash(
            "A pairing code is shown only once. Press New pairing code to get another one.",
            "info",
        )
        return _back_to_page(connector)

    @route("/<slug>/devices/<node_id>/unpair", methods=["POST"])
    @login_required
    @connector_manager_required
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
            _log_if_unanswered(connector, exc, f"Asked to unpair device {node_id}")
            flash(_explain(exc)[0], "danger")
        else:
            _log_on_asset(
                connector,
                f"Unpaired device {node_id} from connector '{connector.name}'",
            )
            flash(
                f"Device {node_id} is unpaired from {connector.name}. Its asset in FlexMeasures is kept.",
                "success",
            )
        return _back_to_page(connector)

    @route("/<slug>/candidates/<node_id>/pair", methods=["POST"])
    @login_required
    @connector_manager_required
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
            _log_if_unanswered(
                connector,
                exc,
                f"Sent a pairing code for device {_device_label(node_id)}",
            )
            flash(_explain(exc)[0], "danger")
        else:
            _log_on_asset(
                connector,
                f"Sent a pairing code to device {_device_label(node_id)} through connector '{connector.name}'",
            )
            flash(
                f"Code sent to device {_device_label(node_id)}. It pairs on its next poll if the code is right: see Recent pairing attempts below.",
                "info",
            )
        return _back_to_page(connector)

    @route("/<slug>/candidates/<node_id>/prepare", methods=["POST"])
    @login_required
    @connector_manager_required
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
            flash(_explain(exc)[0], "danger")
        else:
            flash(
                f"Asked device {_device_label(node_id)} to show its pairing code. Type it in its row when it does.",
                "info",
            )
        return _back_to_page(connector)

    @route("/<slug>/candidates/<node_id>/prepare/cancel", methods=["POST"])
    @login_required
    @connector_manager_required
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
            flash(_explain(exc)[0], "danger")
        return _back_to_page(connector)
