from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import time

import pandas as pd
import pytest
import timely_beliefs as tb
from pytz import utc
from sqlalchemy import column, func, insert, inspect, literal, select, table, text, true
from sqlalchemy.schema import DropSchema

from flexmeasures.cli.tests.utils import check_command_ran_without_error
from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource, SensorDataSource
from flexmeasures.data.models.time_series import (
    Sensor,
    TimedBelief,
    create_sensor_data_source_trigger,
)
from flexmeasures.data.services import timescaledb
from flexmeasures.data.utils import save_to_db


@pytest.fixture(scope="function")
def plain_timed_belief_afterwards(fresh_db):
    """Give the rest of the test session a plain timed_belief table again, however the test left it.

    The test schema is shared by all tests in a session,
    and the only certain way back from a hypertable (or from a half-done way back) is recreating the table.
    Creating one table does not fire the metadata-wide event that installs the sensor_data_source trigger,
    so that is installed here, too.
    """
    yield
    fresh_db.session.rollback()
    with fresh_db.engine.begin() as connection:
        connection.execute(
            DropSchema(timescaledb.OLD_HYPERTABLE_SCHEMA, cascade=True, if_exists=True)
        )
        # Tests may have left views on it.
        connection.execute(text("DROP TABLE IF EXISTS timed_belief CASCADE"))
        TimedBelief.__table__.create(bind=connection)
        create_sensor_data_source_trigger(None, connection)
        # Converting must not make SQLAlchemy leave constraints out of tables it creates later in this process.
        timed_belief = inspect(connection)
        assert timed_belief.get_pk_constraint("timed_belief")["constrained_columns"]
        assert len(timed_belief.get_foreign_keys("timed_belief")) == 2


@pytest.fixture(scope="function")
def timescaledb_server(fresh_db):
    """Skip the test unless the test database server provides TimescaleDB."""
    if timescaledb.available_version(fresh_db.session) is None:
        pytest.skip("The test database server does not provide TimescaleDB.")


def _search(sensor_id: int) -> pd.DataFrame:
    return TimedBelief.search(
        sensor_id, event_starts_after=datetime(2023, 4, 1, tzinfo=utc)
    ).sort_index()


def _save_belief(
    sensor_id: int, source: DataSource, event_start: datetime, value: float
):
    """Save one belief, formed a day before the event, as the dummy data's beliefs are."""
    save_to_db(
        tb.BeliefsDataFrame(
            pd.DataFrame(
                dict(
                    event_start=[event_start],
                    belief_time=[datetime(2023, 4, 9, tzinfo=utc)],
                    event_value=[value],
                    source=[source],
                )
            ),
            sensor=db.session.get(Sensor, sensor_id),
        )
    )


def _chunk_time_interval(session) -> timedelta:
    dimensions = table(
        "dimensions",
        column("hypertable_name"),
        column("time_interval"),
        schema="timescaledb_information",
    )
    return session.execute(
        select(dimensions.c.time_interval).where(
            dimensions.c.hypertable_name == timescaledb.TABLE
        )
    ).scalar_one()


def _index_names(engine) -> set[str]:
    return {index["name"] for index in inspect(engine).get_indexes("timed_belief")}


def test_enable_timescaledb(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
):
    """Converting to a compressed hypertable changes how beliefs are stored, but not what queries return or whether they can be written."""
    from flexmeasures.cli.db_ops import enable_timescaledb

    sensor_id = setup_dummy_data_fresh_db[0]
    before = _search(sensor_id)
    assert len(before) == 200

    # The 200 hourly beliefs span 9 days, so daily chunks give several.
    # They are all from 2023, so compression after the default 30 days takes every chunk.
    result = app.test_cli_runner().invoke(
        enable_timescaledb, ["--force", "--chunk-time-interval", "1 day"]
    )
    check_command_ran_without_error(result)
    assert "Compressed 9 chunk(s) older than 30 days." in result.output
    assert timescaledb.is_hypertable(fresh_db.session)
    assert timescaledb.count_chunks(fresh_db.session) == 9
    assert timescaledb.compression_policy_age(fresh_db.session) == "30 days"
    # Only the indexes the data model declares, so `flexmeasures db migrate` has nothing to propose dropping.
    assert _index_names(fresh_db.engine) == {
        index.name for index in TimedBelief.__table__.indexes
    }
    pd.testing.assert_frame_equal(_search(sensor_id), before)

    # Running it again with the same age compresses nothing more, and says so.
    result = app.test_cli_runner().invoke(
        enable_timescaledb, ["--force", "--compress-after", "30 days"]
    )
    check_command_ran_without_error(result)
    assert "Compressed 0 chunk(s)" in result.output

    # Running it again with another age changes the policy, too.
    result = app.test_cli_runner().invoke(
        enable_timescaledb, ["--force", "--compress-after", "60 days"]
    )
    check_command_ran_without_error(result)
    assert timescaledb.compression_policy_age(fresh_db.session) == "60 days"

    # Running it again with another chunk time interval applies it to new chunks.
    result = app.test_cli_runner().invoke(
        enable_timescaledb, ["--force", "--chunk-time-interval", "2 days"]
    )
    check_command_ran_without_error(result)
    assert "existing chunks keep theirs" in result.output
    assert _chunk_time_interval(fresh_db.session) == timedelta(days=2)
    assert timescaledb.count_chunks(fresh_db.session) == 9
    pd.testing.assert_frame_equal(_search(sensor_id), before)

    # Compressed chunks still take late beliefs,
    # and the trigger that records which sources have data on which sensors still sees them.
    new_source = DataSource("source2")
    _save_belief(sensor_id, new_source, datetime(2023, 4, 10, tzinfo=utc), -1.0)
    fresh_db.session.commit()
    after = _search(sensor_id)
    assert len(after) == 201
    assert after.xs(new_source, level="source")["event_value"].item() == -1.0
    assert fresh_db.session.execute(
        select(SensorDataSource).filter_by(sensor_id=sensor_id, source_id=new_source.id)
    ).scalar_one_or_none()

    # And they take overwrites (upserts) of beliefs they hold.
    monkeypatch.setitem(app.config, "FLEXMEASURES_ALLOW_DATA_OVERWRITE", True)
    old_source = fresh_db.session.execute(
        select(DataSource).filter_by(name="source1")
    ).scalar_one()
    _save_belief(sensor_id, old_source, datetime(2023, 4, 10, tzinfo=utc), 1000.0)
    fresh_db.session.commit()
    after = _search(sensor_id)
    assert len(after) == 201
    assert after.xs(old_source, level="source")["event_value"].iloc[0] == 1000.0


def test_disable_timescaledb(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
):
    """Going back to a plain table keeps every belief, and gives the table its primary key, indexes, foreign keys and trigger again."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    sensor_id = setup_dummy_data_fresh_db[0]
    before = _search(sensor_id)
    plain_table = inspect(fresh_db.engine)
    plain_schema = dict(
        pk=plain_table.get_pk_constraint("timed_belief"),
        indexes=_index_names(fresh_db.engine),
        foreign_keys=plain_table.get_foreign_keys("timed_belief"),
    )
    check_command_ran_without_error(
        app.test_cli_runner().invoke(
            enable_timescaledb, ["--force", "--chunk-time-interval", "1 day"]
        )
    )

    result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])
    check_command_ran_without_error(result)
    # Nothing was added to the table, so there is nothing to recreate.
    assert "Save these statements" not in result.output
    assert "holding 400 beliefs" in result.output
    assert not timescaledb.is_hypertable(fresh_db.session)
    plain_table = inspect(fresh_db.engine)
    assert (
        dict(
            pk=plain_table.get_pk_constraint("timed_belief"),
            indexes=_index_names(fresh_db.engine),
            foreign_keys=plain_table.get_foreign_keys("timed_belief"),
        )
        == plain_schema
    )
    assert not plain_table.has_schema(timescaledb.OLD_HYPERTABLE_SCHEMA)
    pd.testing.assert_frame_equal(_search(sensor_id), before)

    new_source = DataSource("source2")
    _save_belief(sensor_id, new_source, datetime(2023, 4, 10, tzinfo=utc), -1.0)
    fresh_db.session.commit()
    assert fresh_db.session.execute(
        select(SensorDataSource).filter_by(sensor_id=sensor_id, source_id=new_source.id)
    ).scalar_one_or_none()

    # Once plain, there is nothing to undo.
    result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])
    check_command_ran_without_error(result)
    assert "not a hypertable" in result.output


def _wait_until_blocked(engine, pid: int, timeout: float = 10):
    """Wait until the given database connection is waiting for a lock that another connection holds."""
    deadline = time.monotonic() + timeout
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        while time.monotonic() < deadline:
            if connection.execute(select(func.pg_blocking_pids(pid))).scalar_one():
                return
            time.sleep(0.05)
    raise AssertionError(f"Connection {pid} was not blocked within {timeout} seconds.")


def test_disable_timescaledb_while_beliefs_are_read(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
):
    """A query that joins sensors to their beliefs during the conversion waits for it, rather than deadlocking with it."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    check_command_ran_without_error(
        app.test_cli_runner().invoke(
            enable_timescaledb, ["--force", "--chunk-time-interval", "1 day"]
        )
    )

    engine = fresh_db.engine
    install_trigger = timescaledb.create_sensor_data_source_trigger
    with engine.connect() as reader, ThreadPoolExecutor(max_workers=1) as executor:
        reader_pid = reader.execute(select(func.pg_backend_pid())).scalar_one()
        reader.rollback()
        reads = []

        def start_reading_then_install_trigger(*args):
            """Let the query start once the beliefs are copied, right before the hypertable is dropped."""
            reads.append(
                executor.submit(
                    lambda: reader.execute(
                        text(
                            "SELECT count(*) FROM sensor JOIN timed_belief ON timed_belief.sensor_id = sensor.id"
                        )
                    ).scalar_one()
                )
            )
            _wait_until_blocked(engine, reader_pid)
            install_trigger(*args)

        monkeypatch.setattr(
            timescaledb,
            "create_sensor_data_source_trigger",
            start_reading_then_install_trigger,
        )
        result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])

        check_command_ran_without_error(result)
        assert not timescaledb.is_hypertable(fresh_db.session)
        assert reads[0].result(timeout=10) == 400


@pytest.mark.parametrize("command", ["enable-timescaledb", "disable-timescaledb"])
@pytest.mark.parametrize(
    "use",
    [
        "SELECT 1 FROM timed_belief LIMIT 1",
        "UPDATE data_source SET model = 'new' WHERE name = 'source1'",
    ],
)
def test_converting_while_tables_are_in_use(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
    command,
    use,
):
    """If another connection keeps using one of the tables involved, converting gives up before it moves anything, and says what to do."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    disabling = command == "disable-timescaledb"
    if disabling:
        check_command_ran_without_error(
            app.test_cli_runner().invoke(enable_timescaledb, ["--force"])
        )
    fresh_db.session.rollback()
    monkeypatch.setattr(timescaledb, "LOCK_TIMEOUT", 0.2)

    with fresh_db.engine.connect() as other:
        # Were the command to wait for this connection after all, the server would end it, rather than let the test hang.
        other.execute(text("SET idle_in_transaction_session_timeout = '20s'"))
        other.execute(text(use))
        result = app.test_cli_runner().invoke(
            disable_timescaledb if disabling else enable_timescaledb, ["--force"]
        )

    assert result.exit_code != 0
    assert "Nothing was changed" in result.output
    assert "Stop the web server, workers and cron jobs" in result.output
    assert timescaledb.is_hypertable(fresh_db.session) == disabling


def test_waiting_for_tables_does_not_block_others(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
):
    """A transaction that has read beliefs can still read sensors while the command waits for it, so the two cannot deadlock."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    check_command_ran_without_error(
        app.test_cli_runner().invoke(enable_timescaledb, ["--force"])
    )
    fresh_db.session.rollback()

    with fresh_db.engine.connect() as reader:
        reader.execute(text("SET lock_timeout = '5s'"))
        reader.execute(text("SELECT 1 FROM timed_belief LIMIT 1"))
        attempts = []

        def finish_reading(seconds: float):
            """Go on with the reader's transaction once the command has found timed_belief in use."""
            attempts.append(seconds)
            if len(attempts) == 1:
                reader.execute(text("SELECT 1 FROM sensor LIMIT 1"))
                reader.commit()

        monkeypatch.setattr(timescaledb.time, "sleep", finish_reading)
        result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])

    check_command_ran_without_error(result)
    assert attempts
    assert not timescaledb.is_hypertable(fresh_db.session)


@pytest.mark.parametrize("has_beliefs", [True, False])
def test_disable_timescaledb_on_apache_edition(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
    has_beliefs,
):
    """Going back is refused where compressed beliefs cannot be read, even when forced, but not if nothing is compressed."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    if not has_beliefs:
        fresh_db.session.execute(text("DELETE FROM timed_belief"))
        fresh_db.session.commit()
    check_command_ran_without_error(
        app.test_cli_runner().invoke(enable_timescaledb, ["--force"])
    )
    monkeypatch.setattr(timescaledb, "supports_compression", lambda session: False)

    result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])

    assert timescaledb.is_hypertable(fresh_db.session) == has_beliefs
    if has_beliefs:
        assert result.exit_code != 0
        assert "Going back would lose that data" in result.output
        assert len(_search(setup_dummy_data_fresh_db[0])) == 200
    else:
        check_command_ran_without_error(result)
        assert "holding 0 beliefs" in result.output


def test_disable_timescaledb_refuses_to_drop_columns(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
):
    """Going back is refused if the hypertable has a column that the plain table would not get."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    fresh_db.session.execute(text("ALTER TABLE timed_belief ADD COLUMN remark text"))
    fresh_db.session.commit()
    check_command_ran_without_error(
        app.test_cli_runner().invoke(enable_timescaledb, ["--force"])
    )

    result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])

    assert result.exit_code != 0
    assert "whose data would be lost: remark" in result.output
    assert timescaledb.is_hypertable(fresh_db.session)


def test_going_back_needs_ownership_of_trigger_function(
    fresh_db, setup_dummy_data_fresh_db, timescaledb_server
):
    """A database user who may not replace the trigger's function hears so before the beliefs are copied."""
    session = fresh_db.session
    timescaledb.ensure_extension(session)
    timescaledb.check_can_go_back(session)
    session.execute(text("CREATE ROLE fm_test_not_the_owner"))
    session.execute(text("SET LOCAL ROLE fm_test_not_the_owner"))
    with pytest.raises(
        timescaledb.CannotGoBack, match="does not own the function record_sensor"
    ):
        timescaledb.check_can_go_back(session)
    session.rollback()


def test_disable_timescaledb_lists_what_it_drops(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
):
    """Whatever a host added to the table goes away with the hypertable, but the command prints working SQL to recreate it."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    session = fresh_db.session
    for statement in (
        "CREATE INDEX host_idx ON timed_belief (event_value)",
        # The same columns as an index in the data model, but only part of the rows.
        "CREATE INDEX host_partial_idx ON timed_belief (sensor_id, event_start) WHERE event_value > 0",
        "ALTER TABLE timed_belief ADD CONSTRAINT host_check CHECK (event_value > '-Infinity')",
        "CREATE TRIGGER host_trigger BEFORE UPDATE ON timed_belief"
        " FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()",
        "CREATE VIEW host_view AS SELECT sensor_id, event_value FROM timed_belief",
        "CREATE MATERIALIZED VIEW host_mview AS SELECT sensor_id, count(*) AS n FROM host_view GROUP BY sensor_id",
        "CREATE UNIQUE INDEX host_mview_idx ON host_mview (sensor_id)",
    ):
        session.execute(text(statement))
    session.commit()

    def host_objects() -> list[str]:
        """List the names of the host's objects that exist."""
        return sorted(
            session.scalars(
                text(
                    "SELECT relname FROM pg_class WHERE relname LIKE 'host%'"
                    " UNION ALL SELECT conname FROM pg_constraint"
                    " WHERE conrelid = 'timed_belief'::regclass AND conname LIKE 'host%'"
                    " UNION ALL SELECT tgname FROM pg_trigger"
                    " WHERE tgrelid = 'timed_belief'::regclass AND tgname LIKE 'host%'"
                )
            )
        )

    added = host_objects()
    assert len(added) == 7
    check_command_ran_without_error(
        app.test_cli_runner().invoke(enable_timescaledb, ["--force"])
    )
    assert host_objects() == added
    statements = timescaledb.objects_lost_by_going_back(session)
    assert len(statements) == 7

    result = app.test_cli_runner().invoke(disable_timescaledb, ["--force"])

    check_command_ran_without_error(result)
    assert host_objects() == []
    for statement in statements:
        assert statement in result.output
        session.execute(text(statement))
    assert host_objects() == added
    assert session.execute(text("SELECT sum(n) FROM host_mview")).scalar_one() == 400
    session.rollback()


def test_disable_timescaledb_leaves_compact_indexes(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
):
    """The indexes of the plain table, including its primary key, are as small as freshly built ones."""
    from flexmeasures.cli.db_ops import disable_timescaledb, enable_timescaledb

    # Enough beliefs for the indexes to span many pages.
    beliefs = TimedBelief.__table__
    shifts = func.generate_series(1, 50).table_valued("shift").render_derived()
    values = {c.name: c for c in beliefs.columns}
    values["belief_horizon"] = beliefs.c.belief_horizon + shifts.c.shift * literal(
        timedelta(minutes=1)
    )
    fresh_db.session.execute(
        insert(beliefs).from_select(
            list(values), select(*values.values()).join(shifts, true())
        )
    )
    fresh_db.session.commit()
    for command, options in (
        (enable_timescaledb, ["--force", "--chunk-time-interval", "1 day"]),
        (disable_timescaledb, ["--force"]),
    ):
        check_command_ran_without_error(app.test_cli_runner().invoke(command, options))

    def index_sizes() -> dict[str, int]:
        names = [*_index_names(fresh_db.engine), beliefs.primary_key.name]
        return {
            name: fresh_db.session.execute(
                select(func.pg_relation_size(name))
            ).scalar_one()
            for name in names
        }

    sizes = index_sizes()
    fresh_db.session.execute(text("REINDEX TABLE timed_belief"))
    assert sizes == index_sizes()


def test_enable_timescaledb_without_timescaledb(
    app, fresh_db, setup_dummy_data_fresh_db, monkeypatch
):
    """On a server without TimescaleDB, the command says so and leaves the table alone."""
    from flexmeasures.cli.db_ops import enable_timescaledb

    monkeypatch.setattr(timescaledb, "installed_version", lambda session: None)
    monkeypatch.setattr(timescaledb, "available_version", lambda session: None)

    result = app.test_cli_runner().invoke(enable_timescaledb, ["--force"])

    assert result.exit_code != 0
    assert "does not provide the timescaledb extension" in result.output
    assert len(_search(setup_dummy_data_fresh_db[0])) == 200


def test_enable_timescaledb_needs_2_19(app, fresh_db, monkeypatch):
    """Migrations can rebuild the primary key of a compressed hypertable only from TimescaleDB 2.19 on."""
    from flexmeasures.cli.db_ops import enable_timescaledb

    monkeypatch.setattr(timescaledb, "installed_version", lambda session: "2.18.2")

    result = app.test_cli_runner().invoke(enable_timescaledb, ["--force"])

    assert result.exit_code != 0
    assert (
        "TimescaleDB 2.18.2 is installed, but at least 2.19 is needed" in result.output
    )


@pytest.mark.parametrize(
    "mode, edition_compresses, message",
    [
        ("play", True, "This is a play server"),
        ("", False, "Apache-licensed edition of TimescaleDB, which cannot compress"),
    ],
)
def test_enable_timescaledb_refuses(
    app, fresh_db, monkeypatch, mode, edition_compresses, message
):
    """Converting is refused on a play server (unless forced), and on a TimescaleDB edition without compression."""
    from flexmeasures.cli.db_ops import enable_timescaledb

    monkeypatch.setitem(app.config, "FLEXMEASURES_MODE", mode)
    monkeypatch.setattr(timescaledb, "ensure_extension", lambda session: "2.22.1")
    monkeypatch.setattr(timescaledb, "installed_version", lambda session: None)
    monkeypatch.setattr(
        timescaledb, "supports_compression", lambda session: edition_compresses
    )
    converted = []
    monkeypatch.setattr(
        timescaledb,
        "convert_to_hypertable",
        lambda *args: converted.append(args),
    )

    result = app.test_cli_runner().invoke(enable_timescaledb, ["--no-force"])

    assert result.exit_code != 0
    assert message in result.output
    assert not converted


def test_beliefs_are_restored_without_a_search_path(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Inserting beliefs works with an empty search path, as pg_restore sets it, and still records their sources.

    pg_restore itself may not be installed where the tests run, so this takes the step in which it used to fail.
    CI runs the real thing in ci/check_dump_and_restore.sh.
    """
    session = fresh_db.session
    recorded = select(SensorDataSource.sensor_id, SensorDataSource.source_id)
    before = set(session.execute(recorded).all())
    assert before
    beliefs = session.execute(text("SELECT count(*) FROM timed_belief")).scalar_one()
    session.execute(
        text("CREATE TEMPORARY TABLE dumped_belief AS SELECT * FROM timed_belief")
    )
    session.execute(text("DELETE FROM timed_belief"))
    session.execute(text("DELETE FROM sensor_data_source"))

    session.execute(text("SET LOCAL search_path = ''"))
    session.execute(
        text("INSERT INTO public.timed_belief SELECT * FROM pg_temp.dumped_belief")
    )
    session.execute(text("SET LOCAL search_path TO DEFAULT"))

    restored = session.execute(text("SELECT count(*) FROM timed_belief")).scalar_one()
    assert restored == beliefs
    assert set(session.execute(recorded).all()) == before


@pytest.mark.parametrize("on_timescaledb", [True, False])
def test_dump_refuses_beliefs_on_timescaledb(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    timescaledb_server,
    plain_timed_belief_afterwards,
    monkeypatch,
    on_timescaledb,
):
    """A dump with only data would not bring beliefs in a hypertable back, so we say so when the dump is made, not when someone needs it.

    Having the extension is fine, as TimescaleDB's own Docker images install it into every new database.
    """
    from flexmeasures.cli import db_ops

    timescaledb.ensure_extension(fresh_db.session)
    if on_timescaledb:
        timescaledb.convert_to_hypertable(fresh_db.session, "7 days")
    fresh_db.session.commit()
    commands = []

    def fake_pg_dump(command, **kwargs):
        commands.append(command[0])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(db_ops.subprocess, "run", fake_pg_dump)
    result = app.test_cli_runner().invoke(db_ops.dump)

    if on_timescaledb:
        assert result.exit_code != 0
        assert "disable-timescaledb" in result.output
        assert "db dump unsuccessful" in result.output
        assert commands == []
    else:
        check_command_ran_without_error(result)
        assert commands == ["pg_dump"]


DATA_ONLY_CONTENTS = """;
; Archive created at 2026-12-30 09:00:00 UTC
;
4035; 0 24597 TABLE DATA public account fm-user
4036; 0 24598 TABLE DATA public alembic_version fm-user
4100; 0 0 SEQUENCE SET public account_id_seq fm-user
"""


@pytest.mark.parametrize(
    "contents, expected",
    [
        (
            DATA_ONLY_CONTENTS,
            DATA_ONLY_CONTENTS.replace("4036; 0", ";4036; 0"),
        ),
        # A dump with the structure is for an empty database, which has no record of its migrations yet.
        (
            DATA_ONLY_CONTENTS
            + "217; 1259 24598 TABLE public alembic_version fm-user\n",
            DATA_ONLY_CONTENTS
            + "217; 1259 24598 TABLE public alembic_version fm-user\n",
        ),
    ],
)
def test_restore_leaves_out_alembic_version(
    app, monkeypatch, tmp_path, contents, expected
):
    """The database being restored into keeps its own record of its migrations, if it has one."""
    from flexmeasures.cli import db_ops

    dump = tmp_path / "pgbackup.dump"
    dump.touch()
    used_lists = []

    def fake_pg_restore(command, **kwargs):
        assert command[0] == "pg_restore"
        if "--list" in command:
            return subprocess.CompletedProcess(command, 0, stdout=contents.encode())
        if "--table=alembic_version" in command:
            return subprocess.CompletedProcess(command, 0, stdout=b"")
        option = next(arg for arg in command if arg.startswith("--use-list="))
        used_lists.append(Path(option.removeprefix("--use-list=")).read_text())
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(db_ops.subprocess, "run", fake_pg_restore)
    result = app.test_cli_runner().invoke(db_ops.restore, [str(dump)])

    check_command_ran_without_error(result)
    assert "db restore successful" in result.output
    assert used_lists == [expected]


@pytest.mark.parametrize(
    "dump_revision, with_structure, warns",
    [
        ("d4b7e2a91c36", False, True),
        ("c3e8b5f19a64", False, False),
        # a dump made without alembic_version, such as with our recipe for Docker
        (None, False, False),
        # a dump that also holds the structure of its revision
        ("d4b7e2a91c36", True, False),
    ],
)
def test_restore_warns_about_a_dump_from_another_revision(
    app, fresh_db, monkeypatch, tmp_path, dump_revision, with_structure, warns
):
    """Migrations do not change data that is restored after they ran, so the user should know if any were due."""
    from flexmeasures.cli import db_ops

    dump = tmp_path / "pgbackup.dump"
    dump.touch()
    contents = DATA_ONLY_CONTENTS
    if with_structure:
        contents += "217; 1259 24598 TABLE public alembic_version fm-user\n"
    # what pg_restore writes for the data of this one table
    revisions = "SET search_path = '';\n"
    if dump_revision is not None:
        revisions += f"COPY public.alembic_version (version_num) FROM stdin;\n{dump_revision}\n\\.\n\n"

    def fake_pg_restore(command, **kwargs):
        out = contents if "--list" in command else revisions
        return subprocess.CompletedProcess(command, 0, stdout=out.encode())

    monkeypatch.setattr(db_ops.subprocess, "run", fake_pg_restore)
    monkeypatch.setattr(
        db_ops.MigrationContext,
        "get_current_heads",
        lambda self: ("c3e8b5f19a64",),
    )
    result = app.test_cli_runner().invoke(db_ops.restore, [str(dump)])

    check_command_ran_without_error(result)
    assert ("This dump was made at database revision" in result.output) == warns
    if warns:
        assert (
            "revision d4b7e2a91c36, but this database is at c3e8b5f19a64"
            in result.output
        )
    assert "db restore successful" in result.output


@pytest.mark.parametrize(
    "command, tool", [("dump", "pg_dump"), ("restore", "pg_restore")]
)
def test_dump_and_restore_say_what_to_do_without_postgres_client_tools(
    app, monkeypatch, tmp_path, command, tool
):
    """Where pg_dump and pg_restore are not installed, as in our Docker image, we point to a way that works."""
    from flexmeasures.cli import db_ops

    dump = tmp_path / "pgbackup.dump"
    dump.touch()
    monkeypatch.setenv("PATH", str(tmp_path))
    result = app.test_cli_runner().invoke(
        getattr(db_ops, command), [str(dump)] if command == "restore" else []
    )

    assert result.exit_code != 0
    assert f"Could not run {tool}: No such file or directory" in result.output
    assert "the container of your database does" in result.output
    assert f"db {command} unsuccessful" in result.output
