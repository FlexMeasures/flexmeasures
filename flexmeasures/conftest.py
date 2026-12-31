from __future__ import annotations

import os
import sys
import builtins
import warnings
import pytest
import pytz
from random import random, seed
from datetime import datetime, timedelta
from sqlalchemy import Integer, delete, func, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from isodate import parse_duration
import pandas as pd
import numpy as np
from flask import Flask, request, jsonify, g
from flask.testing import FlaskCliRunner
from flask_sqlalchemy import SQLAlchemy
from flask_security import roles_accepted, SQLAlchemySessionUserDatastore, hash_password
from timely_beliefs.sensors.func_store.knowledge_horizons import x_days_ago_at_y_oclock
from werkzeug.exceptions import (
    InternalServerError,
    BadRequest,
    Unauthorized,
    Forbidden,
    Gone,
)

from flexmeasures.app import create as create_app
from flexmeasures.auth.policy import (
    ACCOUNT_DATA_INTEGRATOR_ROLE,
    ACCOUNT_MEMBER_ROLE,
    ACCOUNT_READER_ROLE,
    ADMIN_ROLE,
    ADMIN_READER_ROLE,
    CONSULTANCY_ACCOUNT_ROLE,
)
from passlib.totp import TOTP
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.generic_assets import GenericAssetType, GenericAsset
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.planning.utils import initialize_index
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.user import User, Role, Account, AccountRole

from flexmeasures.utils.config_defaults import TestingConfig
from flexmeasures.utils.time_utils import as_server_time, server_now

from flexmeasures import Asset

"""
Useful things for all tests.

# App

One application is made per test session.
With pytest-xdist (`pytest -n 4 --dist loadfile`), each worker is a session of its own, with a database of its own (see use_worker_database).

# Database

The schema is created once per session (see get_test_schema); the tables are emptied per test (use fresh_db) or per module (use db).
Having tests inside a module share a database makes those tests faster.
Tests that use fresh_db should be put in a separate module to avoid clashing with the module scoped test db.
For example:
- test_api_v1_1.py contains tests that share a module scoped database
- test_api_v1_1_fresh_db.py contains tests that each get a fresh function-scoped database
Further speed-up may be possible by defining a "package" scoped or even "session" scoped database,
but then tests in different modules need to share data and data modifications can lead to tricky debugging.

# Data

Various fixture below set up data that many tests use.
In case a test needs to use such data with a fresh test database,
that test should also use a fixture that requires the fresh_db.
Such fixtures can be recognised by having fresh_db appended to their name.
"""


class CustomFlaskCliRunner(FlaskCliRunner):
    """A CLI test runner that lets exceptions propagate instead of catching them.

    This makes test failures more informative: instead of seeing only a non-zero
    exit code, the full exception with traceback is shown directly.
    """

    def invoke(self, *args, **kwargs):
        kwargs.setdefault("catch_exceptions", False)
        return super().invoke(*args, **kwargs)


def use_worker_database():
    """Give each pytest-xdist worker a database of its own, as tests empty the tables they share.

    The worker's name is added to the name of the test database, for instance flexmeasures_test_gw0.
    These databases need to exist (see the testing section of the developer docs).
    Without pytest-xdist, this does nothing.
    """
    worker = os.getenv("PYTEST_XDIST_WORKER")
    if worker is None:
        return
    uri = (
        os.getenv("SQLALCHEMY_TEST_DATABASE_URI")
        or TestingConfig.SQLALCHEMY_DATABASE_URI
    )
    worker_uri = make_url(uri)
    worker_uri = worker_uri.set(database=f"{worker_uri.database}_{worker}")
    os.environ["SQLALCHEMY_TEST_DATABASE_URI"] = worker_uri.render_as_string(
        hide_password=False
    )


@pytest.fixture(scope="session")
def app():
    print("APP FIXTURE")
    use_worker_database()
    test_app = create_app(env="testing")
    test_app.test_cli_runner_class = CustomFlaskCliRunner

    with test_app.app_context():
        yield test_app

    print("DONE WITH APP FIXTURE")


# Authentication state that flask-login and flask-security cache on the app context's `g`.
# The app fixture holds one app context open for the whole session, so anything left here is visible to later tests.
# The keys must be cleared together: flask-security's request loader short-circuits on `fs_authn_via` and then returns `g._login_user` unguarded, so clearing only one of them makes the next token-authenticated request raise AttributeError.
CACHED_AUTH_STATE_KEYS = ("_login_user", "fs_authn_via", "fs_paa", "csrf_valid")


@pytest.fixture(autouse=True)
def clear_flask_login_cache(app):
    """Prevent cached authentication state from leaking between tests."""
    yield
    for key in CACHED_AUTH_STATE_KEYS:
        g.pop(key, None)


test_schema_key = pytest.StashKey[SQLAlchemy]()


def get_test_schema(app: Flask, request: pytest.FixtureRequest) -> SQLAlchemy:
    """Create the database schema the first time a test session asks for it, and drop it when the session ends.

    `db` and `fresh_db` empty its tables, which is cheaper than recreating the schema per module or per test.
    This is a function rather than a session fixture of its own,
    so that plugins which import only `db` and `fresh_db` from this module keep working.
    """
    if test_schema_key in request.config.stash:
        return request.config.stash[test_schema_key]

    print("DB FIXTURE")
    # _db is a SQLAlchemy DB instance
    from flexmeasures.data import db as _db

    _db.app = app
    with app.app_context():
        _db.drop_all()
        _db.create_all()

    def drop_test_schema():
        print("DB FIXTURE CLEANUP")
        with app.app_context():
            # Explicitly close DB connection
            _db.session.close()
            _db.drop_all()

    request.config.add_cleanup(drop_test_schema)
    request.config.stash[test_schema_key] = _db
    return _db


@pytest.fixture(scope="module")
def db(app, request):
    """Empty test db (and Redis) per module."""
    empty_test_redis(app)
    return truncate_test_db(get_test_schema(app, request))


@pytest.fixture(scope="function")
def fresh_db(app, request):
    """Empty test db (and Redis) per function."""
    empty_test_redis(app)
    return truncate_test_db(get_test_schema(app, request))


def empty_test_redis(app: Flask):
    """Forget the jobs of earlier tests, whenever the test database starts from blank.

    Emptying the database restarts its ids, so jobs indexed under, say, an earlier sensor 1 would otherwise show up as jobs of the new sensor 1.
    The Redis of a testing app is a fake one, which lives in the memory of the test process.
    """
    app.redis_connection.flushdb()


def truncate_test_db(_db: SQLAlchemy) -> SQLAlchemy:
    """Empty all tables, restart their sequences and clear the session, so that the next test starts from a blank database."""
    _db.session.rollback()
    tables = ", ".join(
        _db.engine.dialect.identifier_preparer.format_table(table)
        for table in _db.metadata.sorted_tables
    )
    _db.session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    _db.session.commit()
    _db.session.expunge_all()
    return _db


@pytest.fixture(scope="function")
def undo_new_rows(db):
    """Delete the rows a test adds to the database its module shares, also when the test fails halfway.

    Modules whose tests share one database (through `db`) and add rows to it can opt in with `pytestmark = pytest.mark.usefixtures("undo_new_rows")`.
    A row is new if its id is higher than its table's highest id before the test.
    Rows of tables without an id (such as beliefs and association tables) are deleted with the new rows they refer to.
    Changes to existing rows are left for the test itself to undo.
    """
    tables_with_ids = [
        table
        for table in db.metadata.sorted_tables
        if "id" in table.c
        and table.c.id.primary_key
        and isinstance(table.c.id.type, Integer)
    ]
    last_ids = {
        table: db.session.scalar(select(func.max(table.c.id))) or 0
        for table in tables_with_ids
    }

    yield

    db.session.rollback()
    for table in reversed(db.metadata.sorted_tables):
        if table in last_ids:
            new_rows = table.c.id > last_ids[table]
        else:
            references_to_new_rows = [
                foreign_key.parent > last_ids[foreign_key.column.table]
                for foreign_key in table.foreign_keys
                if foreign_key.column.table in last_ids
                and foreign_key.column.name == "id"
            ]
            if not references_to_new_rows:
                continue
            new_rows = or_(*references_to_new_rows)
        db.session.execute(delete(table).where(new_rows))
    db.session.commit()


@pytest.fixture(scope="module")
def setup_accounts(db) -> dict[str, Account]:
    accounts = create_test_accounts(db)
    db.session.commit()
    return accounts


@pytest.fixture(scope="function")
def setup_accounts_fresh_db(fresh_db) -> dict[str, Account]:
    return create_test_accounts(fresh_db)


def create_test_accounts(db) -> dict[str, Account]:
    prosumer_account_role = AccountRole(name="Prosumer", description="A Prosumer")
    prosumer_account = Account(
        name="Test Prosumer Account", account_roles=[prosumer_account_role]
    )
    db.session.add(prosumer_account)
    supplier_account_role = AccountRole(
        name="Supplier", description="A supplier trading on markets"
    )
    supplier_account = Account(
        name="Test Supplier Account", account_roles=[supplier_account_role]
    )
    db.session.add(supplier_account)
    dummy_account_role = AccountRole(
        name="Dummy", description="A role we haven't hardcoded anywhere"
    )
    dummy_account = Account(
        name="Test Dummy Account", account_roles=[dummy_account_role]
    )
    db.session.add(dummy_account)
    empty_account = Account(name="Test Empty Account")
    db.session.add(empty_account)
    multi_role_account = Account(
        name="Multi Role Account",
        account_roles=[
            prosumer_account_role,
            supplier_account_role,
            dummy_account_role,
        ],
    )
    db.session.add(multi_role_account)
    consultancy_account_role = AccountRole(
        name=CONSULTANCY_ACCOUNT_ROLE,
        description="Consultancy account that can create own client accounts",
    )
    # Create Consultancy and ConsultancyClient account.
    # The ConsultancyClient account needs the account id of the Consultancy account so the order is important.
    consultancy_account = Account(
        name="Test Consultancy Account",
        account_roles=[consultancy_account_role, consultancy_account_role],
    )
    db.session.add(consultancy_account)
    consultancy_client_account_role = AccountRole(
        name="ConsultancyClient",
        description="A client of a consultancy",
    )
    consultancy_account_id = (
        db.session.execute(select(Account).filter_by(name="Test Consultancy Account"))
        .scalar_one_or_none()
        .id
    )
    consultancy_client_account = Account(
        name="Test ConsultancyClient Account",
        account_roles=[consultancy_client_account_role],
        consultancy_account_id=consultancy_account_id,
    )
    db.session.add(consultancy_client_account)
    return dict(
        Prosumer=prosumer_account,
        Supplier=supplier_account,
        Dummy=dummy_account,
        Empty=empty_account,
        Multi=multi_role_account,
        Consultancy=consultancy_account,
        ConsultancyClient=consultancy_client_account,
    )


@pytest.fixture(scope="module")
def setup_roles_users(db, setup_accounts) -> dict[str, User]:
    users = create_roles_users(db, setup_accounts)
    db.session.commit()
    return users


@pytest.fixture(scope="function")
def setup_roles_users_fresh_db(fresh_db, setup_accounts_fresh_db) -> dict[str, User]:
    return create_roles_users(fresh_db, setup_accounts_fresh_db)


def create_roles_users(db, test_accounts) -> dict[str, User]:
    """Create a minimal set of roles and users"""
    user_datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    roles: dict[str, Role] = {}
    new_users: list[User] = []

    def add_user(
        username: str,
        email: str,
        account_name: str,
        password: str,
        user_roles: dict | None = None,
    ) -> User:
        """Like `flexmeasures.data.services.users.create_user`, without the flush and lookups per user that take most of the time; the audit log entries are added after one flush for all users."""
        # Like create_user, give account-member unless a narrower home role is given.
        role_specs = [user_roles] if user_roles else []
        if not {spec["name"] for spec in role_specs} & {
            ACCOUNT_READER_ROLE,
            ACCOUNT_DATA_INTEGRATOR_ROLE,
            ACCOUNT_MEMBER_ROLE,
        }:
            role_specs.insert(0, dict(name=ACCOUNT_MEMBER_ROLE))
        user_role = []
        for spec in role_specs:
            if spec["name"] not in roles:
                roles[spec["name"]] = user_datastore.create_role(**spec)
            user_role.append(roles[spec["name"]])
        user = user_datastore.create_user(
            username=username,
            email=email,
            password=hash_password(password),
            roles=user_role,
            account=next(a for a in test_accounts.values() if a.name == account_name),
            tf_totp_secret=TOTP.new().to_json(),
        )
        db.session.add(DataSource(user=user))
        return user

    # 3 Prosumer users: 2 plain ones, 1 account admin
    new_users.append(
        add_user(
            username="Test Prosumer User",
            email="test_prosumer_user@seita.nl",
            account_name=test_accounts["Prosumer"].name,
            password="testtest",
            # TODO: test some normal user roles later in our auth progress
            # user_roles=dict(name="", description=""),
        )
    )
    new_users.append(
        add_user(
            username="Test Prosumer User 2",
            email="test_prosumer_user_2@seita.nl",
            account_name=test_accounts["Prosumer"].name,
            password="testtest",
            user_roles=dict(name="account-admin", description="Admin for this account"),
        )
    )
    new_users.append(
        add_user(
            username="Test Another Plain Prosumer User",
            email="test_prosumer_user_3@seita.nl",
            account_name=test_accounts["Prosumer"].name,
            password="testtest",
        )
    )
    # A user on an account without any special rights
    new_users.append(
        add_user(
            username="Test Dummy User",
            email="test_dummy_user_3@seita.nl",
            account_name=test_accounts["Dummy"].name,
            password="testtest",
        )
    )
    # Account admin on dummy account
    new_users.append(
        add_user(
            username="Test Dummy Account Admin",
            email="test_dummy_account_admin@seita.nl",
            account_name=test_accounts["Dummy"].name,
            password="testtest",
            user_roles=dict(name="account-admin", description="Admin for this account"),
        )
    )
    # A supplier user
    new_users.append(
        add_user(
            username="Test Supplier User",
            email="test_supplier_user_4@seita.nl",
            account_name=test_accounts["Supplier"].name,
            password="testtest",
        )
    )
    # One platform admin
    new_users.append(
        add_user(
            username="Test Admin User",
            email="test_admin_user@seita.nl",
            account_name=test_accounts[
                "Dummy"
            ].name,  # the account does not give rights
            password="testtest",
            user_roles=dict(
                name=ADMIN_ROLE, description="A user who can do everything."
            ),
        )
    )
    # One platform admin reader
    new_users.append(
        add_user(
            username="Test Admin Reader User",
            email="test_admin_reader_user@seita.nl",
            account_name=test_accounts[
                "Dummy"
            ].name,  # the account does not give rights
            password="testtest",
            user_roles=dict(
                name=ADMIN_READER_ROLE, description="A user who can do everything."
            ),
        )
    )
    new_users.append(
        add_user(
            username="Test Consultant User",
            email="test_consultant@seita.nl",
            account_name=test_accounts["Consultancy"].name,
            password="testtest",
            user_roles=dict(name="consultant"),
        )
    )
    new_users.append(
        add_user(
            username="Test Consultant User without consultant role",
            email="test_consultancy_user_without_consultant_access@seita.nl",
            account_name=test_accounts["Consultancy"].name,
            password="testtest",
        )
    )
    # Consultancy client account user
    new_users.append(
        add_user(
            username="Test Consultancy Client User",
            email="test_consultant_client@seita.nl",
            account_name=test_accounts["ConsultancyClient"].name,
            password="testtest",
        )
    )
    # one flush gives the users and accounts their ids for the audit log entries
    db.session.flush()
    for user in new_users:
        db.session.add(
            AuditLog(
                event_datetime=server_now(),
                event=f"User {user.username} created",
                affected_user_id=user.id,
                affected_account_id=user.account_id,
            )
        )
    return {user.username: user.id for user in new_users}


@pytest.fixture(scope="module")
def setup_markets(db) -> dict[str, Sensor]:
    markets = create_test_markets(db)
    db.session.commit()
    return markets


@pytest.fixture(scope="function")
def setup_markets_fresh_db(fresh_db) -> dict[str, Sensor]:
    return create_test_markets(fresh_db)


def create_test_markets(db) -> dict[str, Sensor]:
    """Create the epex_da market."""

    day_ahead = GenericAssetType(
        name="day_ahead",
    )
    epex = GenericAsset(
        name="epex",
        generic_asset_type=day_ahead,
    )
    price_sensors = {}
    for sensor_name in ("epex_da", "epex_da_production"):
        price_sensor = Sensor(
            name=sensor_name,
            generic_asset=epex,
            event_resolution=timedelta(hours=1),
            unit="EUR/MWh",
            knowledge_horizon=(
                x_days_ago_at_y_oclock,
                {"x": 1, "y": 12, "z": "Europe/Paris"},
            ),
            attributes=dict(
                daily_seasonality=True,
                weekly_seasonality=True,
                yearly_seasonality=True,
            ),
        )
        db.session.add(price_sensor)
        price_sensors[sensor_name] = price_sensor
    db.session.flush()  # assign an id, so the markets can be used to set a consumption-price flex-context field on a GenericAsset
    return price_sensors


@pytest.fixture(scope="module")
def setup_sources(db) -> dict[str, DataSource]:
    sources = create_sources(db)
    db.session.commit()
    return sources


@pytest.fixture(scope="function")
def setup_sources_fresh_db(fresh_db) -> dict[str, DataSource]:
    return create_sources(fresh_db)


def create_sources(db) -> dict[str, DataSource]:
    seita_source = DataSource(name="Seita", type="demo script")
    db.session.add(seita_source)
    entsoe_source = DataSource(name="ENTSO-E", type="demo script")
    db.session.add(entsoe_source)
    dummy_schedule_source = DataSource(name="DummySchedule", type="scheduler")
    db.session.add(dummy_schedule_source)
    forecaster_source = DataSource(name="forecaster name", type="forecaster")
    db.session.add(forecaster_source)
    reporter_source = DataSource(name="reporter name", type="reporter")
    db.session.add(reporter_source)
    return {
        "Seita": seita_source,
        "ENTSO-E": entsoe_source,
        "DummySchedule": dummy_schedule_source,
        "forecaster": forecaster_source,
        "reporter": reporter_source,
    }


@pytest.fixture(scope="module")
def setup_generic_assets(
    db, setup_generic_asset_types, setup_accounts
) -> dict[str, GenericAsset]:
    """Make some generic assets used throughout."""
    generic_assets = create_generic_assets(
        db, setup_generic_asset_types, setup_accounts
    )
    db.session.commit()
    return generic_assets


@pytest.fixture(scope="function")
def setup_generic_assets_fresh_db(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
) -> dict[str, GenericAsset]:
    """Make some generic assets used throughout."""
    return create_generic_assets(
        fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
    )


def create_generic_assets(
    db, setup_generic_asset_types, setup_accounts
) -> dict[str, GenericAsset]:
    troposphere = GenericAsset(
        name="troposphere", generic_asset_type=setup_generic_asset_types["public_good"]
    )
    db.session.add(troposphere)
    test_battery = GenericAsset(
        name="Test grid connected battery storage",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        attributes={"some-attribute": "some-value", "sensors_to_show": [1, 2]},
    )
    db.session.add(test_battery)
    test_wind_turbine = GenericAsset(
        name="Test wind turbine",
        generic_asset_type=setup_generic_asset_types["wind"],
        owner=setup_accounts["Supplier"],
    )
    db.session.add(test_wind_turbine)
    test_consultancy_client_asset = GenericAsset(
        name="Test ConsultancyClient Asset",
        generic_asset_type=setup_generic_asset_types["wind"],
        owner=setup_accounts["ConsultancyClient"],
    )
    db.session.add(test_consultancy_client_asset)

    return dict(
        troposphere=troposphere,
        test_battery=test_battery,
        test_wind_turbine=test_wind_turbine,
        test_consultancy_client_asset=test_consultancy_client_asset,
    )


@pytest.fixture(scope="module")
def setup_generic_asset_types(db) -> dict[str, GenericAssetType]:
    """Make some generic asset types used throughout."""
    generic_asset_types = create_generic_asset_types(db)
    db.session.commit()
    return generic_asset_types


@pytest.fixture(scope="function")
def setup_generic_asset_types_fresh_db(fresh_db) -> dict[str, GenericAssetType]:
    """Make some generic asset types used throughout."""
    return create_generic_asset_types(fresh_db)


def create_generic_asset_types(db) -> dict[str, GenericAssetType]:
    public_good = GenericAssetType(
        name="public good",
    )
    db.session.add(public_good)
    solar = GenericAssetType(name="solar panel")
    db.session.add(solar)
    wind = GenericAssetType(name="wind turbine")
    db.session.add(wind)
    battery = db.session.execute(
        select(GenericAssetType).filter_by(name="battery")
    ).scalar_one_or_none()
    if (
        not battery
    ):  # legacy if-block, because create_test_battery_assets might have created it already - refactor!
        battery = GenericAssetType(name="battery")
    db.session.add(battery)
    weather_station = GenericAssetType(name="weather station")
    db.session.add(weather_station)
    return dict(
        public_good=public_good,
        solar=solar,
        wind=wind,
        battery=battery,
        weather_station=weather_station,
    )


@pytest.fixture(scope="module")
def setup_assets(
    db, setup_accounts, setup_markets, setup_sources, setup_generic_asset_types
) -> dict[str, GenericAsset]:
    return create_assets(
        db, setup_accounts, setup_markets, setup_sources, setup_generic_asset_types
    )


@pytest.fixture(scope="function")
def setup_assets_fresh_db(
    fresh_db,
    setup_accounts_fresh_db,
    setup_markets_fresh_db,
    setup_sources_fresh_db,
    setup_generic_asset_types_fresh_db,
) -> dict[str, GenericAsset]:
    return create_assets(
        fresh_db,
        setup_accounts_fresh_db,
        setup_markets_fresh_db,
        setup_sources_fresh_db,
        setup_generic_asset_types_fresh_db,
    )


def create_assets(
    db, setup_accounts, setup_markets, setup_sources, setup_asset_types
) -> dict[str, GenericAsset]:
    """Add assets with power sensors to known test accounts."""

    assets = []
    for asset_name in ["wind-asset-1", "wind-asset-2", "solar-asset-1"]:
        asset = GenericAsset(
            name=asset_name,
            generic_asset_type=(
                setup_asset_types["wind"]
                if "wind" in asset_name
                else setup_asset_types["solar"]
            ),
            owner=setup_accounts["Prosumer"],
            latitude=10,
            longitude=100,
            flex_context={
                "site-power-capacity": "1 MVA",
                "consumption-price": {"sensor": setup_markets["epex_da"].id},
            },
            # TODO: move attributes to flex model
            attributes=dict(
                min_soc_in_mwh=0,
                max_soc_in_mwh=0,
                is_producer=True,
                can_curtail=True,
            ),
        )
        sensor = Sensor(
            name="power",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
            attributes=dict(
                daily_seasonality=True,
                yearly_seasonality=True,
            ),
        )
        db.session.add(sensor)
        scc_sensor = Sensor(
            name="site-consumption-capacity",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        db.session.add(scc_sensor)
        cc_sensor = Sensor(
            name="consumption-capacity",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        db.session.add(cc_sensor)
        pc_sensor = Sensor(
            name="production-capacity",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        db.session.add(pc_sensor)
        db.session.flush()  # assign sensor IDs
        asset.flex_model["consumption-capacity"] = {"sensor": cc_sensor.id}
        asset.flex_model["production-capacity"] = {"sensor": pc_sensor.id}
        asset.flex_context["site-consumption-capacity"] = {"sensor": scc_sensor.id}
        assets.append(asset)

        # one day of test data (one complete sine curve)
        time_slots = pd.date_range(
            datetime(2015, 1, 1), datetime(2015, 1, 1, 23, 45), freq="15min"
        ).tz_localize("UTC")
        seed(42)  # ensure same results over different test runs
        add_beliefs(
            db=db,
            sensor=sensor,
            time_slots=time_slots,
            values=[
                random() * (1 + np.sin(x * 2 * np.pi / (4 * 24)))
                for x in range(len(time_slots))
            ],
            source=setup_sources["Seita"],
        )
    db.session.commit()
    return {asset.name: asset for asset in assets}


@pytest.fixture(scope="function")
def setup_probabilistic_beliefs(db, setup_markets, setup_sources) -> dict[str, dict]:
    """
    Make some probabilistic beliefs.

    :returns: the number of beliefs set up per sensor
    """
    sensor = setup_markets["epex_da"]
    source = setup_sources["ENTSO-E"]
    beliefs = [
        TimedBelief(
            sensor=sensor,
            source=source,
            event_value=19,
            event_start="2026-03-25 17:00+01",
            belief_horizon=timedelta(hours=0),
            cp=0.19,
        ),
        TimedBelief(
            sensor=sensor,
            source=source,
            event_value=50,
            event_start="2026-03-25 17:00+01",
            belief_horizon=timedelta(hours=0),
            cp=0.4,
        ),
    ]
    db.session.add_all(beliefs)
    return {sensor.name: {"sensor": sensor, "n_beliefs": len(beliefs)}}


@pytest.fixture(scope="module")
def setup_beliefs(db, setup_markets, setup_sources) -> int:
    """
    Make some beliefs.

    :returns: the number of beliefs set up
    """
    n_beliefs = create_beliefs(db, setup_markets, setup_sources)
    db.session.commit()
    return n_beliefs


@pytest.fixture(scope="function")
def setup_beliefs_fresh_db(
    fresh_db, setup_markets_fresh_db, setup_sources_fresh_db
) -> int:
    """
    Make some beliefs.

    :returns: the number of beliefs set up
    """
    return create_beliefs(fresh_db, setup_markets_fresh_db, setup_sources_fresh_db)


def create_beliefs(db: SQLAlchemy, setup_markets, setup_sources) -> int:
    """
    :returns: the number of beliefs set up
    """
    sensor = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da")
    ).scalar_one_or_none()
    beliefs = [
        TimedBelief(
            sensor=sensor,
            source=setup_sources["ENTSO-E"],
            event_value=21,
            event_start="2021-03-28 16:00+01",
            belief_horizon=timedelta(0),
        ),
        TimedBelief(
            sensor=sensor,
            source=setup_sources["ENTSO-E"],
            event_value=21,
            event_start="2021-03-28 17:00+01",
            belief_horizon=timedelta(0),
        ),
        TimedBelief(
            sensor=sensor,
            source=setup_sources["ENTSO-E"],
            event_value=20,
            event_start="2021-03-28 17:00+01",
            belief_horizon=timedelta(hours=2),
            cp=0.2,
        ),
        TimedBelief(
            sensor=sensor,
            source=setup_sources["ENTSO-E"],
            event_value=21,
            event_start="2021-03-28 17:00+01",
            belief_horizon=timedelta(hours=2),
            cp=0.5,
        ),
    ]
    db.session.add_all(beliefs)
    return len(beliefs)


@pytest.fixture(scope="module")
def add_market_prices(
    db: SQLAlchemy, setup_assets, setup_markets, setup_sources
) -> dict[str, Sensor]:
    return add_market_prices_common(db, setup_assets, setup_markets, setup_sources)


@pytest.fixture(scope="function")
def add_market_prices_fresh_db(
    fresh_db: SQLAlchemy,
    setup_assets_fresh_db,
    setup_markets_fresh_db,
    setup_sources_fresh_db,
) -> dict[str, Sensor]:
    return add_market_prices_common(
        fresh_db, setup_assets_fresh_db, setup_markets_fresh_db, setup_sources_fresh_db
    )


def add_market_prices_common(
    db: SQLAlchemy, setup_assets, setup_markets, setup_sources
) -> dict[str, Sensor]:
    """Add three days of market prices for the EPEX day-ahead market."""

    # one day of test data (one complete sine curve)
    time_slots = initialize_index(
        start=pd.Timestamp("2015-01-01").tz_localize("Europe/Amsterdam"),
        end=pd.Timestamp("2015-01-02").tz_localize("Europe/Amsterdam"),
        resolution="1h",
    )
    seed(42)  # ensure same results over different test runs
    add_beliefs(
        db=db,
        sensor=setup_markets["epex_da"],
        time_slots=time_slots,
        values=[
            random() * (1 + np.sin(x * 2 * np.pi / 24)) for x in range(len(time_slots))
        ],
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=setup_markets["epex_da_production"],
        time_slots=time_slots,
        values=[
            random() * (1 + np.sin(x * 2 * np.pi / 24)) for x in range(len(time_slots))
        ],
        source=setup_sources["Seita"],
    )

    # another day of test data (8 expensive hours, 8 cheap hours, and again 8 expensive hours)
    time_slots = initialize_index(
        start=pd.Timestamp("2015-01-02").tz_localize("Europe/Amsterdam"),
        end=pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam"),
        resolution="1h",
    )
    add_beliefs(
        db=db,
        sensor=setup_markets["epex_da"],
        time_slots=time_slots,
        values=[100] * 8 + [90] * 8 + [100] * 8,
        source=setup_sources["Seita"],
    )

    # the third day of test data (8 hours with negative prices, followed by 16 expensive hours)
    time_slots = initialize_index(
        start=pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam"),
        end=pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam"),
        resolution="1h",
    )

    # consumption prices
    add_beliefs(
        db=db,
        sensor=setup_markets["epex_da"],
        time_slots=time_slots,
        values=[-10] * 8 + [100] * 16,
        source=setup_sources["Seita"],
    )

    # production prices = consumption prices - 40
    add_beliefs(
        db=db,
        sensor=setup_markets["epex_da_production"],
        time_slots=time_slots,
        values=[-50] * 8 + [60] * 16,
        source=setup_sources["Seita"],
    )

    # consumption prices for staleness tests
    time_slots = initialize_index(
        start=pd.Timestamp("2016-01-01").tz_localize("Europe/Amsterdam"),
        end=pd.Timestamp("2016-01-03").tz_localize("Europe/Amsterdam"),
        resolution="1h",
    )
    values_today = [
        random() * (1 + np.sin(x * 2 * np.pi / 24)) for x in range(len(time_slots))
    ]

    today_beliefs = [
        TimedBelief(
            event_start=dt,
            belief_horizon=timedelta(hours=0),
            event_value=val,
            source=setup_sources["Seita"],
            sensor=setup_markets["epex_da"],
        )
        for dt, val in zip(time_slots, values_today)
    ]
    db.session.add_all(today_beliefs)

    today_forecaster_beliefs = [
        TimedBelief(
            event_start=dt,
            belief_horizon=timedelta(hours=0),
            event_value=val,
            source=setup_sources["forecaster"],
            sensor=setup_markets["epex_da"],
        )
        for dt, val in zip(time_slots, values_today)
    ]
    db.session.add_all(today_forecaster_beliefs)

    today_reporter_beliefs = [
        TimedBelief(
            event_start=dt,
            belief_horizon=timedelta(hours=0),
            event_value=val,
            source=setup_sources["reporter"],
            sensor=setup_markets["epex_da"],
        )
        for dt, val in zip(time_slots, values_today)
    ]
    db.session.add_all(today_reporter_beliefs)

    return {
        "epex_da": setup_markets["epex_da"],
        "epex_da_production": setup_markets["epex_da_production"],
    }


@pytest.fixture(scope="module")
def add_battery_assets(
    db: SQLAlchemy,
    setup_roles_users,
    setup_accounts,
    setup_markets,
    setup_generic_asset_types,
) -> dict[str, GenericAsset]:
    return create_test_battery_assets(
        db, setup_accounts, setup_markets, setup_generic_asset_types
    )


@pytest.fixture(scope="function")
def add_battery_assets_fresh_db(
    fresh_db,
    setup_roles_users_fresh_db,
    setup_accounts_fresh_db,
    setup_markets_fresh_db,
    setup_generic_asset_types_fresh_db,
) -> dict[str, GenericAsset]:
    return create_test_battery_assets(
        fresh_db,
        setup_accounts_fresh_db,
        setup_markets_fresh_db,
        setup_generic_asset_types_fresh_db,
    )


def create_test_battery_kWh_assets(
    db: SQLAlchemy, setup_accounts, setup_markets, generic_asset_types
) -> dict[str, GenericAsset]:
    """
    Add a battery asset, with consumption sensor and inflexible device sensor with MWh unit.
    """
    battery_type = generic_asset_types["battery"]

    test_battery = GenericAsset(
        name="Test battery",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=battery_type,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes={
            "max_soc_in_mwh": 5,
            "min_soc_in_mwh": 0,
            "soc-usage": "0 kW",
            "is_consumer": True,
            "is_producer": True,
            "can_curtail": True,
            "can_shift": True,
        },
    )
    test_battery_consumption_sensor = Sensor(
        name="consumption",
        generic_asset=test_battery,
        event_resolution=timedelta(minutes=15),
        unit="MWh",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    test_battery_inflexible_sensor = Sensor(
        name="inflexible-device",
        generic_asset=test_battery,
        event_resolution=timedelta(minutes=15),
        unit="MWh",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )

    db.session.add_all(
        [test_battery_consumption_sensor, test_battery_inflexible_sensor]
    )

    data_source = DataSource("source1")

    db.session.add(data_source)

    time_slots = pd.date_range(
        datetime(2015, 1, 1), datetime(2015, 1, 3, 23, 45), freq="15min"
    )

    values = [random() * (1 + np.sin(x / 15)) for x in range(len(time_slots))]

    beliefs = [
        TimedBelief(
            sensor=test_battery_inflexible_sensor,
            event_start=as_server_time(dt),
            event_value=val,
            belief_horizon=timedelta(minutes=15),
            source=data_source,
        )
        for dt, val in zip(time_slots, values)
    ]
    db.session.add_all(beliefs)

    db.session.commit()
    db.session.flush()

    return {
        "Test battery": test_battery,
    }


@pytest.fixture(scope="function")
def add_battery_kWh_assets_fresh_db(
    fresh_db,
    setup_roles_users_fresh_db,
    setup_accounts_fresh_db,
    setup_markets_fresh_db,
    setup_generic_asset_types_fresh_db,
) -> dict[str, GenericAsset]:
    return create_test_battery_kWh_assets(
        fresh_db,
        setup_accounts_fresh_db,
        setup_markets_fresh_db,
        setup_generic_asset_types_fresh_db,
    )


def create_test_battery_assets(
    db: SQLAlchemy, setup_accounts, setup_markets, generic_asset_types
) -> dict[str, GenericAsset]:
    """
    Add two battery assets, set their capacity values and their initial SOC.
    """
    building_type = GenericAssetType(name="building")
    db.session.add(building_type)
    test_building = GenericAsset(
        name="building",
        generic_asset_type=building_type,
        owner=setup_accounts["Prosumer"],
        flex_context={
            "site-power-capacity": "2 MVA",
        },
    )
    db.session.add(test_building)
    db.session.flush()

    battery_type = generic_asset_types["battery"]

    test_battery = GenericAsset(
        name="Test battery",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=battery_type,
        latitude=10,
        longitude=100,
        parent_asset_id=test_building.id,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes={
            "max_soc_in_mwh": 5,
            "min_soc_in_mwh": 0,
            "soc-usage": "0 kW",
            "is_consumer": True,
            "is_producer": True,
            "can_curtail": True,
            "can_shift": True,
        },
    )
    test_battery_sensor = Sensor(
        name="power",
        generic_asset=test_battery,
        event_resolution=timedelta(minutes=15),
        unit="MW",
        # TODO: move attributes to flex model or remove (?)
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(test_battery_sensor)

    test_battery_sensor_kw = Sensor(
        name="power (kW)",
        generic_asset=test_battery,
        event_resolution=timedelta(minutes=15),
        unit="kW",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(test_battery_sensor_kw)

    test_battery_sensor_kwh_1h = Sensor(
        name="energy (kWh)",
        generic_asset=test_battery,
        event_resolution=timedelta(hours=1),
        unit="kWh",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(test_battery_sensor_kwh_1h)

    test_battery_soc_sensor = Sensor(
        name="state of charge",
        generic_asset=test_battery,
        event_resolution=timedelta(minutes=0),
        unit="kWh",
    )
    db.session.add(test_battery_soc_sensor)

    test_battery_price_sensor = Sensor(
        name="consumption sensor",
        generic_asset=test_battery,
        event_resolution=timedelta(hours=1),
        unit="EUR/kWh",
    )
    db.session.add(test_battery_price_sensor)

    test_battery_cost_sensor = Sensor(
        name="cost sensor",
        generic_asset=test_battery,
        event_resolution=timedelta(hours=1),
        unit="EUR",
    )
    db.session.add(test_battery_cost_sensor)

    test_battery_no_prices = GenericAsset(
        name="Test battery with no known prices",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=battery_type,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=5,
            min_soc_in_mwh=0,
            is_consumer=True,
            is_producer=True,
            can_curtail=True,
            can_shift=True,
        ),
    )
    test_battery_sensor_no_prices = Sensor(
        name="power",
        generic_asset=test_battery_no_prices,
        event_resolution=timedelta(minutes=15),
        unit="MW",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(test_battery_sensor_no_prices)

    test_battery_dynamic_power_capacity = GenericAsset(
        name="Test battery with dynamic power capacity",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=battery_type,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "10 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        attributes=dict(
            max_soc_in_mwh=20,
            min_soc_in_mwh=0,
        ),
    )
    test_battery_dynamic_capacity_power_sensor = Sensor(
        name="power",
        generic_asset=test_battery_dynamic_power_capacity,
        event_resolution=timedelta(minutes=15),
        unit="MW",
        # TODO: move attributes to flex model
        attributes=dict(
            capacity_in_mw=10,
            production_capacity="8 MW",
            consumption_capacity="0.5 MW",
        ),
    )
    db.session.add(test_battery_dynamic_capacity_power_sensor)

    test_small_battery = GenericAsset(
        name="Test small battery",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=battery_type,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "10 kVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=0.01,
            min_soc_in_mwh=0,
            is_consumer=True,
            is_producer=True,
            can_curtail=True,
            can_shift=True,
        ),
    )

    test_battery_sensor_small = Sensor(
        name="power",
        generic_asset=test_small_battery,
        event_resolution=timedelta(minutes=15),
        unit="MW",
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(test_battery_sensor_small)

    db.session.flush()
    return {
        "Test building": test_building,
        "Test battery": test_battery,
        "Test battery with no known prices": test_battery_no_prices,
        "Test small battery": test_small_battery,
        "Test battery with dynamic power capacity": test_battery_dynamic_power_capacity,
    }


@pytest.fixture(scope="module")
def add_consultancy_assets(
    db: SQLAlchemy, setup_accounts, setup_generic_asset_types
) -> dict[str, GenericAsset]:
    """
    Add consultancy assets.
    """
    return create_test_consultancy_assets(db, setup_accounts, setup_generic_asset_types)


def create_test_consultancy_assets(
    db: SQLAlchemy, setup_accounts, generic_asset_types
) -> dict[str, GenericAsset]:
    """
    Add consultancy assets.
    """
    wind_type = generic_asset_types["wind"]

    test_wind_turbine = GenericAsset(
        name="Test wind turbine",
        owner=setup_accounts["ConsultancyClient"],
        generic_asset_type=wind_type,
        latitude=10,
        longitude=100,
    )
    db.session.add(test_wind_turbine)
    db.session.flush()

    test_wind_sensor = Sensor(
        name="wind speed tracker",
        generic_asset=test_wind_turbine,
        event_resolution=timedelta(minutes=15),
        unit="m/s",
    )

    db.session.add(test_wind_sensor)
    db.session.flush()

    return {
        "Test wind turbine": test_wind_turbine,
        "wind speed tracker": test_wind_sensor,
    }


@pytest.fixture(scope="module")
def add_charging_station_assets(
    db: SQLAlchemy, setup_accounts, setup_markets
) -> dict[str, GenericAsset]:
    return create_charging_station_assets(db, setup_accounts, setup_markets)


@pytest.fixture(scope="function")
def add_charging_station_assets_fresh_db(
    fresh_db: SQLAlchemy, setup_accounts_fresh_db, setup_markets_fresh_db
) -> dict[str, GenericAsset]:
    return create_charging_station_assets(
        fresh_db, setup_accounts_fresh_db, setup_markets_fresh_db
    )


def create_charging_station_assets(
    db: SQLAlchemy, setup_accounts, setup_markets
) -> dict[str, GenericAsset]:
    """Add uni- and bi-directional charging station assets, set their capacity value and their initial SOC."""
    oneway_evse = GenericAssetType(name="one-way_evse")
    twoway_evse = GenericAssetType(name="two-way_evse")
    charging_hub = GenericAssetType(name="charging_hub")

    charging_hub = GenericAsset(
        name="Test charging hub",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=charging_hub,
        latitude=10,
        longitude=100,
    )

    charging_station = GenericAsset(
        name="Test charging station",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=oneway_evse,
        parent_asset=charging_hub,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=5,
            min_soc_in_mwh=0,
            is_consumer=True,
            is_producer=False,
            can_curtail=True,
            can_shift=True,
        ),
    )
    charging_station_power_sensor = Sensor(
        name="power",
        generic_asset=charging_station,
        unit="MW",
        event_resolution=timedelta(minutes=15),
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(charging_station_power_sensor)

    bidirectional_charging_station = GenericAsset(
        name="Test charging station (bidirectional)",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=twoway_evse,
        parent_asset=charging_hub,
        latitude=10,
        longitude=100,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": setup_markets["epex_da"].id},
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=5,
            min_soc_in_mwh=0,
            is_consumer=True,
            is_producer=True,
            can_curtail=True,
            can_shift=True,
        ),
    )
    bidirectional_charging_station_power_sensor = Sensor(
        name="power",
        generic_asset=bidirectional_charging_station,
        unit="MW",
        event_resolution=timedelta(minutes=15),
        attributes=dict(
            daily_seasonality=True,
            weekly_seasonality=True,
            yearly_seasonality=True,
        ),
    )
    db.session.add(bidirectional_charging_station_power_sensor)
    bi_soc = Sensor(
        name="bi-soc",
        generic_asset=bidirectional_charging_station,
        unit="MWh",
        event_resolution=timedelta(minutes=0),
    )
    uni_soc = Sensor(
        name="uni-soc",
        generic_asset=charging_station,
        unit="MWh",
        event_resolution=timedelta(minutes=0),
    )
    db.session.add(bi_soc)
    db.session.add(uni_soc)
    db.session.flush()  # assign IDs, so tests don't depend on earlier tests flushing
    return {
        "Test charging station": charging_station,
        "Test charging station (bidirectional)": bidirectional_charging_station,
        "bi-soc": bi_soc,
        "uni-soc": uni_soc,
    }


@pytest.fixture(scope="module")
def add_assets_with_site_power_limits(
    db: SQLAlchemy, setup_accounts, setup_generic_asset_types
) -> dict[str, Sensor]:
    """
    Add two batteries with different site power constraints. The first defines a symmetric site-level power limit of 2 MW
    by setting the site-power-capacity on the asset db model. The second defines a 900 kW consumption limit and 750 kW production limit.
    In addition, the site-power-capacity is also defined to check the fallback strategy.
    """
    battery_symmetric_site_power_limit = GenericAsset(
        name="Battery (with symmetric site limits)",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=setup_generic_asset_types["battery"],
        flex_context={
            "site-power-capacity": "2 MVA",
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=5,
            min_soc_in_mwh=0,
        ),
    )
    battery_symmetric_power_sensor = Sensor(
        name="power",
        generic_asset=battery_symmetric_site_power_limit,
        unit="MW",
    )

    battery_asymmetric_site_power_limit = GenericAsset(
        name="Battery (with asymmetric site limits)",
        owner=setup_accounts["Prosumer"],
        generic_asset_type=setup_generic_asset_types["battery"],
        flex_context={
            "site-power-capacity": "2 MVA",
            "site-consumption-capacity": "900 kW",
            "site-production-capacity": "750 kW",
        },
        # TODO: move attributes to flex model
        attributes=dict(
            max_soc_in_mwh=5,
            min_soc_in_mwh=0,
        ),
    )
    battery_asymmetric_power_sensor = Sensor(
        name="power",
        generic_asset=battery_asymmetric_site_power_limit,
        unit="MW",
    )

    db.session.add_all(
        [battery_symmetric_power_sensor, battery_asymmetric_power_sensor]
    )
    db.session.flush()
    return {
        "Battery (with symmetric site limits)": battery_symmetric_power_sensor,
        "Battery (with asymmetric site limits)": battery_asymmetric_power_sensor,
    }


@pytest.fixture(scope="module")
def add_weather_sensors(db, setup_generic_asset_types) -> dict[str, Sensor]:
    return create_weather_sensors(db, setup_generic_asset_types)


@pytest.fixture(scope="function")
def add_weather_sensors_fresh_db(
    fresh_db, setup_generic_asset_types_fresh_db
) -> dict[str, Sensor]:
    return create_weather_sensors(fresh_db, setup_generic_asset_types_fresh_db)


def create_weather_sensors(db: SQLAlchemy, generic_asset_types) -> dict[str, Sensor]:
    """Add a weather station asset with two weather sensors."""

    weather_station = GenericAsset(
        name="Test weather station",
        generic_asset_type=generic_asset_types["weather_station"],
        latitude=33.4843866,
        longitude=126,
    )
    db.session.add(weather_station)

    wind_sensor = Sensor(
        name="wind speed",
        generic_asset=weather_station,
        event_resolution=timedelta(minutes=5),
        unit="m/s",
    )
    db.session.add(wind_sensor)

    temp_sensor = Sensor(
        name="temperature",
        generic_asset=weather_station,
        event_resolution=timedelta(minutes=5),
        unit="°C",
    )
    db.session.add(temp_sensor)
    return {"wind": wind_sensor, "temperature": temp_sensor, "asset": weather_station}


@pytest.fixture(scope="module")
def add_sensors(db: SQLAlchemy, setup_generic_assets):
    """Add some generic sensors."""
    height_sensor = Sensor(
        name="height", unit="m", generic_asset=setup_generic_assets["troposphere"]
    )
    db.session.add(height_sensor)
    return height_sensor


@pytest.fixture(scope="module")
def battery_soc_sensor(db: SQLAlchemy, setup_generic_assets):
    """Add a battery SOC sensor to the db."""
    return create_battery_soc_sensor(db, setup_generic_assets)


@pytest.fixture(scope="function")
def battery_soc_sensor_fresh_db(fresh_db: SQLAlchemy, setup_generic_assets_fresh_db):
    """Add a battery SOC sensor to the fresh db."""
    return create_battery_soc_sensor(fresh_db, setup_generic_assets_fresh_db)


def create_battery_soc_sensor(db: SQLAlchemy, setup_generic_assets):
    """Add a battery SOC sensor."""
    soc_sensor = Sensor(
        name="state of charge",
        unit="%",
        generic_asset=setup_generic_assets["test_battery"],
    )
    db.session.add(soc_sensor)
    return soc_sensor


@pytest.fixture
def run_as_cli(app, monkeypatch):
    """
    Use this to run your test as if it is run from the CLI.
    This is useful where some auth restrictions (e.g. for querying) are in place.
    FlexMeasures is more lenient with them if the CLI is running, as it considers
    the user a sysadmin.
    """
    monkeypatch.setitem(app.config, "PRETEND_RUNNING_AS_CLI", True)


@pytest.fixture(scope="function")
def clean_redis(app):
    failed = app.queues["forecasting"].failed_job_registry
    app.queues["forecasting"].empty()
    for job_id in failed.get_job_ids():
        failed.remove(app.queues["forecasting"].fetch_job(job_id))
    app.redis_connection.flushdb()


@pytest.fixture(scope="session", autouse=True)
def error_endpoints(app):
    """Adding endpoints for the test session, which can be used to generate errors.
    Adding endpoints only for testing can only be done *before* the first request
    so scope=session and autouse=True are required, as well as adding them in the top
    conftest module."""

    @app.route("/raise-error")
    def error_generator():
        if "type" in request.args:
            if request.args.get("type") == "server_error":
                raise InternalServerError("InternalServerError Test Message")
            if request.args.get("type") == "bad_request":
                raise BadRequest("BadRequest Test Message")
            if request.args.get("type") == "gone":
                raise Gone("Gone Test Message")
            if request.args.get("type") == "unauthorized":
                raise Unauthorized("Unauthorized Test Message")
            if request.args.get("type") == "forbidden":
                raise Forbidden("Forbidden Test Message")
            if request.args.get("type") == "database_error":
                # Not an HTTPException, and its code ("f405") is not an HTTP status.
                raise ProgrammingError(
                    "SELECT secret FROM account WHERE id = %(id)s",
                    {"id": "5"},
                    Exception("operator does not exist: integer = character varying"),
                )
        return jsonify({"message": "Nothing bad happened."}), 200

    @app.route("/protected-endpoint-only-for-admins")
    @roles_accepted(ADMIN_ROLE)
    def vips_only():
        return jsonify({"message": "Nothing bad happened."}), 200


@pytest.fixture(scope="module")
def capacity_sensors(db, add_battery_assets, setup_sources):
    battery = add_battery_assets["Test battery with dynamic power capacity"]
    production_capacity_sensor = Sensor(
        name="production capacity",
        generic_asset=battery,
        unit="kW",
        event_resolution="PT15M",
        attributes={"consumption_is_positive": True},
    )
    consumption_capacity_sensor = Sensor(
        name="consumption capacity",
        generic_asset=battery,
        unit="kW",
        event_resolution="PT15M",
        attributes={"consumption_is_positive": True},
    )

    power_capacity_sensor = Sensor(
        name="power capacity",
        generic_asset=battery,
        unit="kW",
        event_resolution="PT15M",
        attributes={"consumption_is_positive": True},
    )

    site_power_capacity_sensor = Sensor(
        name="site power capacity",
        generic_asset=battery,
        unit="kW",
        event_resolution="PT15M",
        attributes={"consumption_is_positive": True},
    )

    db.session.add_all(
        [
            production_capacity_sensor,
            consumption_capacity_sensor,
            site_power_capacity_sensor,
        ]
    )
    db.session.flush()

    time_slots = pd.date_range(
        datetime(2015, 1, 2), datetime(2015, 1, 2, 7, 45), freq="15min"
    ).tz_localize("Europe/Amsterdam")

    add_beliefs(
        db=db,
        sensor=production_capacity_sensor,
        time_slots=time_slots,
        values=[200] * 4 * 4 + [300] * 4 * 4,
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=consumption_capacity_sensor,
        time_slots=time_slots,
        values=[250] * 4 * 4 + [150] * 4 * 4,
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=power_capacity_sensor,
        time_slots=time_slots,
        values=[225] * 4 * 4 + [199] * 4 * 4,
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=site_power_capacity_sensor,
        time_slots=time_slots,
        values=[1300] * 4 * 4 + [1050] * 4 * 4,
        source=setup_sources["Seita"],
    )

    db.session.commit()

    time_slots = pd.date_range(
        datetime(2016, 1, 2), datetime(2016, 1, 2, 7, 45), freq="15min"
    ).tz_localize("Europe/Amsterdam")
    values = [250] * 4 * 4 + [150] * 4 * 4
    beliefs = [
        TimedBelief(
            event_start=dt,
            event_value=val,
            sensor=production_capacity_sensor,
            source=setup_sources["DummySchedule"],
            belief_time="2015-01-02T00:00+01",
        )
        for dt, val in zip(time_slots, values)
    ]
    db.session.add_all(beliefs)
    db.session.commit()

    yield dict(
        production=production_capacity_sensor,
        consumption=consumption_capacity_sensor,
        power_capacity=power_capacity_sensor,
        site_power_capacity=site_power_capacity_sensor,
    )


@pytest.fixture(scope="module")
def soc_sensors(db, add_battery_assets, setup_sources) -> tuple:
    """Add battery sensors for instantaneous soc-maxima (in kWh), soc-maxima (in MWh) and soc-targets (in MWh).

    The SoC values on each sensor linearly increase from 0 to 5 MWh.
    """
    battery = add_battery_assets["Test battery with dynamic power capacity"]

    soc_maxima = Sensor(
        name="soc_maxima",
        generic_asset=battery,
        unit="kWh",
        event_resolution=timedelta(0),
    )

    soc_minima = Sensor(
        name="soc_minima",
        generic_asset=battery,
        unit="MWh",
        event_resolution=timedelta(0),
    )

    soc_targets = Sensor(
        name="soc_targets",
        generic_asset=battery,
        unit="MWh",
        event_resolution=timedelta(0),
    )

    db.session.add_all([soc_maxima, soc_minima, soc_targets])
    db.session.flush()

    time_slots = pd.date_range(
        datetime(2015, 1, 1, 2), datetime(2015, 1, 2), freq="15min"
    ).tz_localize("Europe/Amsterdam")

    values = np.arange(len(time_slots)) / (len(time_slots) - 1)
    values = values * 5

    add_beliefs(
        db=db,
        sensor=soc_maxima,
        time_slots=time_slots,
        values=values * 1000,  # MWh -> kWh
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=soc_minima,
        time_slots=time_slots,
        values=values,
        source=setup_sources["Seita"],
    )

    add_beliefs(
        db=db,
        sensor=soc_targets,
        time_slots=time_slots,
        values=values,
        source=setup_sources["Seita"],
    )

    soc_schedule = pd.Series(data=values, index=time_slots)

    yield soc_maxima, soc_minima, soc_targets, soc_schedule


@pytest.fixture(scope="module")
def setup_multiple_sources(db, add_battery_assets):
    battery = add_battery_assets["Test battery with dynamic power capacity"]

    test_sensor = Sensor(
        name="test sensor",
        generic_asset=battery,
        unit="kW",
        event_resolution=timedelta(minutes=15),
    )

    s1 = DataSource(name="S1", type="type 1")
    s2 = DataSource(name="S2", type="type 2")
    s3 = DataSource(name="S3", type="type 3")

    db.session.add_all([s1, s2, s3, test_sensor])

    for s in [s1, s2]:
        add_beliefs(
            db=db,
            sensor=test_sensor,
            time_slots=[pd.Timestamp("2024-01-01T10:00:00+01:00")],
            values=[1],
            source=s,
        )

    add_beliefs(
        db=db,
        sensor=test_sensor,
        time_slots=[pd.Timestamp("2024-01-02T10:00:00+01:00")],
        values=[1],
        source=s3,
    )

    db.session.commit()

    return test_sensor, s1, s2, s3


@pytest.fixture(scope="module")
def setup_sources_with_accounts(db, add_battery_assets, setup_accounts):
    """Set up a sensor with beliefs from data sources that belong to different accounts.

    Returns a tuple of (sensor, source_account_a, source_account_b, source_no_account)
    where each source has beliefs at different time slots:
    - source_account_a: account "Prosumer", belief at 2024-02-01T10:00+01:00
    - source_account_b: account "Supplier", belief at 2024-02-01T11:00+01:00
    - source_no_account: no account, belief at 2024-02-01T12:00+01:00
    """
    battery = add_battery_assets["Test battery with dynamic power capacity"]

    test_sensor = Sensor(
        name="test sensor for account filtering",
        generic_asset=battery,
        unit="kW",
        event_resolution=timedelta(minutes=15),
    )
    db.session.add(test_sensor)

    source_account_a = DataSource(
        name="Source Account A",
        type="demo script",
        account_id=setup_accounts["Prosumer"].id,
    )
    source_account_b = DataSource(
        name="Source Account B",
        type="demo script",
        account_id=setup_accounts["Supplier"].id,
    )
    source_no_account = DataSource(
        name="Source No Account",
        type="demo script",
    )
    db.session.add_all([source_account_a, source_account_b, source_no_account])

    add_beliefs(
        db=db,
        sensor=test_sensor,
        time_slots=[pd.Timestamp("2024-02-01T10:00:00+01:00")],
        values=[1.0],
        source=source_account_a,
    )
    add_beliefs(
        db=db,
        sensor=test_sensor,
        time_slots=[pd.Timestamp("2024-02-01T11:00:00+01:00")],
        values=[2.0],
        source=source_account_b,
    )
    add_beliefs(
        db=db,
        sensor=test_sensor,
        time_slots=[pd.Timestamp("2024-02-01T12:00:00+01:00")],
        values=[3.0],
        source=source_no_account,
    )

    db.session.commit()

    return test_sensor, source_account_a, source_account_b, source_no_account


def add_beliefs(
    db,
    sensor: Sensor,
    time_slots: pd.DatetimeIndex,
    values: list[int | float] | np.ndarray,
    source: DataSource,
):
    beliefs = [
        TimedBelief(
            event_start=dt,
            belief_horizon=parse_duration("PT0M"),
            event_value=val,
            sensor=sensor,
            source=source,
        )
        for dt, val in zip(time_slots, values)
    ]
    db.session.add_all(beliefs)


@pytest.fixture(scope="function")
def setup_fresh_test_forecast_data(
    fresh_db,
    app,
) -> dict[str, Sensor]:
    return add_test_solar_sensor_and_irradiance_with_forecasts(fresh_db, empty=False)


@pytest.fixture(scope="function")
def setup_fresh_test_forecast_data_with_missing_data(
    fresh_db,
    app,
) -> dict[str, Sensor]:
    return add_test_solar_sensor_and_irradiance_with_forecasts(fresh_db, empty=True)


def add_test_solar_sensor_and_irradiance_with_forecasts(
    db: SQLAlchemy,
    empty: bool = False,
) -> dict[str, Sensor]:
    """7 days of test data (one complete sine curve) for two sensors and irradiance sensor has forecasts"""

    # Ensure DataSource and AssetType are persisted
    data_source = db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one_or_none()
    if not data_source:
        data_source = DataSource(name="Seita", type="demo script")
        db.session.add(data_source)

    asset_type = db.session.execute(
        select(GenericAssetType).filter_by(name="Site")
    ).scalar_one_or_none()
    if not asset_type:
        asset_type = GenericAssetType(name="Site")
        db.session.add(asset_type)

    db.session.flush()

    # Create asset and sensors
    asset = Asset(
        name="Test station farther away",
        generic_asset_type=asset_type,
        latitude=100,
        longitude=100,
    )
    db.session.add(asset)

    sensor_specs = {
        "irradiance-sensor": {
            "unit": "kW/m²",
            "multiplier": 600,
            "horizon": timedelta(hours=6),
            "resolution": timedelta(minutes=60),
        },
        "solar-sensor": {
            "unit": "kW",
            "multiplier": 1000,
            "horizon": timedelta(hours=0),
            "resolution": timedelta(minutes=60),
        },
        "solar-sensor-1": {
            "unit": "kW",
            "multiplier": 1000,
            "horizon": timedelta(hours=0),
            "resolution": timedelta(minutes=60),
        },
    }

    time_slots = pd.date_range(
        datetime(2025, 1, 1), datetime(2025, 1, 7, 23, 00), freq="60min"
    )

    sensors: dict[str, Sensor] = {}

    for name, config in sensor_specs.items():
        sensor = Sensor(
            name=name,
            generic_asset=asset,
            unit=config["unit"],
            event_resolution=config["resolution"],
        )
        db.session.add(sensor)

        random_seed = (
            42 if name == "irradiance-sensor" else 43
        )  # to keep solar-sensor and solar-sensor-1 values the same
        seed(random_seed)
        values = [
            random() * (1 + np.sin(x / 15)) * config["multiplier"]
            for x in range(len(time_slots))
        ]
        if empty:
            for i in range(0, len(values) // 2):
                values[i] = np.nan
        beliefs = [
            TimedBelief(
                sensor=sensor,
                event_start=as_server_time(dt),
                event_value=val,
                belief_horizon=config["horizon"],
                source=data_source,
            )
            for dt, val in zip(time_slots, values)
        ]
        db.session.add_all(beliefs)
        sensors[name] = sensor

    db.session.commit()
    return sensors


@pytest.fixture(scope="function")
def setup_fresh_test_forecast_data_with_anomalous_beliefs(
    fresh_db,
    app,
) -> dict[str, Sensor]:
    return add_test_sensor_with_anomalous_beliefs(fresh_db)


def add_test_sensor_with_anomalous_beliefs(
    db: SQLAlchemy,
) -> dict[str, Sensor]:
    """Sensor with two layers of beliefs: normal values recorded early, anomalous values recorded later.

    This fixture is designed for testing that the 'prior' parameter correctly restricts
    which beliefs are used by the forecasting pipeline.

    The sensor has 7 days of hourly data (Jan 1–7, 2025):
    - Phase 1 (normal): values = 50, belief_time = Dec 31, 2024 (known in advance)
    - Phase 2 (anomalous): values = 5000, belief_time = Jan 10, 2025 (late revision)

    When the forecasting pipeline is run with ``prior`` before Jan 10,
    only the normal beliefs (Phase 1) are used as input data.
    When run with ``prior`` after Jan 10, the anomalous beliefs (Phase 2)
    are selected as the most recent belief per event.
    """
    data_source = db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one_or_none()
    if not data_source:
        data_source = DataSource(name="Seita", type="demo script")
        db.session.add(data_source)

    asset_type = db.session.execute(
        select(GenericAssetType).filter_by(name="Site")
    ).scalar_one_or_none()
    if not asset_type:
        asset_type = GenericAssetType(name="Site")
        db.session.add(asset_type)

    db.session.flush()

    asset = Asset(
        name="Test station anomaly",
        generic_asset_type=asset_type,
        latitude=10,
        longitude=10,
    )
    db.session.add(asset)

    sensor = Sensor(
        name="anomaly-sensor",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(hours=1),
    )
    db.session.add(sensor)
    db.session.flush()

    time_slots = pd.date_range(
        datetime(2025, 1, 1), datetime(2025, 1, 7, 23, 0), freq="60min"
    )

    normal_value = 50.0
    anomalous_value = 5000.0

    # Phase 1: normal beliefs, recorded well before the events (Dec 31)
    early_belief_time = as_server_time(datetime(2024, 12, 31, 0, 0))
    phase1_beliefs = [
        TimedBelief(
            sensor=sensor,
            event_start=as_server_time(dt),
            event_value=normal_value,
            belief_time=early_belief_time,
            source=data_source,
        )
        for dt in time_slots
    ]
    db.session.add_all(phase1_beliefs)

    # Phase 2: anomalous beliefs, recorded after the events (Jan 10)
    late_belief_time = as_server_time(datetime(2025, 1, 10, 0, 0))
    phase2_beliefs = [
        TimedBelief(
            sensor=sensor,
            event_start=as_server_time(dt),
            event_value=anomalous_value,
            belief_time=late_belief_time,
            source=data_source,
        )
        for dt in time_slots
    ]
    db.session.add_all(phase2_beliefs)

    db.session.commit()
    return {"anomaly-sensor": sensor}


def _patch_server_now_in_module(module, module_name: str, value, originals: dict):
    """Patch server_now in a single module, remembering the original only the first
    time we patch it, so repeated freeze calls still restore the true original."""
    try:
        originals.setdefault(module_name, module.server_now)
        setattr(module, "server_now", lambda: value)
    except Exception:
        # skip modules that cannot be inspected or modified
        pass


def _patch_server_now_in_loaded_modules(value, originals: dict):
    """Patch server_now in all currently loaded FlexMeasures modules."""
    for module in list(sys.modules.values()):  # copy to avoid RuntimeError
        if not isinstance(module, type(sys)):  # skip placeholders
            continue
        name = getattr(module, "__name__", "")
        if name.startswith("flexmeasures") and hasattr(module, "server_now"):
            _patch_server_now_in_module(module, name, value, originals)


@pytest.fixture
def freeze_server_now():
    """
    Monkeypatch `server_now` in all currently loaded FlexMeasures modules that have it.

    Usage:
        def test_x(freeze_server_now):
            freeze_server_now(pd.Timestamp("2025-01-15T12:23:58+01"))
    """
    original_server_nows: dict = {}  # module name -> original server_now function
    original_import = builtins.__import__

    def _freeze(value: datetime | pd.Timestamp):
        if isinstance(value, pd.Timestamp):
            value = value.to_pydatetime()
        # Patch currently loaded FlexMeasures modules
        _patch_server_now_in_loaded_modules(value, original_server_nows)

        # Optionally, warn if new modules are imported later
        def import_hook(name, *args, **kwargs):
            mod = original_import(name, *args, **kwargs)
            mod_name = getattr(mod, "__name__", name)
            if hasattr(mod, "server_now") and mod_name not in original_server_nows:
                warnings.warn(
                    f"Module {name} imported after server_now was frozen; patching it now."
                )
                _patch_server_now_in_module(mod, mod_name, value, original_server_nows)
            return mod

        builtins.__import__ = import_hook

        return value

    yield _freeze

    # Cleanup: restore the original import function and unfreeze server_now in all
    # patched modules. Without this, the frozen clock leaks into every test that runs
    # afterwards in the same process (e.g. scheduling jobs then reuse the exact same
    # belief_time, causing unique-key violations on saving beliefs).
    builtins.__import__ = original_import
    for module_name, original_server_now in original_server_nows.items():
        module = sys.modules.get(module_name)
        if module is not None:
            try:
                setattr(module, "server_now", original_server_now)
            except Exception:
                pass


@pytest.fixture
def charge_hub_fresh_db(fresh_db, setup_accounts_fresh_db) -> dict[str, Sensor]:
    """A site with a charge point, owned by the Prosumer organisation, whose dashboard has the graphs a site with charge points gets.

    One belief per sensor (on 1 January 2015), so chart data shows which sensors were loaded.
    The departure sensor is also in a graph of its own,
    to check that the default chart keeps a session sensor it draws elsewhere.
    The Prices graph also holds a price sensor of another organisation's (non-public) asset,
    which the site's dashboard may not show, so its data should never be loaded or drawn.

    :returns: the site's sensors, by name (without the other organisation's sensor).
    """
    from flexmeasures.data.models.charts.chart_types import (
        CHARGE_POINT_ASSET_TYPE_NAME,
    )

    site_type = GenericAssetType(name="test_site_type_for_chart_sensors")
    charge_point_type = fresh_db.session.scalar(
        select(GenericAssetType).filter_by(name=CHARGE_POINT_ASSET_TYPE_NAME)
    ) or GenericAssetType(name=CHARGE_POINT_ASSET_TYPE_NAME)
    fresh_db.session.add_all([site_type, charge_point_type])
    site = GenericAsset(
        name="Test charge hub (chart sensors)",
        generic_asset_type=site_type,
        owner=setup_accounts_fresh_db["Prosumer"],
    )
    fresh_db.session.add(site)
    fresh_db.session.add(
        GenericAsset(
            name="Test charge point (chart sensors)",
            generic_asset_type=charge_point_type,
            parent_asset=site,
            owner=setup_accounts_fresh_db["Prosumer"],
        )
    )
    other_site = GenericAsset(
        name="Another organisation's site (chart sensors)",
        generic_asset_type=site_type,
        owner=setup_accounts_fresh_db["Supplier"],
    )
    fresh_db.session.add(other_site)
    fresh_db.session.flush()

    units = {
        "charge points power": "kW",
        "building power": "kW",
        "consumption price": "EUR/MWh",
        "temperature": "°C",
        "arrival": "s",
        "departure": "s",
        "plug in": "s",
    }
    sensors = {
        name: Sensor(
            name=name,
            unit=unit,
            event_resolution=timedelta(minutes=15),
            generic_asset=site,
        )
        for name, unit in units.items()
    }
    other_price = Sensor(
        name="other organisation's price",
        unit="EUR/MWh",
        event_resolution=timedelta(minutes=15),
        generic_asset=other_site,
    )
    fresh_db.session.add_all([*sensors.values(), other_price])
    fresh_db.session.flush()

    site.sensors_to_show = [
        {
            "title": "Power flow by type",
            "sensors": [
                sensors["charge points power"].id,
                sensors["building power"].id,
            ],
        },
        {
            "title": "Prices",
            "sensors": [sensors["consumption price"].id, other_price.id],
        },
        {"title": "Weather", "sensors": [sensors["temperature"].id]},
        {"title": "Departures", "sensors": [sensors["departure"].id]},
        {
            "title": "Charge Point sessions",
            "sensors": [
                sensors["arrival"].id,
                sensors["departure"].id,
                sensors["plug in"].id,
            ],
        },
    ]

    source = DataSource(name="test script", type="demo script")
    fresh_db.session.add(source)
    fresh_db.session.flush()
    for sensor in [*sensors.values(), other_price]:
        fresh_db.session.add(
            TimedBelief(
                sensor=sensor,
                event_start=datetime(2015, 1, 1, tzinfo=pytz.utc),
                event_value=1.0,
                belief_horizon=timedelta(0),
                source=source,
            )
        )
    fresh_db.session.commit()
    return sensors


@pytest.fixture
def plugin_asset_chart_type(app):
    """An asset chart type registered after the app was created, as a plugin would register one.

    It draws the default chart, and applies to assets with charge points, so the picker offers it on a site with charge points only.
    The registry is restored afterwards.
    """
    from flexmeasures.data.models.charts.belief_charts import (
        chart_for_multiple_sensors,
    )
    from flexmeasures.data.models.charts.chart_types import (
        ASSET_CHART_TYPES,
        LEGACY_ASSET_CHART_TYPE_NAMES,
        AssetChartType,
        default_layout,
        has_charge_points,
        register_asset_chart_type,
    )

    chart_type = register_asset_chart_type(
        AssetChartType(
            name="test-plugin-chart",
            label="Test plugin chart",
            description="the default chart, registered by a test plugin",
            applies_to=has_charge_points,
            layout=default_layout,
            builder=chart_for_multiple_sensors,
            legacy_name="test_plugin_chart",
        )
    )
    try:
        yield chart_type
    finally:
        ASSET_CHART_TYPES.pop(chart_type.name, None)
        LEGACY_ASSET_CHART_TYPE_NAMES.pop(chart_type.legacy_name, None)


@pytest.fixture
def plugin_sensor_chart_type(app):
    """A sensor chart type registered after the app was created, as a plugin would register one.

    It draws a bar chart, and applies to sensors named "power" only, so the sensor page offers it on those sensors only.
    The registry is restored afterwards.
    """
    from flexmeasures.data.models.charts.belief_charts import bar_chart
    from flexmeasures.data.models.charts.chart_types import (
        LEGACY_SENSOR_CHART_TYPE_NAMES,
        SENSOR_CHART_TYPES,
        SensorChartType,
        register_sensor_chart_type,
    )

    chart_type = register_sensor_chart_type(
        SensorChartType(
            name="test-plugin-sensor-chart",
            label="Test plugin sensor chart",
            description="a bar chart, registered by a test plugin",
            applies_to=lambda sensor: sensor.name == "power",
            builder=bar_chart,
            legacy_name="test_plugin_sensor_chart",
        )
    )
    try:
        yield chart_type
    finally:
        SENSOR_CHART_TYPES.pop(chart_type.name, None)
        LEGACY_SENSOR_CHART_TYPE_NAMES.pop(chart_type.legacy_name, None)


@pytest.fixture
def fake_connector_admin(requests_mock):
    """A fake connector daemon implementing the admin API contract, reachable through ``requests`` at its ``base_url``."""
    from flexmeasures.tests.fake_connector_admin import FakeConnectorAdmin

    return FakeConnectorAdmin(requests_mock)


@pytest.fixture
def connector_link_server(app, monkeypatch):
    """The test app served on a free local port in a thread, with FLEXMEASURES_CONNECTOR_LINK_ORIGIN pointing at it, so a connector can check in, which it does often.

    A thread rather than pytest-flask's live server (a process), so that both share the fake Redis and the database.
    Data the server should see must be committed.
    The API rate limiter is switched off: it is one object per process, and a test which creates an app of its own (test_job_utils) rebinds it to a real Redis,
    on which the server's requests would then hang.
    """
    import threading

    from werkzeug.serving import make_server

    from flexmeasures.api.common.rate_limiting import limiter

    monkeypatch.setattr(limiter, "enabled", False)

    server = make_server("127.0.0.1", 0, app, threaded=True)
    origin = f"http://127.0.0.1:{server.server_port}"
    previous = app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN")
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = origin
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_CONNECTOR_CHECK_IN_INTERVAL", timedelta(seconds=0.1)
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield origin
    server.shutdown()
    thread.join(5)
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = previous
