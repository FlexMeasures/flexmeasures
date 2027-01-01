"""
Utils for serving the FlexMeasures app
"""

from __future__ import annotations

import logging

import click
from flask import Flask, current_app, redirect
from flask.cli import FlaskGroup, with_appcontext
from flask_security import current_user
import sentry_sdk
from sentry_sdk.integrations.flask import FlaskIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.rq import RqIntegration

from flexmeasures import __version__ as fm_version
from flexmeasures.app import create as create_app
from flexmeasures.utils.sentry_utils import (
    _make_sentry_daily_deduplicator,
    _make_sentry_daily_rate_limiter,
    _make_sentry_redis_connection,
    _sentry_filter_notfound,
)

TEMPLATE_ASSETS_REQUIRED_MIGRATION = "4b0f2e9c1a6d"
UNIQUE_VIOLATION = "23505"  # SQLSTATE.


def provision_default_template_assets_on_startup(app: Flask) -> None:
    """Provision starter template assets when startup settings and schema allow it."""
    from flexmeasures.data import is_running_database_command

    if is_running_database_command():
        return

    if (
        not app.config.get("FLEXMEASURES_CREATE_TEMPLATE_ASSETS_ON_STARTUP", False)
        or app.testing
        or app.config.get("FLEXMEASURES_ENV") == "documentation"
    ):
        return

    from flexmeasures.data.utils import database_schema_has_revision

    if not database_schema_has_revision(app, TEMPLATE_ASSETS_REQUIRED_MIGRATION):
        app.logger.info(
            "Skipping startup template provisioning because the database schema is missing the required migration "
            f"{TEMPLATE_ASSETS_REQUIRED_MIGRATION}."
        )
        return

    from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

    from flexmeasures.data import db
    from flexmeasures.data.scripts.data_gen import provision_default_template_assets

    try:
        with app.app_context():
            provision_default_template_assets(db)
    except IntegrityError as exc:
        # A unique violation means another process inserted the same rows first, e.g. one that does not take the provisioning lock yet.
        # Any other integrity error is a bug in the provisioning, so we let it stop the app.
        # psycopg2 exposes the SQLSTATE as pgcode, and psycopg 3 as sqlstate.
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(
            exc.orig, "pgcode", None
        )
        if sqlstate != UNIQUE_VIOLATION:
            raise
        app.logger.info(
            f"Skipping startup template provisioning, as another process provisioned first: {exc.orig}"
        )
    except (OperationalError, ProgrammingError) as exc:
        app.logger.warning(
            f"Skipping startup template provisioning due to an error: {exc}"
        )


@click.group(cls=FlaskGroup, create_app=create_app)
@with_appcontext
def flexmeasures_cli():
    """
    Management scripts for the FlexMeasures platform.
    """
    # We use @app_context above, so things from the app setup are initialised
    # only once! This is crucial for Sentry, for example.
    pass


def _sentry_attach_user_id(event, hint):
    """Identify the user of a request by id only (no email address, username or IP address).

    Also tag the event with the user's account id, and add links to the user's and the account's pages
    on this platform. Following these links requires logging in to FlexMeasures,
    so Sentry still holds no names or email addresses.
    """
    try:
        from flask import has_request_context, url_for
        from flask_login import current_user

        if not (has_request_context() and current_user.is_authenticated):
            return event
        event["user"] = {"id": str(current_user.id)}
        account_id = getattr(current_user, "account_id", None)
        if account_id is not None:
            event.setdefault("tags", {})["account_id"] = str(account_id)
        links = {}
        try:
            links["user_page"] = url_for(
                "UserCrudUI:get", id=current_user.id, _external=True
            )
            if account_id is not None:
                links["account_page"] = url_for(
                    "AccountCrudUI:get", account_id=account_id, _external=True
                )
        except Exception:  # noqa: B902 - e.g. no UI registered; the ids suffice
            pass
        if links:
            event.setdefault("contexts", {})["flexmeasures"] = links
    except Exception:  # noqa: B902 - never lose an error report over this
        pass
    return event


def trust_proxies(app: Flask):
    """Take the client address from X-Forwarded-For, as set by the number of proxies in FLEXMEASURES_TRUSTED_PROXIES."""
    from werkzeug.middleware.proxy_fix import ProxyFix

    number_of_proxies = int(app.config.get("FLEXMEASURES_TRUSTED_PROXIES") or 0)
    if number_of_proxies > 0:
        app.wsgi_app = ProxyFix(
            app.wsgi_app, x_for=number_of_proxies, x_proto=0, x_host=0, x_port=0
        )


def init_sentry(app: Flask):
    """
    Configure Sentry.
    We need the app to read the Sentry DSN from configuration, and also
    to send some additional meta information.
    """
    sentry_dsn = app.config.get("SENTRY_DSN")
    if not sentry_dsn:
        app.logger.info(
            "[FLEXMEASURES] No SENTRY_DSN setting found, so initialising Sentry cannot happen ..."
        )
        return
    app.logger.info("[FLEXMEASURES] Initialising Sentry ...")

    # The filters run in order, so events dropped by an earlier filter do not count towards the daily rate limit.
    filters = []
    if app.config.get("FLEXMEASURES_DO_NOT_SEND_NOTFOUND_TO_SENTRY"):
        filters.append(_sentry_filter_notfound)

    redis_connection = _make_sentry_redis_connection(app)
    filters.append(_make_sentry_daily_deduplicator(app, redis_connection))

    daily_rate_limit = app.config.get("FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT")
    if daily_rate_limit is not None:
        if (
            isinstance(
                daily_rate_limit, bool
            )  # reject True/False explicitly (instances of int)
            or not isinstance(daily_rate_limit, int)
            or daily_rate_limit <= 0
        ):
            app.logger.warning(
                "FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT must be a positive integer "
                "or None. Sentry events will be sent without rate limiting."
            )
        else:
            filters.append(
                _make_sentry_daily_rate_limiter(app, daily_rate_limit, redis_connection)
            )

    # Personal data (email addresses, usernames, IP addresses, cookies and headers) only goes to Sentry if the host opts in.
    # Without it, we attach only the ids of the user and their account, and links to their pages on this platform.
    sentry_config = dict(app.config["FLEXMEASURES_SENTRY_CONFIG"])
    send_default_pii = bool(sentry_config.pop("send_default_pii", False))
    if not send_default_pii:
        filters.append(_sentry_attach_user_id)

    def before_send(event, hint):
        for event_filter in filters:
            event = event_filter(event, hint)
            if event is None:
                break
        return event

    # Since sentry-sdk 3, the logging integration is no longer enabled by default and its
    # event_level defaults to None, so logged errors would never reach before_send (and our
    # filters) as events. Opt in explicitly to keep the sentry-sdk 2 behavior.
    sentry_sdk.init(
        dsn=sentry_dsn,
        integrations=[
            FlaskIntegration(),
            RqIntegration(),
            LoggingIntegration(event_level=logging.ERROR),
        ],
        debug=app.debug,
        release=f"flexmeasures@{fm_version}",
        environment=app.config.get("FLEXMEASURES_ENV"),
        before_send=before_send if filters else None,
        **_sentry_personal_data_options(send_default_pii, sentry_config),
        **sentry_config,
    )
    sentry_sdk.set_tag("mode", app.config.get("FLEXMEASURES_MODE"))
    sentry_sdk.set_tag("platform-name", app.config.get("FLEXMEASURES_PLATFORM_NAME"))


def _sentry_personal_data_options(send_default_pii: bool, sentry_config: dict) -> dict:
    """Tell the installed sentry-sdk whether personal data may be sent.

    sentry-sdk 2 takes ``send_default_pii``. sentry-sdk 3 rejects that option (sentry_sdk.init
    raises a TypeError, so the app would not start) and replaced it with ``data_collection``,
    whose defaults do collect user info (such as the client's IP address) and cookies.
    Without the host's opt-in, we switch exactly those off, which is what sentry-sdk 2 left out.
    A ``data_collection`` set in FLEXMEASURES_SENTRY_CONFIG is passed on as it is.
    """
    if "send_default_pii" in sentry_sdk.consts.DEFAULT_OPTIONS:
        return {"send_default_pii": send_default_pii}
    if send_default_pii or "data_collection" in sentry_config:
        return {}
    return {"data_collection": {"user_info": False, "cookies": {"mode": "off"}}}


def root_dispatcher():
    """
    Re-routes to root views fitting for the current user,
    depending on the FLEXMEASURES_ROOT_VIEW setting.
    """
    default_root_view = "/dashboard"
    root_view = default_root_view
    configs = current_app.config.get("FLEXMEASURES_ROOT_VIEW", [])
    root_view = find_first_applicable_config_entry(configs, "FLEXMEASURES_ROOT_VIEW")
    if root_view in ("", "/", None):
        root_view = default_root_view
    if not root_view.startswith("/"):
        root_view = f"/{root_view}"
    current_app.logger.info(f"Redirecting root view to {root_view} ...")
    return redirect(root_view)


def find_first_applicable_config_entry(
    configs: list, setting_name: str, app: Flask | None = None
) -> str | None:
    if app is None:
        app = current_app
    if isinstance(configs, str):
        configs = [configs]  # ignore: type
    for config in configs:
        entry = parse_config_entry_by_account_roles(config, setting_name, app)
        if entry is not None:
            return entry
    return None


def parse_config_entry_by_account_roles(
    config: str | tuple[str, list[str]],
    setting_name: str,
    app: Flask | None = None,
) -> str | None:
    """
    Parse a config entry (which can be a string, e.g. "dashboard" or a tuple, e.g. ("dashboard", ["MDC"])).
    In the latter case, return the first item (a string) only if the current user's account roles match with the
    list of roles in the second item. Otherwise, return None.
    """
    if app is None:
        app = current_app
    if isinstance(config, str):
        return config
    elif isinstance(config, tuple) and len(config) == 2:
        entry, account_role_names = config
        if not isinstance(entry, str):
            app.logger.warning(
                f"View name setting '{entry}' in {setting_name} is not a string. Ignoring ..."
            )
            return None
        if not isinstance(account_role_names, list):
            app.logger.warning(
                f"Role names setting '{account_role_names}' in {setting_name} is not a list. Ignoring ..."
            )
            return None
        if not hasattr(current_user, "account"):
            # e.g. AnonymousUser
            return None
        for account_role_name in account_role_names:
            if account_role_name in [
                role.name for role in current_user.account.account_roles
            ]:
                return entry
    else:
        app.logger.warning(
            f"Setting '{config}' in {setting_name} is neither a string nor two-part tuple. Ignoring ..."
        )
    return None
