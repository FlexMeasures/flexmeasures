"""
Our configuration requirements and defaults

This can be adjusted per environment here.
Anything confidential should be handled outside of source control (e.g. a SECRET KEY file is generated on first install,
and confidential settings can be set via the <app-env>-conf.py file.
"""

from __future__ import annotations

from datetime import timedelta
import json
import logging


class CustomEncoder(json.JSONEncoder):
    def default(self, obj):
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        return super().default(obj)


class Config(object):
    """
    If there is a useful default value, set it here.
    Otherwise, set to None, so that it can be set either by subclasses or the env-specific config script.
    """

    DEBUG: bool = False
    LOGGING_LEVEL: int = logging.WARNING
    SECRET_KEY: str | None = None

    FLEXMEASURES_ENV_DEFAULT = "production"

    SQLALCHEMY_DATABASE_URI: str | None = None
    # https://stackoverflow.com/questions/33738467/how-do-i-know-if-i-can-disable-sqlalchemy-track-modifications
    SQLALCHEMY_TRACK_MODIFICATIONS: bool = False
    SQLALCHEMY_ENGINE_OPTIONS: dict = {
        "pool_recycle": 299,  # https://www.pythonanywhere.com/forums/topic/2599/
        "pool_size": 5,  # 5 is SQLAlchemy's default for the maximum number of permanent connections to keep
        "max_overflow": 10,  # 10 is SQLAlchemy's default for temporarily exceeding the pool_size if no connections are available
        # "pool_timeout": 20,
        "pool_pre_ping": True,  # https://docs.sqlalchemy.org/en/13/core/pooling.html#disconnect-handling-pessimistic
        "connect_args": {
            "options": "-c timezone=utc"
        },  # https://stackoverflow.com/a/59932909/13775459
    }

    MAIL_SERVER: str | None = "localhost"
    MAIL_PORT: int | None = 25
    MAIL_USE_TLS: bool | None = False
    MAIL_USE_SSL: bool | None = False
    MAIL_USERNAME: str | None = None
    MAIL_DEFAULT_SENDER = (
        "FlexMeasures",
        "no-reply@example.com",
    )  # tuple of name and email address
    MAIL_PASSWORD: str | None = None

    SECURITY_REGISTERABLE: bool = False
    SECURITY_LOGIN_USER_TEMPLATE: str = "admin/login_user.html"
    SECURITY_EMAIL_SUBJECT_PASSWORD_RESET: str = (
        "Password reset instructions for your FlexMeasures account."
    )
    SECURITY_EMAIL_SUBJECT_PASSWORD_NOTICE: str = (
        "Your FlexMeasures password has been reset."
    )
    SECURITY_FORGOT_PASSWORD_TEMPLATE: str = "admin/forgot_password.html"
    SECURITY_RECOVERABLE: bool = True
    # Answer login and password recovery requests alike, whether or not a user with the given email exists
    SECURITY_RETURN_GENERIC_RESPONSES: bool = True
    SECURITY_RESET_PASSWORD_TEMPLATE: str = "admin/reset_password.html"
    SECURITY_TOKEN_AUTHENTICATION_HEADER: str = "Authorization"
    SECURITY_TOKEN_MAX_AGE: int = 60 * 60 * 6  # six hours
    FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT: int = 1000
    # Seconds after a rotation in which the previous refresh token is accepted once more (0 disables this)
    FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD: int = 60
    # Browser cookies for UI sessions: not sent along with requests that other sites start (SameSite),
    # not readable by scripts (HttpOnly), and "remember me" lasts two weeks rather than Flask-Login's year.
    # Unless set by the host, they are Secure (HTTPS only) when FLEXMEASURES_FORCE_HTTPS is on (see resolve_cookie_security).
    SESSION_COOKIE_HTTPONLY: bool = True
    SESSION_COOKIE_SAMESITE: str | None = "Lax"
    SESSION_COOKIE_SECURE: bool | None = None
    REMEMBER_COOKIE_HTTPONLY: bool = True
    REMEMBER_COOKIE_SAMESITE: str | None = "Lax"
    REMEMBER_COOKIE_SECURE: bool | None = None
    REMEMBER_COOKIE_DURATION: timedelta = timedelta(days=14)
    SECURITY_TRACKABLE: bool = False  # this is more in line with modern privacy law
    SECURITY_PASSWORD_SALT: str | None = None
    # Minimum length of new passwords (Flask-Security's default is 8; ASVS level 2 asks for 12)
    SECURITY_PASSWORD_LENGTH_MIN: int = 12
    FLEXMEASURES_SECRETS_ENCRYPTION_KEYS: dict[str, str] | None = None

    # Two Factor Authentication
    SECURITY_TWO_FACTOR_ENABLED_METHODS = [
        "email"
    ]  # 'authenticator' will be made possible later
    SECURITY_TWO_FACTOR = False
    SECURITY_TOTP_SECRETS: dict | None = None
    SECURITY_TOTP_ISSUER = "FlexMeasures"
    SECURITY_TWO_FACTOR_ALWAYS_VALIDATE = (
        True  # False if you want to skip validation for testing
    )
    FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA: bool = (
        False  # allow /api/requestAuthToken by password alone for users with 2FA
    )
    SECURITY_TWO_FACTOR_LOGIN_VALIDITY = "1 week"  # Add this setting to validate 2FA for some time. Requires SECURITY_TWO_FACTOR_ALWAYS_VALIDATE set to False
    # Explicitly require POST for logout.
    SECURITY_LOGOUT_METHODS = ["POST"]
    SECURITY_TWO_FACTOR_VERIFY_CODE_TEMPLATE = "admin/two_factor_verify_code.html"
    # this default probably is not what you want (default sender is usually a no-reply address)
    SECURITY_TWO_FACTOR_RESCUE_MAIL = (
        MAIL_DEFAULT_SENDER[1]
        if isinstance(MAIL_DEFAULT_SENDER, tuple) and len(MAIL_DEFAULT_SENDER) > 1
        else None
    )

    # Hosts on which this platform is served, used by Flask to validate the Host header.
    # Leaving this unset means any Host header is accepted, which lets clients poison generated URLs.
    TRUSTED_HOSTS: list[str] | str | None = None  # str will be checked for commas.

    # Allowed cross-origins. Set to "*" to allow all. For development (e.g. javascript on localhost) you might use "null" here
    CORS_ORIGINS: list[str] | str = []
    # this can be a dict with all possible options as value per regex, see https://flask-cors.readthedocs.io/en/latest/configuration.html
    CORS_RESOURCES: dict | list | str = [r"/api/*"]
    CORS_SUPPORTS_CREDENTIALS: bool = True
    # Response headers that JavaScript on an allowed cross-origin may read: the ETag of an asset's or sensor's attributes, for If-Match on PATCH
    CORS_EXPOSE_HEADERS: list[str] | str = ["ETag"]

    MAPBOX_ACCESS_TOKEN: str | None = None

    RQ_DASHBOARD_POLL_INTERVAL: int = (
        3000  # Web interface poll period for updates in ms
    )
    # Set a custom encoder when rq-dashboard job metadata contains objects
    # that default JSON encoding cannot serialize.
    RQ_DASHBOARD_JSON_ENCODER: type[json.JSONEncoder] = CustomEncoder

    SENTRY_DSN: str | None = None
    # Place additional Sentry config here.
    # traces_sample_rate is for performance monitoring across all transactions,
    # you probably want to adjust this.
    FLEXMEASURES_SENTRY_CONFIG: dict = dict(traces_sample_rate=0.33)
    FLEXMEASURES_DO_NOT_SEND_NOTFOUND_TO_SENTRY: bool = True
    FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT: int | None = None
    FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS: list[str] = (
        []
    )  # Deprecated. Use FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS instead.
    FLEXMEASURES_MONITORING_MAIL_RECIPIENTS: list[str] = []
    # How long an automation run may execute before `flexmeasures monitor automations` reports it as stuck.
    FLEXMEASURES_MONITOR_AUTOMATIONS_STUCK_AFTER: timedelta = timedelta(hours=6)
    # How long the jobs of an automation run may wait for a worker before `flexmeasures monitor automations` reports that none started.
    FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER: timedelta = timedelta(
        minutes=30
    )
    # How long a run of an active automation may be due before `flexmeasures monitor automations` reports that no runner dispatched it.
    FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER: timedelta = timedelta(
        minutes=15
    )
    # Where this server is reached on the web, e.g. "https://ems.example.com", for links in emails sent outside of a request, such as monitoring digests.
    FLEXMEASURES_BASE_URL: str | None = None

    FLEXMEASURES_PLATFORM_NAME: str | list[str | tuple[str, list[str]]] = "FlexMeasures"
    FLEXMEASURES_MODE: str = ""
    FLEXMEASURES_SUPPORT_PAGE: str | None = None
    FLEXMEASURES_SIGNUP_PAGE: str | None = None
    FLEXMEASURES_TOS_PAGE: str | None = None
    FLEXMEASURES_ALLOW_DATA_OVERWRITE: bool = False
    FLEXMEASURES_TIMEZONE: str = "Asia/Seoul"
    FLEXMEASURES_HIDE_NAN_IN_UI: bool = False
    FLEXMEASURES_PUBLIC_DEMO_CREDENTIALS: tuple | None = None
    FLEXMEASURES_CREATE_TEMPLATE_ASSETS_ON_STARTUP: bool = True
    # Configuration used for entity addressing:
    # This setting contains the domain on which FlexMeasures runs
    # and the first month when the domain was under the current owner's administration
    FLEXMEASURES_HOSTS_AND_AUTH_START: dict[str, str] = {"flexmeasures.io": "2021-01"}
    FLEXMEASURES_PLUGINS: list[str] | str = []  # str will be checked for commas
    # Dotted import paths of callables to notify when a run of an automation flagged as critical fails.
    # See flexmeasures.data.services.automation_failure_hooks.
    # A plugin can register hooks instead, through its __automation_failure_hooks__.
    FLEXMEASURES_CRITICAL_AUTOMATION_FAILURE_HOOKS: list[str] | str = (
        []
    )  # str will be checked for commas
    # Connector daemons the UI manages through their admin API, see flexmeasures.utils.connector_admin
    FLEXMEASURES_CONNECTORS: list[dict] = []
    # The origin at which connectors reach this server, to pair, such as "https://flexmeasures.example.com"; without it, connectors cannot be registered.
    # It goes into every pairing proof, so a connector led to another origin cannot pair, see flexmeasures.data.services.connector_pairing
    FLEXMEASURES_CONNECTOR_LINK_ORIGIN: str | None = None
    # How long a paired connector's access token lasts unused, before the connector has to pair again with a new installation code;
    # each use restarts it, as for the API's refresh tokens (SECURITY_REFRESH_TOKEN_MAX_IDLE)
    FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE: timedelta = timedelta(days=7)
    # How often a paired connector checks in while nobody needs it, which is also how long an action on its page may have to wait for it;
    # see flexmeasures.utils.connector_check_in
    FLEXMEASURES_CONNECTOR_CHECK_IN_INTERVAL: timedelta = timedelta(seconds=10)
    FLEXMEASURES_PROFILE_REQUESTS: bool = False
    FLEXMEASURES_PROFILER_CONFIG: dict = dict(
        async_mode="disabled",
        interval=0.01,  # 10 ms sampling interval, enables coarse timer
        use_timing_thread=True,
    )
    FLEXMEASURES_DB_BACKUP_PATH: str = "migrations/dumps"
    FLEXMEASURES_MENU_LOGO_PATH: str = ""
    FLEXMEASURES_EXTRA_CSS_PATH: str = ""
    FLEXMEASURES_JSONEDITOR_THEME: str = "spectre"
    # Attribute keys the UI shows as tables of their own: by default, those of connectors named after the device protocol they speak.
    # Plugins add theirs (__attribute_namespaces__).
    FLEXMEASURES_ATTRIBUTE_NAMESPACES: list[str] = [
        "s2",
        "ocpp",
        "matter",
        "eebus",
        "modbus",
    ]
    FLEXMEASURES_ROOT_VIEW: str | list[str | tuple[str, list[str]]] = []
    FLEXMEASURES_MENU_LISTED_VIEWS: list[str | tuple[str, list[str]]] = [
        "dashboard",
    ]
    FLEXMEASURES_MENU_LISTED_VIEW_ICONS: dict[str, str] = {}
    FLEXMEASURES_MENU_LISTED_VIEW_TITLES: dict[str, str] = {}
    FLEXMEASURES_ASSET_TYPE_GROUPS = {
        "renewables": ["solar", "wind"],
        "EVSE": ["one-way_evse", "two-way_evse"],
    }  # how to group assets by asset types
    FLEXMEASURES_LP_SOLVER: str = "highspy"
    FLEXMEASURES_LP_SOLVER_OPTIONS: dict[str, str | int | float] = {}
    FLEXMEASURES_DEFAULT_JOB_TIMEOUT: timedelta = timedelta(seconds=180)
    FLEXMEASURES_JOB_TIMEOUT: dict[str, timedelta | str] = {}
    FLEXMEASURES_JOB_TTL: timedelta = timedelta(days=1)
    FLEXMEASURES_PLANNING_HORIZON: timedelta = timedelta(days=2)
    FLEXMEASURES_MAX_PLANNING_HORIZON: timedelta | int | None = (
        2520  # smallest number divisible by 1-10, which yields pleasant-looking durations for common sensor resolutions
    )
    FLEXMEASURES_PLANNING_TTL: timedelta = timedelta(
        days=7
    )  # Time to live for UDI event ids of successful scheduling jobs. Set a negative timedelta to persist forever.
    FLEXMEASURES_DEFAULT_DATASOURCE: str = "FlexMeasures"
    FLEXMEASURES_DEFAULT_BOUNDING_BOX: tuple[tuple, tuple] = (54, 2), (50.732, 7.808)
    FLEXMEASURES_JOB_CACHE_TTL: int = (
        3600  # Time to live for the job caching keys in seconds. Set a negative timedelta to persist forever.
    )
    FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES: int | None = (
        3.1 * 1024 * 1024
    )  # up to 3MB are allowed per request
    # Flask's limit on the body of any request (MAX_CONTENT_LENGTH) is not set here:
    # unless the host sets it, it is FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES (see resolve_max_content_length).
    FLEXMEASURES_MAX_REPEATED_SENSOR_VALUES: int | None = (
        100_000  # values that one request to repeat sensor data may expand to, such as a year of 15-minute values (about 35,000)
    )
    FLEXMEASURES_TASK_CHECK_AUTH_TOKEN: str | None = None
    FLEXMEASURES_REDIS_URL: str = "localhost"
    FLEXMEASURES_REDIS_PORT: int = 6379
    FLEXMEASURES_REDIS_DB_NR: int = 0  # Redis per default has 16 databases, [0-15]
    FLEXMEASURES_REDIS_PASSWORD: str | None = None
    # API rate limiting (see flexmeasures.api.common.rate_limiting)
    RATELIMIT_ENABLED: bool = (
        True  # Flask-Limiter's own switch, to turn off rate limiting altogether
    )
    FLEXMEASURES_API_DEFAULT_RATE_LIMIT: str = "500 per minute"
    FLEXMEASURES_UI_RATE_LIMIT: str = (
        "100 per minute"  # per user, for the API calls the UI makes with the user's session
    )
    FLEXMEASURES_API_TRIGGER_RATE_LIMIT: str = "10 per 5 minutes"
    # The shortest time between two runs of an automation that non-admins may set up through the API,
    # per automation type or the queue its jobs go to ("default" for types named neither way), or one timedelta for all types
    FLEXMEASURES_AUTOMATION_MIN_INTERVAL: dict[str, timedelta] | timedelta = {
        "default": timedelta(minutes=15),
        "scheduling": timedelta(minutes=15),
        "forecasting": timedelta(hours=1),
        "reporting": timedelta(minutes=15),
        "ingestion": timedelta(minutes=1),
    }
    # How long to keep the records of automation runs, per automation type or the queue its jobs go to ("default" for types named neither way), or one timedelta for all types.
    # None keeps them forever. `flexmeasures jobs run-automations` deletes older runs once an hour.
    FLEXMEASURES_AUTOMATION_DBLOGS_TTL: (
        dict[str, timedelta | None] | timedelta | None
    ) = {
        "default": timedelta(days=60),
        "scheduling": timedelta(days=90),
        "forecasting": timedelta(days=60),
        "reporting": timedelta(days=60),
        "ingestion": timedelta(days=14),
    }
    # Failed attempts to authenticate (wrong password or two-factor code) allowed per email address and client address (see flexmeasures.auth.login_throttling)
    FLEXMEASURES_AUTHENTICATION_FAILURE_LIMIT: str = "10 per 15 minutes"
    # ... and per email address from all client addresses together
    FLEXMEASURES_AUTHENTICATION_FAILURE_CEILING: str = "100 per hour"
    # Number of reverse proxies in front of FlexMeasures whose X-Forwarded-For entries are trusted for the client address
    FLEXMEASURES_TRUSTED_PROXIES: int = 0
    # Password recovery requests allowed per email address
    FLEXMEASURES_PASSWORD_RECOVERY_LIMIT: str = "5 per hour"
    # Deprecated, and ignored: triggers are always counted per account
    FLEXMEASURES_API_RATE_LIMIT_KEY: str = "account"
    # Versions of the UI's libraries to load instead of those in flexmeasures/ui/utils/vendor_assets.py
    FLEXMEASURES_JS_VERSIONS: dict = {}
    # Fetch the UI's libraries in the background, so FlexMeasures serves them itself rather than browsers loading them from CDNs
    FLEXMEASURES_FETCH_UI_LIBRARIES: bool = True
    FLEXMEASURES_JSON_COMPACT = False
    OPENAPI_VERSION = "3.1.2"
    JSON_SORT_KEYS = False

    FLEXMEASURES_FALLBACK_REDIRECT: bool = False
    FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION: dict[
        str, str
    ] = {}
    # QA-only override for exercising legacy clients without modifying assets.
    FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION: dict[str, str] = {}

    # Custom sunset switches
    FLEXMEASURES_API_SUNSET_ACTIVE: bool = (
        False  # if True, sunset endpoints return 410 (Gone) responses; if False, they return 404 (Not Found) responses or will work as before, depending on whether the current FlexMeasures version still contains the endpoint logic
    )
    FLEXMEASURES_API_SUNSET_DATE: str | None = None  # e.g. 2023-05-01
    FLEXMEASURES_API_SUNSET_LINK: str | None = (
        None  # e.g. https://flexmeasures.readthedocs.io/latest/api/introduction.html#deprecation-and-sunset
    )
    FLEXMEASURES_DEPRECATION_AND_SUNSET: dict = dict()

    # if True, all requests are forced to be via HTTPS.
    FLEXMEASURES_FORCE_HTTPS: bool = False
    # if True, the content could be accessed via HTTPS.
    FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY: bool = False
    # Headers added to every response (unless the response sets them itself). Set a header to None to leave it out.
    FLEXMEASURES_SECURITY_HEADERS: dict[str, str | None] = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Content-Security-Policy": "frame-ancestors 'self'",
        "Referrer-Policy": "strict-origin-when-cross-origin",
    }

    SECURITY_PASSWORD_CHECK_BREACHED = (
        "best-effort"  # will try to check https://api.pwnedpasswords.com
    )
    SECURITY_PASSWORD_BREACHED_COUNT = 3


#  names of settings which cannot be None
#  SECRET_KEY is also required but utils.secrets_utils.set_secret_key takes care of this better.
#  SECURITY_TOTP_SECRETS is also required but utils.secrets_utils.set_totp_secrets takes care of this better.
required: list[str] = ["SQLALCHEMY_DATABASE_URI"]

#  settings whose absence should trigger a warning
mail_warning = "Without complete mail settings, FlexMeasures will not be able to send mails to users, e.g. for password resets!"
redis_warning = "Without complete redis connection settings, FlexMeasures will not be able to run forecasting and scheduling job queues."
trusted_hosts_warning = "Without TRUSTED_HOSTS, FlexMeasures accepts any Host header, so clients can poison the URLs it generates, e.g. password reset links!"
warnable: dict[str, str] = {
    "TRUSTED_HOSTS": trusted_hosts_warning,
    "MAIL_SERVER": mail_warning,
    "MAIL_PORT": mail_warning,
    "MAIL_USE_TLS": mail_warning,
    "MAIL_USE_SSL": mail_warning,
    "MAIL_USERNAME": mail_warning,
    "MAIL_DEFAULT_SENDER": mail_warning,
    "MAIL_PASSWORD": mail_warning,
    "FLEXMEASURES_REDIS_URL": redis_warning,
    "FLEXMEASURES_REDIS_PORT": redis_warning,
    "FLEXMEASURES_REDIS_DB_NR": redis_warning,
    "FLEXMEASURES_REDIS_PASSWORD": redis_warning,
}


class ProductionConfig(Config):
    DEBUG: bool = False
    LOGGING_LEVEL: int = logging.ERROR


class StagingConfig(Config):
    DEBUG: bool = False
    LOGGING_LEVEL: int = logging.WARNING


class DevelopmentConfig(Config):
    DEBUG: bool = True
    LOGGING_LEVEL: int = logging.DEBUG
    # A dev server is not the target of host header poisoning, so warning about TRUSTED_HOSTS here would only be noise.
    # Trust the loopback names a dev server is normally reached by, and let developers extend this when they need to,
    # e.g. to reach the server from a phone on the LAN or through a tunnel.
    TRUSTED_HOSTS: list[str] | str | None = [
        "localhost",
        ".localhost",
        "127.0.0.1",
        "[::1]",
    ]
    SQLALCHEMY_ECHO: bool = False
    PROPAGATE_EXCEPTIONS: bool = True
    # PRESERVE_CONTEXT_ON_EXCEPTION: bool = False  # might need this to make our transaction handling work in debug mode
    FLEXMEASURES_MODE: str = "development"
    FLEXMEASURES_PROFILE_REQUESTS: bool = True


class TestingConfig(Config):
    DEBUG: bool = True  # this seems to be important for logging in, not sure why
    LOGGING_LEVEL: int = logging.INFO
    FLEXMEASURES_CREATE_TEMPLATE_ASSETS_ON_STARTUP: bool = False
    FLEXMEASURES_FETCH_UI_LIBRARIES: bool = False
    WTF_CSRF_ENABLED: bool = False  # also necessary for logging in during tests

    SECRET_KEY: str = "dummy-key-for-testing"
    SECURITY_PASSWORD_SALT: str = "$2b$19$abcdefghijklmnopqrstuv"
    SQLALCHEMY_DATABASE_URI: str = (
        "postgresql://flexmeasures_test:flexmeasures_test@localhost/flexmeasures_test"
    )
    # SQLALCHEMY_ECHO = True
    FLEXMEASURES_TASK_CHECK_AUTH_TOKEN: str = "test-task-check-token"

    # These can speed up tests due to less hashing work (I saw ~165s -> ~100s)
    # (via https://github.com/mattupstate/flask-security/issues/731#issuecomment-362186021)
    SECURITY_HASHING_SCHEMES: list[str] = ["hex_md5"]
    SECURITY_DEPRECATED_HASHING_SCHEMES: list[str] = []
    # Flask-Security's default password hash is argon2, which costs about 50 ms per hash, and tests create many users.
    # Keep argon2, with the minimum cost parameters (memory_cost must be at least 8 * parallelism).
    SECURITY_PASSWORD_HASH_PASSLIB_OPTIONS: dict[str, int] = {
        "argon2__time_cost": 1,
        "argon2__memory_cost": 8,
        "argon2__parallelism": 1,
    }
    FLEXMEASURES_MODE: str = "test"
    FLEXMEASURES_PLANNING_HORIZON: timedelta = timedelta(
        hours=2 * 24
    )  # if more than 2 days, consider setting up more days of price data for tests

    # The rate limiter stays initialized during tests (turning it on later is not possible),
    # but its limits are set so high that only the rate limiting tests, which lower them, will hit them.
    RATELIMIT_STORAGE_URI: str = "memory://"
    FLEXMEASURES_API_DEFAULT_RATE_LIMIT: str = "1000000 per hour"
    FLEXMEASURES_UI_RATE_LIMIT: str = "1000000 per hour"
    FLEXMEASURES_API_TRIGGER_RATE_LIMIT: str = "1000000 per hour"
    FLEXMEASURES_AUTHENTICATION_FAILURE_LIMIT: str = "1000000 per hour"
    FLEXMEASURES_AUTHENTICATION_FAILURE_CEILING: str = "1000000 per hour"
    FLEXMEASURES_PASSWORD_RECOVERY_LIMIT: str = "1000000 per hour"

    SECURITY_TWO_FACTOR = False  # disable 2FA
    SECURITY_TOTP_SECRETS = {"1": "00000000000000000000000000000000"}
    SECURITY_PASSWORD_CHECK_BREACHED = None  # disable breached password checking


class DocumentationConfig(Config):
    SECRET_KEY: str = "dummy-key-for-documentation"
    SQLALCHEMY_DATABASE_URI: str = "postgresql://dummy:uri@for/documentation"
    SECURITY_TOTP_SECRETS = {"1": "222222222222222222222222222222222"}
