"""
Reading in configuration
"""

from __future__ import annotations

import ast
import os
import re
import sys
import logging
from datetime import datetime, timedelta, timezone
from logging.config import dictConfig as loggingDictConfig
from pathlib import Path

from flask import Flask
from inflection import camelize
import isodate
import pandas as pd

from flexmeasures.utils.config_defaults import (
    Config as DefaultConfig,
    required,
    warnable,
)

logger = logging.getLogger(__name__)

flexmeasures_logging_config = {
    "version": 1,
    # Leave loggers alone that exist before FlexMeasures configures logging,
    # such as gunicorn's own when it preloads the app, and those of libraries imported before the app is created.
    "disable_existing_loggers": False,
    "formatters": {
        "default": {"format": "[FLEXMEASURES][%(asctime)s] %(levelname)s: %(message)s"},
        "detail": {
            "format": "[FLEXMEASURES][%(asctime)s] %(levelname)s: %(message)s [logged in %(pathname)s:%(lineno)d]"
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": sys.stdout,
            "formatter": "default",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "level": "INFO",
            "formatter": "detail",
            "filename": "flexmeasures.log",
            "maxBytes": 10_000_000,
            "backupCount": 6,
        },
    },
    "root": {"level": "INFO", "handlers": ["console", "file"], "propagate": True},
}


def configure_logging():
    """Configure and register logging"""
    pd.options.display.expand_frame_repr = False  # Don't wrap DataFrame representations
    loggingDictConfig(flexmeasures_logging_config)


def check_app_env(env: str | None):
    if env not in (
        "documentation",
        "development",
        "testing",
        "staging",
        "production",
    ):
        print(
            f'Flexmeasures environment needs to be either "documentation", "development", "testing", "staging" or "production". It currently is "{env}".'
        )
        sys.exit(2)


def get_flexmeasures_env(app, cfg_location) -> str | None:
    """
    Determine which flexmeasures_env should be used, trying various ways in decreasing importance.
    """
    flexmeasures_env: str | None = DefaultConfig.FLEXMEASURES_ENV_DEFAULT

    if app.testing:
        flexmeasures_env = "testing"
    elif os.getenv("FLEXMEASURES_ENV", None):
        flexmeasures_env = os.getenv("FLEXMEASURES_ENV", None)
    elif cfg_env := read_flexmeasures_env_from_cfg(cfg_location):
        flexmeasures_env = cfg_env
    elif os.getenv("FLASK_ENV", None):
        flexmeasures_env = os.getenv("FLASK_ENV", None)
        app.logger.warning(
            "'FLASK_ENV' is deprecated and replaced by FLEXMEASURES_ENV"
            " Change FLASK_ENV to FLEXMEASURES_ENV in the environment variables",
        )

    return flexmeasures_env or None


def read_flexmeasures_env_from_cfg(cfg_location: str | None) -> str | None:
    """Look up the FLEXMEASURES_ENV that a flexmeasures.cfg file sets, without running the file.

    The file is Python, so it is parsed as Python, rather than as a dotenv file,
    which made python-dotenv warn about every line that is not a plain assignment, such as an import.
    Only a top-level assignment of a string literal counts.
    The last top-level assignment wins, as it would when the file runs,
    so a later assignment of anything other than a string literal leaves FLEXMEASURES_ENV unset here, with a warning.
    A missing file sets nothing, quietly; a file that cannot be read or parsed sets nothing, with a warning.
    """
    if cfg_location is None or not os.path.isfile(cfg_location):
        return None
    try:
        # Parse bytes, so that a byte order mark or a coding declaration is honoured, as it is when the file runs.
        tree = ast.parse(Path(cfg_location).read_bytes(), filename=cfg_location)
    except (OSError, SyntaxError, ValueError) as exc:
        logger.warning(
            f"Could not read FLEXMEASURES_ENV from {cfg_location}, as the file could not be read or parsed: {exc}"
        )
        return None
    flexmeasures_env = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "FLEXMEASURES_ENV" for t in targets
        ):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            flexmeasures_env = node.value.value
        else:
            logger.warning(
                f"Ignoring FLEXMEASURES_ENV in {cfg_location} (line {node.lineno}), as it is not set to a string literal."
                ' Set it to a string, such as FLEXMEASURES_ENV = "staging", or as an environment variable.'
            )
            flexmeasures_env = None
    return flexmeasures_env


def find_flexmeasures_cfg() -> str | None:
    """
    Try to find a flexmeasures.cfg file in the home or instance directories.
    Return the path if found, else None.
    """
    path_to_config_home = str(Path.home().joinpath(".flexmeasures.cfg"))
    path_to_config_instance = os.path.join(
        Flask("flexmeasures").instance_path, "flexmeasures.cfg"
    )
    path_to_config = path_to_config_home
    if not os.path.exists(path_to_config):
        path_to_config = path_to_config_instance

    if path_to_config is not None:
        return path_to_config
    else:
        return None


def read_config(app: Flask, custom_path_to_config: str | None):
    """Read configuration from various expected sources, complain if not setup correctly."""

    cfg_location = find_flexmeasures_cfg()
    if app.config.get("FLEXMEASURES_ENV", None):  # already set in app.py
        flexmeasures_env = app.config["FLEXMEASURES_ENV"]
    else:
        flexmeasures_env = get_flexmeasures_env(app, cfg_location)
    check_app_env(flexmeasures_env)

    # First, load default config settings
    app.config.from_object(
        "flexmeasures.utils.config_defaults.%sConfig" % camelize(flexmeasures_env)
    )
    # Flask's own default (no limit) is replaced below, unless the host sets a limit (see resolve_max_content_length)
    app.config.pop("MAX_CONTENT_LENGTH", None)

    # Now, potentially overwrite those from config file or environment variables

    # These two locations are possible (besides the custom path)
    path_to_config_home = str(Path.home().joinpath(".flexmeasures.cfg"))
    path_to_config_instance = os.path.join(app.instance_path, "flexmeasures.cfg")

    # We only load env vars and custom config when not testing (that should run completely on defaults)
    if not app.testing and flexmeasures_env != "documentation":
        # the env can be in config, but might have been explicitly set in app:create
        preloaded_flexmeasures_env = app.config.get("FLEXMEASURES_ENV", None)
        # First, env vars, custom config can override those
        read_env_vars(app)
        used_path_to_config = read_custom_config(
            app, custom_path_to_config, path_to_config_home, path_to_config_instance
        )
        # make sure we keep the pre-loaded env if any
        if preloaded_flexmeasures_env is not None:
            app.config["FLEXMEASURES_ENV"] = preloaded_flexmeasures_env
    else:  # one exception: the ability to set where the test database is
        custom_test_db_uri = os.getenv("SQLALCHEMY_TEST_DATABASE_URI", None)
        if custom_test_db_uri:
            app.config["SQLALCHEMY_DATABASE_URI"] = custom_test_db_uri

    # TRUSTED_HOSTS can be set as an environment variable, which is always a string.
    normalize_trusted_hosts(app)
    pin_database_driver(app)
    normalize_security_durations(app)
    resolve_cookie_security(app)
    resolve_max_content_length(app)
    check_rate_limit_settings(app)
    check_refresh_token_family_limit(app)
    check_refresh_token_reuse_grace_period(app)
    check_connectors(app)

    # Check for missing values.
    # Again, tests and documentation run fine without them.
    if not app.testing and flexmeasures_env != "documentation":
        if not are_required_settings_complete(app):
            if not os.path.exists(used_path_to_config):
                print(
                    f"You can provide these settings ― as environment variables or in your config file (e.g. {path_to_config_home} or {path_to_config_instance})."
                )
            else:
                print(
                    f"Please provide these settings ― as environment variables or in your config file ({used_path_to_config})."
                )
            sys.exit(2)
        missing_fields, config_warnings = get_config_warnings(app)
        if len(config_warnings) > 0:
            for warning in config_warnings:
                print(f"Warning: {warning}")
            print(f"You might consider setting {', '.join(missing_fields)}.")

    # Set the desired logging level on the root logger (controlling extension logging level)
    # and this app's logger.
    logging.getLogger().setLevel(app.config.get("LOGGING_LEVEL", "INFO"))
    app.logger.setLevel(app.config.get("LOGGING_LEVEL", "INFO"))
    # print("Logging level is %s" % logging.getLevelName(app.logger.level))

    app.config["START_TIME"] = datetime.now(timezone.utc)


def read_custom_config(
    app: Flask, suggested_path_to_config, path_to_config_home, path_to_config_instance
) -> str:
    """
    Read in a custom config file and env vars.
    For the config, there are two fallback options, tried in a specific order:
    If no custom path is suggested, we'll try the path in the home dir first,
    then in the instance dir.

    Return the path to the config file.
    """
    if suggested_path_to_config is not None and not os.path.exists(
        suggested_path_to_config
    ):
        print(f"Cannot find config file {suggested_path_to_config}!")
        sys.exit(2)
    if suggested_path_to_config is None:
        path_to_config = path_to_config_home
        if not os.path.exists(path_to_config):
            path_to_config = path_to_config_instance
    else:
        path_to_config = suggested_path_to_config
    app.logger.info(f"Loading config from {path_to_config} ...")
    try:
        app.config.from_pyfile(path_to_config)
    except FileNotFoundError:
        app.logger.warning(
            f"File {path_to_config} could not be found! (work dir is {os.getcwd()})"
        )
    return path_to_config


def parse_bool_env(value: str) -> bool:
    """
    Parse a boolean setting from a (case-insensitive) environment variable string.

    "true", "1", "yes" and "on" count as True; anything else is False.
    Surrounding whitespace is ignored.
    """
    return value.strip().lower() in ("true", "1", "yes", "on")


def read_env_vars(app: Flask):
    """
    Read in what we support as environment settings.
    At the moment, these are:
    - All required and warnable variables
    - Logging and debugging settings
    - access tokens
    - plugins (handled in plugin utils)
    - json compactness
    - two-factor authentication (SECURITY_TOTP_SECRETS is handled in app_utils.set_totp_secrets)

    Settings whose default is a boolean are parsed as booleans
    (env values are strings, and e.g. "False" is truthy).
    """
    for var in (
        required
        + list(warnable.keys())
        + [
            "LOGGING_LEVEL",
            "MAPBOX_ACCESS_TOKEN",
            "SENTRY_DSN",
            "FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT",
            "FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT",
            "FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD",
            "FLEXMEASURES_PLUGINS",
            "FLEXMEASURES_JSON_COMPACT",
            "SECURITY_TWO_FACTOR",
            "DEBUG",
        ]
    ):
        value = os.getenv(var, None)
        if value is None:
            continue
        if isinstance(getattr(DefaultConfig, var, None), bool):
            value = parse_bool_env(value)
        elif var in (
            "FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT",
            "FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT",
            "FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD",
        ):
            try:
                value = int(value)
            except ValueError:
                pass
        app.config[var] = value

    # Sentry is initialized from SENTRY_DSN, but we long documented the typo SENTRY_SDN,
    # so keep accepting that as a fallback.
    if app.config.get("SENTRY_DSN") is None and os.getenv("SENTRY_SDN") is not None:
        app.config["SENTRY_DSN"] = os.getenv("SENTRY_SDN")


def are_required_settings_complete(app) -> bool:
    """
    Check if all settings we expect are not None. Return False if they are not.
    Printout helpful advice.
    """
    expected_settings = [s for s in get_configuration_keys(app) if s in required]
    missing_settings = [s for s in expected_settings if app.config.get(s) is None]
    if len(missing_settings) > 0:
        print(
            f"Missing the required configuration settings: {', '.join(missing_settings)}"
        )
        return False
    return True


def normalize_trusted_hosts(app: Flask) -> None:
    """Turn a comma-separated TRUSTED_HOSTS string into a list, and an empty one into None.

    Werkzeug matches a plain string as a single host,
    so "a.example.com,b.example.com" would silently match nothing.
    It also trusts every host when the list is empty, just as when the setting is unset,
    so an empty value (e.g. TRUSTED_HOSTS="" in a container env file) becomes None.
    Otherwise it would disable host validation while passing as configured, suppressing the warning.
    """
    trusted_hosts = app.config.get("TRUSTED_HOSTS")
    if isinstance(trusted_hosts, str):
        trusted_hosts = [
            host.strip() for host in trusted_hosts.split(",") if len(host.strip()) > 0
        ]
        app.config["TRUSTED_HOSTS"] = trusted_hosts
    if trusted_hosts is not None and len(trusted_hosts) == 0:
        app.config["TRUSTED_HOSTS"] = None


def pin_database_driver(app: Flask) -> None:
    """Connect through psycopg 3 if the database URI names no driver.

    SQLAlchemy 2.0 connects a plain postgresql:// URI through psycopg2, and SQLAlchemy 2.1 through psycopg 3,
    so without naming the driver, which one we get would depend on the SQLAlchemy version installed.
    An explicitly chosen driver (e.g. postgresql+psycopg2://) is left alone.
    """
    uri = app.config.get("SQLALCHEMY_DATABASE_URI")
    if isinstance(uri, str) and uri.startswith("postgresql://"):
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://" + uri.removeprefix("postgresql://")
        )


# Flask-Security settings that hold a duration.
SECURITY_DURATION_SETTINGS = (
    "SECURITY_LOGIN_WITHIN",
    "SECURITY_CHANGE_EMAIL_WITHIN",
    "SECURITY_CONFIRM_EMAIL_WITHIN",
    "SECURITY_RESET_PASSWORD_WITHIN",
    "SECURITY_TWO_FACTOR_SETUP_WITHIN",
    "SECURITY_US_SETUP_WITHIN",
    "SECURITY_WAN_REGISTER_WITHIN",
    "SECURITY_WAN_SIGNIN_WITHIN",
    "SECURITY_TWO_FACTOR_LOGIN_VALIDITY",
)


def parse_duration_setting(setting: str, value: str | timedelta) -> timedelta:
    """Parse a duration given in a setting, such as "1 week", "7 days" or an ISO 8601 duration like "P1W".

    Only units of a fixed length are accepted, so months and years are not.
    """
    if isinstance(value, timedelta):
        return value
    text = str(value).strip()
    match = re.fullmatch(
        r"(\d+)\s*(second|minute|hour|day|week)s?", text, flags=re.IGNORECASE
    )
    if match:
        return timedelta(**{match.group(2).lower() + "s": int(match.group(1))})
    try:
        duration = isodate.parse_duration(text)
    except (isodate.ISO8601Error, ValueError):
        duration = None
    if not isinstance(duration, timedelta):
        raise ValueError(
            f'Cannot read {setting} = {value!r} as a duration: use e.g. "1 week", "7 days" or "P1W" (months and years have no fixed length).'
        )
    return duration


def normalize_security_durations(app: Flask) -> None:
    """Hand Flask-Security each duration setting as a timedelta.

    Flask-Security builds a timedelta from "<amount> <unit>", using the unit as a timedelta keyword,
    so it reads "7 days", but not "1 week" or an ISO 8601 duration.
    Flask-Security 5.9 and later accept a timedelta at startup.
    """
    for setting in SECURITY_DURATION_SETTINGS:
        value = app.config.get(setting)
        if value is None:
            continue
        app.config[setting] = parse_duration_setting(setting, value)


def check_refresh_token_family_limit(app: Flask) -> None:
    """Reject a refresh-token family limit that is not a positive integer."""
    value = app.config["FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            "FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT must be a positive integer"
        )


def check_refresh_token_reuse_grace_period(app: Flask) -> None:
    """Reject a refresh-token reuse grace period that is not a non-negative number of seconds."""
    value = app.config["FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            "FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD must be a non-negative integer (seconds)"
        )


COOKIE_SECURITY_SETTINGS = ("SESSION_COOKIE_SECURE", "REMEMBER_COOKIE_SECURE")


def resolve_cookie_security(app: Flask) -> None:
    """Mark the login cookies Secure (sent over HTTPS only) when FLEXMEASURES_FORCE_HTTPS is on.

    A value the host set explicitly (True or False) is kept.
    """
    force_https = bool(app.config.get("FLEXMEASURES_FORCE_HTTPS", False))
    for setting in COOKIE_SECURITY_SETTINGS:
        if app.config.get(setting) is None:
            app.config[setting] = force_https


def resolve_max_content_length(app: Flask) -> None:
    """Limit every request body to the sensor data ingestion limit, unless the host set MAX_CONTENT_LENGTH.

    So one setting (FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES) limits all request bodies by default.
    A host may still set MAX_CONTENT_LENGTH itself, also to None (no limit).
    """
    if "MAX_CONTENT_LENGTH" in app.config:
        return
    ingestion_limit = app.config.get("FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES")
    app.config["MAX_CONTENT_LENGTH"] = (
        int(ingestion_limit) if ingestion_limit is not None else None
    )


def check_rate_limit_settings(app: Flask) -> None:
    """Refuse a server-wide rate limit we cannot make sense of, or one which holds several limits.

    Better to find out at startup than when the first request comes in.

    :raises ValueError: naming the setting, when its value is not one rate limit.
    """
    from flexmeasures.api.common.rate_limiting import RATE_LIMIT_SETTINGS
    from flexmeasures.utils.validation_utils import validate_rate_limit

    for setting in RATE_LIMIT_SETTINGS.values():
        try:
            validate_rate_limit(app.config.get(setting))
        except ValueError as exc:
            raise ValueError(f"{setting}: {exc}") from exc


def check_connectors(app: Flask) -> None:
    """Refuse to start on an invalid ``FLEXMEASURES_CONNECTORS`` setting, naming the entry and the problem.

    A misspelled key or a plain-http URL to a remote host would otherwise only show once an admin opens the connectors page,
    or worse, send the admin token in the clear.
    """
    from flexmeasures.utils.connector_admin import validate_connectors

    try:
        validate_connectors(app)
    except ValueError as exc:
        print(f"Invalid FLEXMEASURES_CONNECTORS setting: {exc}")
        sys.exit(2)


def get_config_warnings(app) -> tuple[list[str], list[str]]:
    """return missing settings and the warnings for them."""
    missing_settings = []
    config_warnings = []
    for setting, warning in warnable.items():
        if app.config.get(setting) is None:
            missing_settings.append(setting)
            config_warnings.append(warning)
    config_warnings = list(set(config_warnings))
    return missing_settings, config_warnings


def get_configuration_keys(app) -> list[str]:
    """
    Collect all members of DefaultConfig who are not in-built fields or callables.
    """
    return [
        a
        for a in DefaultConfig.__dict__
        if not a.startswith("__") and not callable(getattr(DefaultConfig, a))
    ]
