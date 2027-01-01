import logging
from datetime import timedelta

import pytest
from flask import Flask
from werkzeug.sansio.utils import host_is_trusted

from flexmeasures.utils import config_utils
from flexmeasures.utils.config_defaults import (
    DevelopmentConfig,
    ProductionConfig,
    TestingConfig,
)

from flexmeasures.utils.config_utils import (
    check_refresh_token_family_limit,
    check_refresh_token_reuse_grace_period,
    check_rate_limit_settings,
    get_config_warnings,
    normalize_security_durations,
    normalize_trusted_hosts,
    parse_duration_setting,
    parse_bool_env,
    pin_database_driver,
    read_env_vars,
)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("True", True),
        ("true", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        (" true ", True),
        ("False", False),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("  ", False),
    ],
)
def test_parse_bool_env(value, expected):
    assert parse_bool_env(value) is expected


@pytest.mark.parametrize(
    "var",
    [
        "SECURITY_TWO_FACTOR",
        "MAIL_USE_TLS",
        "MAIL_USE_SSL",
        "FLEXMEASURES_JSON_COMPACT",
        "DEBUG",
    ],
)
@pytest.mark.parametrize(
    "env_value, expected",
    [("True", True), ("False", False), ("1", True), ("0", False)],
)
def test_read_env_vars_parses_booleans(monkeypatch, var, env_value, expected):
    monkeypatch.setenv(var, env_value)
    app = Flask(__name__)
    read_env_vars(app)
    assert app.config[var] is expected


def test_read_env_vars_coerces_even_when_config_holds_a_string(monkeypatch):
    """Coercion keys off the default's type, not the current config value's type."""
    monkeypatch.setenv("MAIL_USE_TLS", "False")
    app = Flask(__name__)
    app.config["MAIL_USE_TLS"] = "True"  # e.g. a config file mistakenly set a string
    read_env_vars(app)
    assert app.config["MAIL_USE_TLS"] is False


def test_read_env_vars_sentry_sdn_fallback(monkeypatch):
    monkeypatch.setenv("SENTRY_SDN", "https://legacy@sentry.example/1")
    app = Flask(__name__)
    app.config["SENTRY_DSN"] = None
    read_env_vars(app)
    assert app.config["SENTRY_DSN"] == "https://legacy@sentry.example/1"

    # SENTRY_DSN takes precedence over the legacy typo
    monkeypatch.setenv("SENTRY_DSN", "https://proper@sentry.example/2")
    read_env_vars(app)
    assert app.config["SENTRY_DSN"] == "https://proper@sentry.example/2"


def test_read_env_vars_parses_sentry_daily_rate_limit(monkeypatch):
    monkeypatch.setenv("FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT", "100")
    app = Flask(__name__)

    read_env_vars(app)

    assert app.config["FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT"] == 100


def test_read_env_vars_parses_refresh_token_family_limit(monkeypatch):
    monkeypatch.setenv("FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT", "25")
    app = Flask(__name__)
    read_env_vars(app)
    assert app.config["FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"] == 25
    check_refresh_token_family_limit(app)


@pytest.mark.parametrize("value", [0, -1, True, None, "many", 1.5])
def test_refresh_token_family_limit_must_be_a_positive_integer(value):
    app = Flask(__name__)
    app.config["FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"] = value
    with pytest.raises(ValueError, match="FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"):
        check_refresh_token_family_limit(app)


def test_refresh_token_family_limit_default_is_valid():
    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    assert app.config["FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"] == 1000
    check_refresh_token_family_limit(app)


def test_read_env_vars_parses_refresh_token_reuse_grace_period(monkeypatch):
    monkeypatch.setenv("FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD", "30")
    app = Flask(__name__)
    read_env_vars(app)
    assert app.config["FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"] == 30
    check_refresh_token_reuse_grace_period(app)


@pytest.mark.parametrize("value", [0, 60])
def test_refresh_token_reuse_grace_period_accepts_seconds(value):
    app = Flask(__name__)
    app.config["FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"] = value
    check_refresh_token_reuse_grace_period(app)


@pytest.mark.parametrize("value", [-1, True, None, "a minute", 1.5])
def test_refresh_token_reuse_grace_period_must_be_a_non_negative_integer(value):
    app = Flask(__name__)
    app.config["FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"] = value
    with pytest.raises(
        ValueError, match="FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"
    ):
        check_refresh_token_reuse_grace_period(app)


def test_refresh_token_reuse_grace_period_default_is_a_minute():
    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    assert app.config["FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD"] == 60
    check_refresh_token_reuse_grace_period(app)


def test_invalid_refresh_token_family_limit_is_rejected_at_startup(monkeypatch):
    monkeypatch.setattr(TestingConfig, "FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT", 0)
    app = Flask(__name__)
    app.testing = True
    app.config["FLEXMEASURES_ENV"] = "testing"
    with pytest.raises(ValueError, match="FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"):
        config_utils.read_config(app, custom_path_to_config=None)


def test_read_env_vars_reads_trusted_hosts(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "flexmeasures.example.com")
    app = Flask(__name__)
    read_env_vars(app)
    assert app.config["TRUSTED_HOSTS"] == "flexmeasures.example.com"


@pytest.mark.parametrize(
    "value, expected",
    [
        # A single host, as an environment variable would provide it.
        ("example.com", ["example.com"]),
        # Werkzeug matches a plain string as one host, so commas must be split out.
        ("a.example.com,b.example.com", ["a.example.com", "b.example.com"]),
        (" a.example.com , b.example.com ", ["a.example.com", "b.example.com"]),
        # Empty segments are dropped.
        ("a.example.com,,", ["a.example.com"]),
        # Werkzeug trusts every host on an empty list, so an empty value must read as unset.
        ("", None),
        ("   ", None),
        (",,", None),
        ([], None),
        # Lists are left alone, and so is the unset default.
        (["a.example.com"], ["a.example.com"]),
        (None, None),
    ],
)
def test_normalize_trusted_hosts(value, expected):
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = value
    normalize_trusted_hosts(app)
    assert app.config["TRUSTED_HOSTS"] == expected


@pytest.mark.parametrize(
    "uri, expected",
    [
        # Which driver SQLAlchemy picks for a plain URI depends on its version, so we name psycopg 3.
        ("postgresql://fm:pw@localhost/fm", "postgresql+psycopg://fm:pw@localhost/fm"),
        # An explicitly chosen driver is left alone.
        (
            "postgresql+psycopg2://fm:pw@localhost/fm",
            "postgresql+psycopg2://fm:pw@localhost/fm",
        ),
        (
            "postgresql+psycopg://fm:pw@localhost/fm",
            "postgresql+psycopg://fm:pw@localhost/fm",
        ),
        (None, None),
    ],
)
def test_pin_database_driver(uri, expected):
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    pin_database_driver(app)
    assert app.config["SQLALCHEMY_DATABASE_URI"] == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("1 week", timedelta(weeks=1)),
        ("2 weeks", timedelta(weeks=2)),
        ("1 Week", timedelta(weeks=1)),
        ("7 days", timedelta(days=7)),
        ("30 minutes", timedelta(minutes=30)),
        ("P1W", timedelta(weeks=1)),
        ("PT30M", timedelta(minutes=30)),
        ("P1DT12H", timedelta(days=1, hours=12)),
        (timedelta(hours=2), timedelta(hours=2)),
    ],
)
def test_parse_duration_setting(value, expected):
    assert (
        parse_duration_setting("SECURITY_TWO_FACTOR_LOGIN_VALIDITY", value) == expected
    )


@pytest.mark.parametrize("value", ["1 month", "P1M", "P1Y", "soon", "1.5 days"])
def test_parse_duration_setting_rejects_nominal_or_unreadable_durations(value):
    """Months and years have no fixed length, so we ask for a duration that does."""
    with pytest.raises(ValueError, match="SECURITY_TWO_FACTOR_LOGIN_VALIDITY"):
        parse_duration_setting("SECURITY_TWO_FACTOR_LOGIN_VALIDITY", value)


def test_normalize_security_durations():
    app = Flask(__name__)
    app.config["SECURITY_TWO_FACTOR_LOGIN_VALIDITY"] = "1 week"
    app.config["SECURITY_LOGIN_WITHIN"] = (
        None  # unset settings are left to Flask-Security
    )
    normalize_security_durations(app)
    assert app.config["SECURITY_TWO_FACTOR_LOGIN_VALIDITY"] == timedelta(weeks=1)
    assert app.config["SECURITY_LOGIN_WITHIN"] is None


@pytest.mark.parametrize(
    "value, error",
    [
        ("10 per minute; 100 per hour", "holds 2 rate limits"),
        ("10 per fortnight", "not a valid rate limit"),
    ],
)
def test_check_rate_limit_settings_refuses_what_is_not_one_limit(value, error):
    """A server-wide rate limit is refused at startup, naming the setting, unless it is one limit."""
    app = Flask(__name__)
    app.config["FLEXMEASURES_API_DEFAULT_RATE_LIMIT"] = "500 per minute"
    app.config["FLEXMEASURES_API_TRIGGER_RATE_LIMIT"] = value
    with pytest.raises(ValueError, match=error) as exc_info:
        check_rate_limit_settings(app)
    assert "FLEXMEASURES_API_TRIGGER_RATE_LIMIT" in str(exc_info.value)


def test_check_rate_limit_settings_accepts_the_defaults():
    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    check_rate_limit_settings(app)


def test_config_warnings_flag_unset_trusted_hosts():
    """An unset TRUSTED_HOSTS is reported, since it leaves generated URLs poisonable."""
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = None
    missing_settings, config_warnings = get_config_warnings(app)
    assert "TRUSTED_HOSTS" in missing_settings
    assert any("TRUSTED_HOSTS" in warning for warning in config_warnings)


def test_empty_trusted_hosts_still_warns():
    """An empty value must not pass as configured.

    Werkzeug trusts every host on an empty list, so leaving it empty would disable
    host validation while silencing the warning that says so.
    """
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ""  # e.g. TRUSTED_HOSTS= in a container env file.
    normalize_trusted_hosts(app)
    missing_settings, _ = get_config_warnings(app)
    assert "TRUSTED_HOSTS" in missing_settings


def test_development_config_trusts_loopback():
    """A dev server is reached over loopback, so it needs no TRUSTED_HOSTS warning."""
    app = Flask(__name__)
    app.config.from_object(DevelopmentConfig)
    missing_settings, _ = get_config_warnings(app)
    assert "TRUSTED_HOSTS" not in missing_settings

    normalize_trusted_hosts(app)
    for host in ("localhost:5000", "127.0.0.1", "app.localhost:5000"):
        assert host_is_trusted(host, app.config["TRUSTED_HOSTS"]), host
    # Other hosts are still rejected, so development resembles production.
    assert not host_is_trusted("evil.example", app.config["TRUSTED_HOSTS"])


@pytest.mark.xfail(
    strict=True,
    reason="Werkzeug 3.1.9 cuts each trusted host at its first colon, so no IPv6 address matches (https://github.com/pallets/werkzeug/issues/3312).",
)
def test_development_config_trusts_ipv6_loopback():
    """A dev server reached over IPv6 loopback is trusted, and other IPv6 hosts are not."""
    app = Flask(__name__)
    app.config.from_object(DevelopmentConfig)
    normalize_trusted_hosts(app)
    assert host_is_trusted("[::1]:5000", app.config["TRUSTED_HOSTS"])
    assert not host_is_trusted("[::2]:5000", app.config["TRUSTED_HOSTS"])


def test_production_config_does_not_trust_any_host():
    """Production must not get a default, so the warning fires until a host sets it."""
    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    assert app.config["TRUSTED_HOSTS"] is None
    missing_settings, _ = get_config_warnings(app)
    assert "TRUSTED_HOSTS" in missing_settings


def test_config_warnings_silent_when_trusted_hosts_is_set():
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ["flexmeasures.example.com"]
    missing_settings, config_warnings = get_config_warnings(app)
    assert "TRUSTED_HOSTS" not in missing_settings
    assert not any("TRUSTED_HOSTS" in warning for warning in config_warnings)


def test_configure_logging_keeps_loggers_that_already_exist(monkeypatch):
    """Loggers created before FlexMeasures configures logging should keep logging.

    Gunicorn creates its own before it preloads the app, and libraries such as RQ create theirs when they are imported.
    """
    import logging

    from flexmeasures.utils.config_utils import configure_logging

    # Use the real logging config, except for its file handler, so this test writes no log file.
    real_config = config_utils.flexmeasures_logging_config
    logging_config = {
        **real_config,
        "handlers": {"console": real_config["handlers"]["console"]},
        "root": {**real_config["root"], "handlers": ["console"]},
    }
    monkeypatch.setattr(config_utils, "flexmeasures_logging_config", logging_config)
    # Configuring logging replaces the root logger's handlers, so put back those the rest of the test session uses.
    root = logging.getLogger()
    root_handlers, root_level = root.handlers[:], root.level

    existing_logger = logging.getLogger("test.created.before.configure_logging")
    try:
        configure_logging()
        assert not existing_logger.disabled
    finally:
        root.handlers[:] = root_handlers
        root.setLevel(root_level)


def test_create_app_in_test_does_not_break_caplog(monkeypatch, caplog):
    """Building a custom app inside a test does not overwrite root logger handlers or break caplog."""
    import flexmeasures.ui
    from flexmeasures.app import create as create_app

    monkeypatch.setattr(flexmeasures.ui, "register_at", lambda app: None)
    custom_app = create_app(env="testing")
    assert custom_app.testing is True

    with caplog.at_level(logging.WARNING):
        logging.getLogger().warning("test warning after create_app")

    assert any(
        record.message == "test warning after create_app" for record in caplog.records
    )


def test_create_app_do_configure_logging_flag(monkeypatch):
    """create_app respects do_configure_logging."""
    import flexmeasures.ui
    from flexmeasures.app import create as create_app

    monkeypatch.setattr(flexmeasures.ui, "register_at", lambda app: None)
    called = []
    monkeypatch.setattr(
        "flexmeasures.utils.config_utils.configure_logging",
        lambda: called.append(True),
    )
    create_app(env="testing", do_configure_logging=False)
    assert not called


def test_flexmeasures_env_from_a_python_cfg_raises_no_dotenv_warning(
    tmp_path, monkeypatch, caplog
):
    """A flexmeasures.cfg is Python, so an import on its first line is fine, and should not set off python-dotenv's parse warning."""
    cfg = tmp_path / "flexmeasures.cfg"
    cfg.write_text(
        "from datetime import timedelta\n"
        "\n"
        'FLEXMEASURES_ENV = "staging"\n'
        "FLEXMEASURES_PLANNING_HORIZON = timedelta(days=2)\n"
        "FLEXMEASURES_PLUGINS = [\n"
        '    "/app/plugin",\n'
        "]\n"
    )
    monkeypatch.delenv("FLEXMEASURES_ENV", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    app = Flask("flexmeasures-test")

    with caplog.at_level(logging.DEBUG):
        assert config_utils.get_flexmeasures_env(app, str(cfg)) == "staging"
    assert not [r for r in caplog.records if r.name.startswith("dotenv")]


@pytest.mark.parametrize(
    "content, expected",
    [
        ('FLEXMEASURES_ENV = "production"\n', "production"),
        ("FLEXMEASURES_ENV: str = 'staging'\n", "staging"),
        # The last assignment wins, as it does when the file runs.
        (
            'FLEXMEASURES_ENV = "staging"\nFLEXMEASURES_ENV = "production"\n',
            "production",
        ),
        # Only a string literal counts: an expression is not evaluated, and is not mistaken for a string.
        ('import os\nFLEXMEASURES_ENV = os.environ.get("X", "staging")\n', None),
        ("SQLALCHEMY_DATABASE_URI = 'postgresql://x'\n", None),
        # A later assignment that is not a string literal undoes an earlier one, as it would when the file runs.
        (
            'import os\nFLEXMEASURES_ENV = "staging"\nFLEXMEASURES_ENV = os.environ.get("X", "production")\n',
            None,
        ),
        ("FLEXMEASURES_ENV = staging, but not Python\n", None),
        # A byte order mark, as some editors save one, and Windows line endings.
        (
            '\ufefffrom datetime import timedelta\r\nFLEXMEASURES_ENV = "staging"\r\n',
            "staging",
        ),
    ],
)
def test_read_flexmeasures_env_from_cfg(tmp_path, content, expected):
    cfg = tmp_path / "flexmeasures.cfg"
    cfg.write_bytes(content.encode("utf-8"))
    assert config_utils.read_flexmeasures_env_from_cfg(str(cfg)) == expected


@pytest.mark.parametrize(
    "content",
    [
        "FLEXMEASURES_ENV = staging, but not Python\n",
        'FLEXMEASURES_ENV = "staging"\nFLEXMEASURES_ENV = "staging" if True else "production"\n',
    ],
)
def test_read_flexmeasures_env_from_cfg_warns_when_it_cannot_tell(
    tmp_path, caplog, content
):
    """When the cfg exists, but does not plainly say which environment to run in, say so, rather than silently falling back to the default."""
    cfg = tmp_path / "flexmeasures.cfg"
    cfg.write_text(content)
    with caplog.at_level(logging.WARNING, logger=config_utils.logger.name):
        assert config_utils.read_flexmeasures_env_from_cfg(str(cfg)) is None
    assert any(
        r.name == config_utils.logger.name and str(cfg) in r.getMessage()
        for r in caplog.records
    )


def test_read_flexmeasures_env_from_cfg_does_not_warn_about_a_plain_cfg(
    tmp_path, caplog
):
    cfg = tmp_path / "flexmeasures.cfg"
    cfg.write_text('import os\nFLEXMEASURES_ENV = "staging"\n')
    with caplog.at_level(logging.WARNING, logger=config_utils.logger.name):
        assert config_utils.read_flexmeasures_env_from_cfg(str(cfg)) == "staging"
    assert not caplog.records


def test_read_flexmeasures_env_from_missing_cfg(tmp_path):
    assert config_utils.read_flexmeasures_env_from_cfg(None) is None
    assert (
        config_utils.read_flexmeasures_env_from_cfg(str(tmp_path / "missing.cfg"))
        is None
    )


def test_check_connectors_refuses_to_start_on_a_bad_setting(capsys):
    app = Flask("check-connectors")
    app.config["FLEXMEASURES_CONNECTORS"] = [
        {"name": "Lab", "admin_url": "http://cem.local/admin"}
    ]
    with pytest.raises(SystemExit) as info:
        config_utils.check_connectors(app)
    assert info.value.code == 2
    assert "Invalid FLEXMEASURES_CONNECTORS setting" in capsys.readouterr().out
    app.config["FLEXMEASURES_CONNECTORS"] = [
        {"name": "Lab", "admin_url": "https://cem.local/admin"}
    ]
    config_utils.check_connectors(app)
