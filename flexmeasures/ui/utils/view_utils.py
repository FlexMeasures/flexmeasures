"""Utilities for views"""

from __future__ import annotations

from functools import wraps
import os
import subprocess

from jinja2.utils import htmlsafe_json_dumps
from sqlalchemy import select
from flask import render_template, request, session, current_app
from flask_security.core import current_user

from flexmeasures.data import db
from flexmeasures import __version__ as flexmeasures_version
from flexmeasures.auth.policy import user_has_admin_access
from flexmeasures.ui.utils.breadcrumb_utils import get_breadcrumb_info
from flexmeasures.utils import time_utils
from flexmeasures.ui import flexmeasures_ui
from flexmeasures.data.models.user import User, Account
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.generic_assets import GenericAssetType
from flexmeasures.data.models.charts.chart_types import DEFAULT_SENSOR_CHART_TYPE
from flexmeasures.ui.utils.chart_defaults import chart_options
from flexmeasures.ui.utils.color_defaults import get_color_settings


def fall_back_to_flask_template(render_function):
    """In case the render_function is raising an error, fall back to using flask.render_template."""

    @wraps(render_function)
    def wrapper(template_name, *args, **kwargs):
        try:
            return render_function(template_name, *args, **kwargs)
        except Exception as e:
            current_app.logger.warning(
                f"""Rendering via Flask's render_template("{template_name}"). """
                f"""Failed to render via {render_function.__name__}("{template_name}") due to {e}."""
            )
            return render_template(template_name, **kwargs)

    return wrapper


@fall_back_to_flask_template
def render_flexmeasures_template(html_filename: str, **variables):
    """Render template and add all expected template variables, plus the ones given as ``**variables``."""
    variables["FLEXMEASURES_ALLOW_DATA_OVERWRITE"] = current_app.config.get(
        "FLEXMEASURES_ALLOW_DATA_OVERWRITE"
    )
    variables["FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY"] = current_app.config.get(
        "FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY"
    )
    variables["FLEXMEASURES_SUPPORT_PAGE"] = current_app.config.get(
        "FLEXMEASURES_SUPPORT_PAGE"
    )
    variables["FLEXMEASURES_SIGNUP_PAGE"] = current_app.config.get(
        "FLEXMEASURES_SIGNUP_PAGE"
    )
    variables["FLEXMEASURES_TOS_PAGE"] = current_app.config.get("FLEXMEASURES_TOS_PAGE")
    variables["openapi_docs_exist"] = False
    if os.path.exists("%s/static/openapi-specs.json" % flexmeasures_ui.root_path):
        variables["openapi_docs_exist"] = True

    # Use event_starts_after and event_ends_before from session if not given
    # and resolve url encoding issue for timezone offsets with plus sign
    for key in ["event_starts_after", "event_ends_before"]:
        value = variables.get(key) or session.get(key)
        if isinstance(value, str):
            value = value.replace(" ", "+")
        variables[key] = value

    # The sensor page passes the chart type to start with (see initial_chart_type), checked against the chart types it offers.
    variables.setdefault(
        "chart_type", session.get("chart_type", DEFAULT_SENSOR_CHART_TYPE)
    )

    variables["page"] = html_filename.split("/")[-1].replace(".html", "")

    variables["resolution"] = session.get("resolution", "")

    variables["flexmeasures_version"] = flexmeasures_version

    (
        variables["git_version"],
        variables["git_commits_since"],
        variables["git_hash"],
    ) = get_git_description()
    app_start_time = current_app.config.get("START_TIME")
    variables["app_running_since"] = time_utils.naturalized_datetime_str(app_start_time)
    variables["loaded_plugins"] = ", ".join(
        f"{p_name} (v{p_version})"
        for p_name, p_version in current_app.config.get("LOADED_PLUGINS", {}).items()
    )

    variables["user_is_logged_in"] = current_user.is_authenticated
    variables["user_is_admin"] = user_has_admin_access(current_user, "update")
    variables["user_has_admin_reader_rights"] = user_has_admin_access(
        current_user, "read"
    )
    variables["user_is_consultant"] = current_user.has_role("consultant")
    variables["user_is_anonymous"] = (
        current_user.is_authenticated and current_user.has_role("anonymous")
    )
    variables["user_email"] = current_user.is_authenticated and current_user.email or ""
    variables["user_name"] = (
        current_user.is_authenticated and current_user.username or ""
    )

    # Chart options passed to vega-embed
    options = chart_options.copy()
    if "sensor_id" in variables:
        options["downloadFileName"] = f"sensor-{variables['sensor_id']}"
    elif variables.get("asset") is not None:
        asset = variables["asset"]
        options["downloadFileName"] = f"asset-{asset.id}-{asset.name}"
    # HTML-safe, as templates embed it in a script element, and the file name carries the asset's name.
    variables["chart_options"] = htmlsafe_json_dumps(options)

    account: Account | None = (
        current_user.account if current_user.is_authenticated else None
    )

    # check if user/consultant has logo_url set
    if account:
        variables["menu_logo"] = (
            account.logo_url
            or (account.consultancy_account and account.consultancy_account.logo_url)
            or current_app.config.get("FLEXMEASURES_MENU_LOGO_PATH")
        )
    else:
        variables["menu_logo"] = current_app.config.get("FLEXMEASURES_MENU_LOGO_PATH")

    variables["extra_css"] = current_app.config.get("FLEXMEASURES_EXTRA_CSS_PATH")

    # Plugin pages may pass no asset (None), such as a page that is only sometimes about one.
    if variables.get("asset") is not None:
        asset = variables["asset"]
        current_page = variables.get("current_page")
        variables["breadcrumb_info"] = get_breadcrumb_info(
            asset, current_page=current_page
        )
        if current_page is not None:
            # Imported here, as the asset views' utils import this module.
            from flexmeasures.ui.views.assets.utils import (
                deleted_sensor_references_toast,
            )

            variables["deleted_sensor_references_toast"] = (
                deleted_sensor_references_toast(variables["asset"])
            )
    variables.update(get_color_settings(account))  # add color settings to variables

    return render_template(html_filename, **variables)


def clear_session(keys_to_clear: list[str] = None):
    """
    Clear out session variables.

    If keys_to_clear is provided, only clear out those specific session variables.
    Otherwise, clear out all session variables except for some special ones
    (e.g. Flask-Security's, CSRF token, and our own session variables).
    """
    if keys_to_clear:
        for skey in keys_to_clear:
            if skey not in session:
                continue
            current_app.logger.info(
                "Removing %s:%s from session ... " % (skey, session[skey])
            )
            del session[skey]
    else:
        for skey in [
            k
            for k in session.keys()
            if k not in ("_fresh", "_id", "_user_id", "csrf_token", "fs_cc", "fs_paa")
        ]:
            current_app.logger.info(
                "Removing %s:%s from session ... " % (skey, session[skey])
            )
            del session[skey]


def set_session_variables(*var_names: str, aliases: dict[str, str] | None = None):
    """Store request values as session variables, for a consistent UX across UI page loads.

    Session values are always taken as the raw (string) request value, never a
    deserialized/typed one -- downstream template rendering expects strings here
    (see the `event_starts_after`/`event_ends_before` handling in
    `render_flexmeasures_template`).

    :param aliases: maps a `var_name` to an alternative request key to also check
        (e.g. its canonical spelling), for when a client may send either.

    >>> set_session_variables("event_starts_after", "event_ends_before", "chart_type")
    >>> set_session_variables(
    ...     "event_starts_after",
    ...     "event_ends_before",
    ...     aliases={"event_starts_after": "start", "event_ends_before": "end"},
    ... )
    """
    aliases = aliases or {}
    for var_name in var_names:
        var = request.values.get(var_name)
        if var is None and var_name in aliases:
            var = request.values.get(aliases[var_name])
        if var is not None:
            session[var_name] = var


def get_git_description() -> tuple[str, int, str]:
    """
    Get information about the SCM (git) state if possible (if a .git directory exists).

    Returns the latest git version (tag) as a string, the number of commits since then as an int and the
    current commit hash as string.
    """

    def _minimal_ext_cmd(cmd: list):
        # construct minimal environment
        env = {}
        for k in ["SYSTEMROOT", "PATH"]:
            v = os.environ.get(k)
            if v is not None:
                env[k] = v
        # LANGUAGE is used on win32
        env["LANGUAGE"] = "C"
        env["LANG"] = "C"
        env["LC_ALL"] = "C"
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, env=env).communicate()[0]

    version = "Unknown"
    commits_since = 0
    sha = "Unknown"

    path_to_flexmeasures_root = os.path.join(
        os.path.dirname(__file__), "..", "..", ".."
    )
    if os.path.exists(os.path.join(path_to_flexmeasures_root, ".git")):
        commands = ["git", "describe", "--always", "--long"]
        try:
            git_output = _minimal_ext_cmd(commands)
            components = git_output.strip().decode("ascii").split("-")
            if not (len(components) == 1 and components[0] == ""):
                sha = components.pop()
                if len(components) > 0:
                    commits_since = int(components.pop())
                    version = "-".join(components)
        except OSError as ose:
            current_app.logger.warning("Problem when reading git describe: %s" % ose)

    return version, commits_since, sha


ICON_MAPPING = {
    # site structure
    "evse": "icon-charging_station",
    "charge point": "icon-charging_station",
    "project": "icon-calculator",
    "tariff": "icon-time",
    "renewables": "icon-wind",
    "site": "icon-empty-marker",
    "scenario": "icon-binoculars",
    # weather
    "irradiance": "wi wi-horizon-alt",
    "temperature": "wi wi-thermometer",
    "wind direction": "wi wi-wind-direction",
    "wind speed": "wi wi-strong-wind",
}

# Icons from iconify.design, served from static/icons/ so the UI also works offline (see the README there).
CHARGER_ICON = "/ui/static/icons/material-symbols/ev-station-outline.svg"
FALLBACK_SVG_ICON = "/ui/static/icons/fa-solid/question-circle.svg"

SVG_ICON_MAPPING = {
    # site structure
    "building": "/ui/static/icons/mdi/home-city.svg",
    "battery": "/ui/static/icons/mdi/battery.svg",
    "simulation": "/ui/static/icons/mdi/home-city.svg",
    "site": "/ui/static/icons/mdi/map-marker-outline.svg",
    "scenario": "/ui/static/icons/mdi/binoculars.svg",
    "pv": "/ui/static/icons/wi/day-sunny.svg",
    "solar": "/ui/static/icons/wi/day-sunny.svg",
    "wind": "/ui/static/icons/mdi/wind-turbine.svg",
    "process": "/ui/static/icons/mdi/factory.svg",
    "heat-storage": "/ui/static/icons/mdi/storage-tank.svg",
    "feeder": "/ui/static/icons/material-symbols/graph-2.svg",  # a feeder or sub-panel, also inside a house
    # EV infrastructure, which projects name in a variety of ways
    "chargepoint": CHARGER_ICON,
    "ev": CHARGER_ICON,
    "evse": CHARGER_ICON,
    "one-way_evse": CHARGER_ICON,
    "two-way_evse": CHARGER_ICON,
    "charging_station": CHARGER_ICON,
    "charging_hub": CHARGER_ICON,
    "ev_charger": CHARGER_ICON,
    "charger": CHARGER_ICON,
    # building services equipment, named by their common abbreviations
    "hvac": "/ui/static/icons/mdi/hvac.svg",
    "ahu": "/ui/static/icons/mdi/air-filter.svg",  # air handling unit
    "dhw": "/ui/static/icons/mdi/water-boiler.svg",  # domestic hot water
    "heatpump": "/ui/static/icons/mdi/heat-pump.svg",
    "chiller": "/ui/static/icons/mdi/snowflake.svg",
    "lighting": "/ui/static/icons/mdi/lightbulb.svg",
    "other-loads": "/ui/static/icons/mdi/power-plug.svg",
    "add_asset": "/ui/static/icons/material-symbols/add-rounded-white.svg",  # Plus Icon for Add Asset
}


def normalize_asset_type_name(asset_type_name: str) -> str:
    """Reduce an asset type name to its lower-case alphanumeric characters, so that spelling variants share one mapping key.

    For example, "charge-point", "charge point" and "Charge_Point" all reduce to "chargepoint".
    """
    return "".join(
        character for character in asset_type_name.lower() if character.isalnum()
    )


NORMALIZED_SVG_ICON_MAPPING = {
    normalize_asset_type_name(asset_type_name): icon
    for asset_type_name, icon in SVG_ICON_MAPPING.items()
}


def asset_icon_name(asset_type_name: str) -> str:
    """Icon name for this asset type.

    This can be used for UI html templates made with Jinja.
    ui.__init__ makes this function available as the filter "asset_icon".

    For example:
        <i class={{ asset_type.name | asset_icon }}></i>
    becomes (for a battery):
        <i class="icon-battery"></i>
    """
    if asset_type_name:
        asset_type_name = asset_type_name.lower()
    return ICON_MAPPING.get(asset_type_name, f"icon-{asset_type_name}")


def svg_asset_icon_name(asset_type_name: str) -> str:
    """SVG icon URL for this asset type, as used in the asset structure view.

    Asset type names are not restricted, so projects spell the same type in different ways.
    Matching therefore ignores case and separators, letting a type named "charge-point" share the icon mapped to "chargepoint".
    A namespaced name, such as a plugin's "myplugin.battery", is matched on its last dot-separated component.
    An asset type we have no icon for falls back to a question mark.
    """
    if asset_type_name:
        asset_type_name = normalize_asset_type_name(asset_type_name.split(".")[-1])
    return NORMALIZED_SVG_ICON_MAPPING.get(asset_type_name, FALLBACK_SVG_ICON)


def asset_type_icons() -> dict[str, str]:
    """The icon of each asset type, by its name, as the asset listings show them."""
    return {
        asset_type.name: svg_asset_icon_name(asset_type.name)
        for asset_type in db.session.scalars(select(GenericAssetType))
    }


def username(user_id) -> str:
    user = db.session.get(User, user_id)
    if user is None:
        current_app.logger.warning(f"Could not find user with id {user_id}")
        return ""
    else:
        return user.username


def accountname(account_id) -> str:
    account = db.session.get(Account, account_id)
    if account is None:
        current_app.logger.warning(f"Could not find account with id {account_id}")
        return ""
    else:
        return account.name


def available_units() -> list[str]:
    """
    Return a list of all available units from sensors currently in the database.
    """

    units = db.session.execute(select(Sensor.unit).distinct()).all()
    return [unit[0] for unit in units]
