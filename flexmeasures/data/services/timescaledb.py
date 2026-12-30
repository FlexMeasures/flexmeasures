"""Optional TimescaleDB support for the timed_belief table.

FlexMeasures runs on plain PostgreSQL, and nothing here is needed for it to work.
Hosts whose PostgreSQL server ships TimescaleDB can convert timed_belief into a hypertable,
partitioned into time chunks on event_start,
of which the ones older than a given age are compressed.
Queries do not change: a hypertable is still a table to SQLAlchemy and to timely-beliefs.

This is deliberately an explicit operation (see ``flexmeasures db-ops enable-timescaledb``),
not a migration.
TimescaleDB's own Docker images install the extension into every new database,
so the extension being present says nothing about whether a host chose this.
And converting a populated table moves every row into chunks under a lock that blocks reads and writes,
which no host should get as a side effect of a routine ``flexmeasures db upgrade``.
The way back (``flexmeasures db-ops disable-timescaledb``) copies the beliefs into a new plain table.

Queries and TimescaleDB's functions are expressed with SQLAlchemy.
The statements SQLAlchemy has no construct for (installing the extension, ANALYZE and the compression settings),
are DDL elements bound to the timed_belief table, so that its name is quoted by SQLAlchemy rather than by hand.
"""

from __future__ import annotations

import time

from sqlalchemy import (
    DDL,
    cast,
    column,
    func,
    insert,
    inspect,
    literal,
    or_,
    select,
    table,
)
from sqlalchemy.dialects.postgresql import INTERVAL, REGCLASS
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.schema import (
    AddConstraint,
    CreateSchema,
    CreateTable,
    DropConstraint,
    DropSchema,
)
from sqlalchemy.sql.elements import Cast

from flexmeasures.data.models.time_series import (
    TimedBelief,
    create_sensor_data_source_trigger,
)

TIMED_BELIEF = TimedBelief.__table__
TABLE = TIMED_BELIEF.name
PARTITION_COLUMN = TIMED_BELIEF.c.event_start

#: Migrations that rebuild the primary key of timed_belief need to add it to a hypertable with compressed chunks,
#: which TimescaleDB only supports from version 2.19 on.
#: (The sensor_data_source trigger on timed_belief, which reads the inserted rows from a transition table, needs 2.18.)
MINIMUM_VERSION = (2, 19)

#: Chunks this long keep the number of chunks low (a query without a time range is planned against all of them),
#: while the most recent chunk, with its indexes, still fits in memory on most hosts.
DEFAULT_CHUNK_TIME_INTERVAL = "30 days"
#: Beliefs about events older than this are rarely rewritten on a live host, so they can be compressed.
DEFAULT_COMPRESS_AFTER = "30 days"

#: Compressed chunks are stored per segment, and nearly every query asks for one sensor (and often one source),
#: so segmenting by those lets a query decompress only the segments it needs.
COMPRESS_SEGMENT_BY = (TIMED_BELIEF.c.sensor_id, TIMED_BELIEF.c.source_id)
#: The rest of the primary key orders the rows within a segment,
#: so that time-range filters can skip compressed batches, and so that upserts find their conflicts cheaply.
COMPRESS_ORDER_BY = (
    TIMED_BELIEF.c.event_start,
    TIMED_BELIEF.c.belief_horizon,
    TIMED_BELIEF.c.cumulative_probability,
)

#: Where disable-timescaledb parks the hypertable while it copies the beliefs out of it.
#: Moving it there frees the names of timed_belief's indexes for the new plain table.
OLD_HYPERTABLE_SCHEMA = "flexmeasures_timescaledb_old"

#: How many seconds converting (either way) keeps trying to lock the tables it needs, before it gives up.
LOCK_TIMEOUT = 10.0
#: How many seconds to wait between two attempts.
LOCK_RETRY_INTERVAL = 0.1

#: The error code PostgreSQL gives when a lock cannot be had right away.
LOCK_NOT_AVAILABLE = "55P03"

#: The trigger and function that the data model installs on timed_belief.
TRIGGER = "timed_belief_record_sensor_data_sources"
TRIGGER_FUNCTION = "record_sensor_data_sources"

# The catalog views we read, declared with just the columns we use.
pg_extension = table(
    "pg_extension", column("extname"), column("extversion"), schema="pg_catalog"
)
pg_available_extensions = table(
    "pg_available_extensions",
    column("name"),
    column("default_version"),
    schema="pg_catalog",
)
hypertables = table(
    "hypertables",
    column("hypertable_schema"),
    column("hypertable_name"),
    schema="timescaledb_information",
)
chunks = table(
    "chunks",
    column("hypertable_schema"),
    column("hypertable_name"),
    column("chunk_schema"),
    column("chunk_name"),
    column("is_compressed"),
    schema="timescaledb_information",
)
pg_class = table("pg_class", column("oid"), column("relkind"), schema="pg_catalog")
pg_constraint = table(
    "pg_constraint",
    column("oid"),
    column("conname"),
    column("contype"),
    column("conrelid"),
    column("confrelid"),
    schema="pg_catalog",
)
pg_depend = table(
    "pg_depend",
    column("classid"),
    column("objid"),
    column("refclassid"),
    column("refobjid"),
    schema="pg_catalog",
)
pg_index = table(
    "pg_index", column("indexrelid"), column("indrelid"), schema="pg_catalog"
)
pg_namespace = table(
    "pg_namespace", column("oid"), column("nspname"), schema="pg_catalog"
)
pg_proc = table(
    "pg_proc",
    column("oid"),
    column("proowner"),
    column("pronamespace"),
    schema="pg_catalog",
)
pg_rewrite = table("pg_rewrite", column("oid"), column("ev_class"), schema="pg_catalog")
pg_trigger = table(
    "pg_trigger",
    column("oid"),
    column("tgname"),
    column("tgrelid"),
    column("tgfoid"),
    column("tgisinternal"),
    schema="pg_catalog",
)


class TimescaleDBUnavailable(Exception):
    """The database server cannot run TimescaleDB, or runs a version or edition that cannot do what was asked."""


class CannotGoBack(Exception):
    """Going back to a plain table would lose data, or is bound to fail."""


class TablesInUse(Exception):
    """Other connections keep using the tables that need to be locked."""


def _timed_belief_regclass() -> Cast:
    """Refer to timed_belief as TimescaleDB's functions expect it, resolved through the search path like any unqualified table name."""
    return cast(literal(TABLE), REGCLASS)


def _interval(value: str) -> Cast:
    """Pass a PostgreSQL interval given as text, such as '7 days', as a bound parameter."""
    return cast(literal(value), INTERVAL)


def _qualified_regclass(schema_column, name_column) -> Cast:
    """Turn the schema and name columns of a TimescaleDB catalog view into a regclass, to compare with one."""
    return cast(func.format("%I.%I", schema_column, name_column), REGCLASS)


def installed_version(session: Session) -> str | None:
    """Return the TimescaleDB version installed in this database, or None if it is not installed."""
    return session.execute(
        select(pg_extension.c.extversion).where(pg_extension.c.extname == "timescaledb")
    ).scalar_one_or_none()


def available_version(session: Session) -> str | None:
    """Return the TimescaleDB version the server could install, or None if it has none."""
    return session.execute(
        select(pg_available_extensions.c.default_version).where(
            pg_available_extensions.c.name == "timescaledb"
        )
    ).scalar_one_or_none()


def setting(session: Session, name: str) -> str | None:
    """Return a server setting, such as 'timescaledb.license', or None if the server does not know it."""
    return session.execute(
        select(func.current_setting(name, True))  # missing_ok
    ).scalar_one()


def supports_compression(session: Session) -> bool:
    """Whether this server runs a TimescaleDB edition that can compress.

    The Apache-licensed edition, offered by some managed services, cannot.
    """
    return setting(session, "timescaledb.license") != "apache"


def _parse_version(version: str) -> tuple[int, ...]:
    """Turn e.g. '2.22.1' into (2, 22, 1), ignoring any suffix such as '-dev'."""
    return tuple(int(part) for part in version.split("-")[0].split("."))


def ensure_extension(session: Session) -> str:
    """Install the TimescaleDB extension in this database if needed, and return its version.

    Installing needs the server to preload the library (``shared_preload_libraries = 'timescaledb'``),
    and a role that may create extensions.
    Errors from the server about either are left to propagate, as they say what is wrong better than we could.
    """
    version = installed_version(session)
    if version is None:
        if available_version(session) is None:
            raise TimescaleDBUnavailable(
                "This PostgreSQL server does not provide the timescaledb extension."
            )
        session.execute(DDL("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        version = installed_version(session)
    if _parse_version(version) < MINIMUM_VERSION:
        raise TimescaleDBUnavailable(
            f"TimescaleDB {version} is installed, but at least {'.'.join(map(str, MINIMUM_VERSION))} is needed,"
            f" because migrations may rebuild the primary key of {TABLE},"
            " which older versions do not support on hypertables with compressed data."
        )
    return version


def is_hypertable(session: Session) -> bool:
    """Whether timed_belief (as resolved via the search path) is already a hypertable."""
    if installed_version(session) is None:
        return False
    return (
        session.execute(
            select(func.count())
            .select_from(hypertables)
            .where(
                _qualified_regclass(
                    hypertables.c.hypertable_schema, hypertables.c.hypertable_name
                )
                == _timed_belief_regclass()
            )
        ).scalar_one()
        > 0
    )


def convert_to_hypertable(session: Session, chunk_time_interval: str) -> None:
    """Convert timed_belief into a hypertable, moving any existing rows into chunks.

    The primary key already contains event_start, which TimescaleDB requires of every unique index.
    TimescaleDB's default index on the partition column is not created:
    the existing indexes cover it,
    and an index that the data model does not declare would make ``flexmeasures db migrate`` propose dropping it.

    Each chunk gets its own foreign keys, which blocks writes to the tables they refer to, too.
    So all locks are taken at the start, for the rest of the transaction.

    :param chunk_time_interval: how much event time each chunk spans, as a PostgreSQL interval (e.g. '30 days').
    :raises TablesInUse:        if other connections keep using those tables. Nothing has been moved then.
    """
    _lock_tables(session, referred_tables_mode="SHARE ROW EXCLUSIVE")
    # SQLAlchemy cannot pass PostgreSQL's named arguments (name => value),
    # so the flags go by position, in the order of create_hypertable's signature.
    session.execute(
        select(
            func.create_hypertable(
                _timed_belief_regclass(),
                func.by_range(PARTITION_COLUMN.name, _interval(chunk_time_interval)),
                False,  # create_default_indexes
                False,  # if_not_exists
                True,  # migrate_data
            )
        )
    )
    # The rows now live in fresh chunk tables, which have no planner statistics yet.
    session.execute(DDL("ANALYZE %(fullname)s").against(TIMED_BELIEF))


def set_chunk_time_interval(session: Session, chunk_time_interval: str) -> None:
    """Make chunks created from now on span this much event time; existing chunks keep theirs."""
    session.execute(
        select(
            func.set_chunk_time_interval(
                _timed_belief_regclass(), _interval(chunk_time_interval)
            )
        )
    )


def enable_compression(session: Session, compress_after: str) -> None:
    """Compress chunks whose events are all older than ``compress_after``, from now on.

    TimescaleDB runs the policy as a background job.
    A policy set earlier is replaced, so that running this again changes the age.
    Compressed chunks still accept inserts, updates, upserts and deletes,
    but these are slower than on uncompressed chunks,
    so pick an age beyond which data is rarely rewritten.

    :param compress_after: a PostgreSQL interval (e.g. '30 days').
    """
    segment_by = ", ".join(c.name for c in COMPRESS_SEGMENT_BY)
    order_by = ", ".join(c.name for c in COMPRESS_ORDER_BY)
    session.execute(
        DDL(
            "ALTER TABLE %(fullname)s SET ("
            " timescaledb.compress,"
            f" timescaledb.compress_segmentby = '{segment_by}',"
            f" timescaledb.compress_orderby = '{order_by}'"
            ")"
        ).against(TIMED_BELIEF)
    )
    session.execute(
        select(
            func.remove_compression_policy(_timed_belief_regclass(), True)  # if_exists
        )
    )
    session.execute(
        select(
            func.add_compression_policy(
                _timed_belief_regclass(), _interval(compress_after)
            )
        )
    )


def compression_policy_age(session: Session) -> str | None:
    """Return the age after which the compression policy compresses chunks, e.g. '30 days', or None if there is no policy."""
    jobs = table(
        "jobs",
        column("hypertable_schema"),
        column("hypertable_name"),
        column("proc_name"),
        column("config"),
        schema="timescaledb_information",
    )
    return session.execute(
        select(jobs.c.config.op("->>")("compress_after")).where(
            jobs.c.proc_name == "policy_compression",
            _qualified_regclass(jobs.c.hypertable_schema, jobs.c.hypertable_name)
            == _timed_belief_regclass(),
        )
    ).scalar_one_or_none()


def compress_eligible_chunks(session: Session, compress_after: str) -> int:
    """Compress the chunks the policy would compress, right away rather than when its job next runs.

    Chunks that were compressed already are left out,
    including ones that took new beliefs since, which the policy recompresses on its own schedule.

    :returns: the number of chunks compressed.
    """
    chunk = func.show_chunks(
        _timed_belief_regclass(), _interval(compress_after)  # older_than
    ).column_valued("chunk")
    uncompressed = select(
        _qualified_regclass(chunks.c.chunk_schema, chunks.c.chunk_name)
    ).where(chunks.c.is_compressed.is_(False))
    return len(
        session.execute(
            select(func.compress_chunk(chunk)).where(chunk.in_(uncompressed))
        ).all()
    )


def count_chunks(session: Session) -> int:
    """Return how many chunks the timed_belief hypertable has."""
    chunk = func.show_chunks(_timed_belief_regclass()).column_valued("chunk")
    return session.execute(
        select(func.count()).select_from(select(chunk).subquery())
    ).scalar_one()


def table_size(session: Session) -> dict[str, int]:
    """Return the on-disk size of timed_belief in bytes, split into heap (including TOAST) and indexes.

    For a hypertable this sums over its chunks, including compressed ones.
    """
    if is_hypertable(session):
        sizes = func.hypertable_detailed_size(_timed_belief_regclass()).table_valued(
            "table_bytes", "index_bytes", "toast_bytes", "total_bytes"
        )
        row = session.execute(
            select(
                func.coalesce(sizes.c.table_bytes, 0)
                + func.coalesce(sizes.c.toast_bytes, 0),
                func.coalesce(sizes.c.index_bytes, 0),
            )
        ).one()
    else:
        row = session.execute(
            select(
                func.pg_table_size(_timed_belief_regclass()),
                func.pg_indexes_size(_timed_belief_regclass()),
            )
        ).one()
    return dict(table=row[0], indexes=row[1])


def decompressed_size(session: Session) -> int:
    """Estimate how many bytes the hypertable's beliefs, with their indexes, would take once decompressed.

    That is about what a plain copy of timed_belief needs.
    Compressed chunks count with the size they had before compression.
    """
    size = table_size(session)
    if not has_compressed_chunks(session):
        # TimescaleDB may have no statistics then, or refuse to give them.
        return size["table"] + size["indexes"]
    stats = func.hypertable_compression_stats(_timed_belief_regclass()).table_valued(
        "before_compression_total_bytes", "after_compression_total_bytes"
    )
    before, after = session.execute(
        select(
            func.coalesce(stats.c.before_compression_total_bytes, 0),
            func.coalesce(stats.c.after_compression_total_bytes, 0),
        )
    ).one()
    return size["table"] + size["indexes"] - after + before


def has_compressed_chunks(session: Session) -> bool:
    """Whether any chunk of the timed_belief hypertable is compressed."""
    return (
        session.execute(
            select(func.count())
            .select_from(chunks)
            .where(
                _qualified_regclass(
                    chunks.c.hypertable_schema, chunks.c.hypertable_name
                )
                == _timed_belief_regclass(),
                chunks.c.is_compressed.is_(True),
            )
        ).scalar_one()
        > 0
    )


def check_can_go_back(session: Session) -> None:
    """Check that the plain table would hold everything the hypertable holds, and that this role may set it up.

    :raises CannotGoBack: if not.
    """
    if not supports_compression(session) and has_compressed_chunks(session):
        # Depending on its version, this edition reads compressed chunks as if they were empty, without an error.
        raise CannotGoBack(
            f"{TABLE} holds compressed data, which this server cannot read,"
            " because it runs the Apache-licensed edition of TimescaleDB."
            " Going back would lose that data."
            " First run the database on the community edition (timescaledb.license = 'timescale')."
        )
    extra_columns = [
        c["name"]
        for c in inspect(session.connection()).get_columns(TABLE)
        if c["name"] not in TIMED_BELIEF.columns
    ]
    if extra_columns:
        raise CannotGoBack(
            f"{TABLE} has columns that are not in the data model, whose data would be lost: {', '.join(extra_columns)}."
        )
    may_replace_function = session.execute(
        select(func.pg_has_role(pg_proc.c.proowner, "USAGE")).where(
            pg_proc.c.oid == func.to_regproc(TRIGGER_FUNCTION)
        )
    ).scalar_one_or_none()
    if may_replace_function is False:
        raise CannotGoBack(
            f"The database user does not own the function {TRIGGER_FUNCTION}, which the plain table's trigger needs."
        )


def objects_lost_by_going_back(session: Session) -> list[str]:
    """Return the SQL to recreate whatever hosts added to timed_belief, as that goes away together with the hypertable.

    That covers views (including materialized ones with their indexes, and views on such views),
    indexes, constraints (including foreign keys from other tables) and triggers that are not in the data model.
    The statements come in an order in which they can be run.
    """
    return [
        f"{statement};"
        for statement in [
            *_added_indexes(session),
            *_added_constraints(session),
            *_added_triggers(session),
            *_dependent_views(session),
        ]
    ]


def _added_indexes(session: Session) -> list[str]:
    """Return the definitions of indexes on timed_belief that are not in the data model.

    Indexes are compared by their columns, as older databases may have them under other names.
    """
    in_model = {
        (
            tuple(c.name for c in index.columns),
            tuple(index.dialect_options["postgresql"]["include"] or ()),
        )
        for index in TIMED_BELIEF.indexes
    }
    inspector = inspect(session.connection())
    definitions = []
    for index in inspector.get_indexes(TABLE):
        if index.get("duplicates_constraint"):
            continue  # it comes with its constraint
        options = dict(index.get("dialect_options", {}))
        included = tuple(options.pop("postgresql_include", None) or ())
        is_special = index["unique"] or any(options.values())
        if (tuple(index["column_names"]), included) in in_model and not is_special:
            continue
        name = func.format("%I.%I", inspector.default_schema_name, index["name"])
        definitions.append(
            session.execute(
                select(func.pg_get_indexdef(cast(name, REGCLASS)))
            ).scalar_one()
        )
    return definitions


def _added_constraints(session: Session) -> list[str]:
    """Return statements to recreate constraints on timed_belief that are not in the data model, and foreign keys that refer to it.

    Foreign keys are compared by their columns, as older databases may have them under other names.
    """
    in_model = {
        tuple(foreign_key.column_keys)
        for foreign_key in TIMED_BELIEF.foreign_key_constraints
    }
    names_in_model = [
        foreign_key["name"]
        for foreign_key in inspect(session.connection()).get_foreign_keys(TABLE)
        if tuple(foreign_key["constrained_columns"]) in in_model
    ]
    return list(
        session.scalars(
            select(
                func.format(
                    "ALTER TABLE %s ADD CONSTRAINT %I %s",
                    cast(pg_constraint.c.conrelid, REGCLASS),
                    pg_constraint.c.conname,
                    func.pg_get_constraintdef(pg_constraint.c.oid),
                )
            )
            .where(
                or_(
                    (pg_constraint.c.conrelid == _timed_belief_regclass())
                    & pg_constraint.c.conname.not_in(names_in_model),
                    pg_constraint.c.confrelid == _timed_belief_regclass(),
                ),
                # Check, foreign key, unique and exclusion constraints; the primary key is in the data model.
                pg_constraint.c.contype.in_(["c", "f", "u", "x"]),
            )
            .order_by(pg_constraint.c.oid)
        )
    )


def _added_triggers(session: Session) -> list[str]:
    """Return the definitions of triggers on timed_belief that neither FlexMeasures nor TimescaleDB put there."""
    return list(
        session.scalars(
            select(func.pg_get_triggerdef(pg_trigger.c.oid))
            .join_from(pg_trigger, pg_proc, pg_proc.c.oid == pg_trigger.c.tgfoid)
            .join(pg_namespace, pg_namespace.c.oid == pg_proc.c.pronamespace)
            .where(
                pg_trigger.c.tgrelid == _timed_belief_regclass(),
                pg_trigger.c.tgisinternal.is_(False),
                pg_trigger.c.tgname != TRIGGER,
                pg_namespace.c.nspname.not_like(r"\_timescaledb\_%"),
            )
            .order_by(pg_trigger.c.oid)
        )
    )


def _dependent_views(session: Session) -> list[str]:
    """Return statements to recreate the views that read timed_belief, directly or through other views.

    Materialized views come with their indexes.
    """

    def views_on(relation):
        """Select the views that read the given relation, which they depend on through their rewrite rule."""
        return (
            select(pg_rewrite.c.ev_class.label("oid"))
            .join_from(pg_depend, pg_rewrite, pg_rewrite.c.oid == pg_depend.c.objid)
            .where(
                pg_depend.c.classid == cast(literal("pg_rewrite"), REGCLASS),
                pg_depend.c.refclassid == cast(literal("pg_class"), REGCLASS),
                pg_depend.c.refobjid == relation,
                pg_rewrite.c.ev_class != relation,
            )
        )

    views = views_on(_timed_belief_regclass()).cte("views", recursive=True)
    views = views.union(views_on(views.c.oid))
    statements = []
    # A view is created after the views it reads, so it usually has a higher oid.
    for view, kind in session.execute(
        select(pg_class.c.oid, pg_class.c.relkind)
        .where(pg_class.c.oid.in_(select(views.c.oid)))
        .order_by(pg_class.c.oid)
    ).all():
        statements += session.scalars(
            select(
                func.format(
                    f"CREATE {'MATERIALIZED ' if kind == 'm' else ''}VIEW %s AS %s",
                    cast(literal(view), REGCLASS),
                    func.rtrim(func.pg_get_viewdef(view), ";"),
                )
            )
        )
        statements += session.scalars(
            select(func.pg_get_indexdef(pg_index.c.indexrelid))
            .where(pg_index.c.indrelid == view)
            .order_by(pg_index.c.indexrelid)
        )
    return statements


def _lock_tables(session: Session, referred_tables_mode: str) -> None:
    """Lock timed_belief exclusively, and the tables its foreign keys refer to in the given mode, for the rest of the transaction.

    Taking these locks only once they are needed invites a deadlock, which would undo the whole conversion.
    For instance, a query that joins sensors to their beliefs holds sensor while it waits for timed_belief.
    With all locks taken at the start, such queries wait for the conversion instead.

    It is all locks or none: if one of them cannot be had right away, the others are let go before trying again.
    So this never holds one table while it waits for another, which rules out a deadlock here, too.
    And queries that arrive meanwhile do not queue up behind it.

    :raises TablesInUse: if other connections keep using the tables for longer than LOCK_TIMEOUT.
    """
    referred_tables = {
        foreign_key.referred_table
        for foreign_key in TIMED_BELIEF.foreign_key_constraints
    }
    preparer = session.connection().dialect.identifier_preparer
    referred_names = ", ".join(
        preparer.format_table(t) for t in sorted(referred_tables, key=lambda t: t.name)
    )
    belief_table_name = preparer.format_table(TIMED_BELIEF)
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            # Rolling back to a savepoint lets go of the locks taken since.
            with session.begin_nested():
                for names, mode in (
                    (referred_names, referred_tables_mode),
                    (belief_table_name, "ACCESS EXCLUSIVE"),
                ):
                    session.execute(DDL(f"LOCK TABLE {names} IN {mode} MODE NOWAIT"))
            return
        except DBAPIError as e:
            # The attribute is called sqlstate in psycopg, and pgcode in psycopg2.
            error_code = getattr(e.orig, "sqlstate", None) or getattr(
                e.orig, "pgcode", None
            )
            if error_code != LOCK_NOT_AVAILABLE:
                raise
            if time.monotonic() >= deadline:
                raise TablesInUse(
                    f"Other connections kept using {referred_names} or {belief_table_name} for {LOCK_TIMEOUT:g} seconds."
                    " Stop the web server, workers and cron jobs, and try again."
                ) from e
        time.sleep(LOCK_RETRY_INTERVAL)


def convert_to_plain_table(session: Session) -> int:
    """Replace the timed_belief hypertable with a plain table holding the same beliefs.

    The hypertable is moved into a schema of its own,
    a plain timed_belief is created from the data model in its place (with the same primary key, indexes, foreign keys and trigger),
    the beliefs are copied over (decompressing on the way),
    and the hypertable is dropped, with its chunks and compression policy.
    The primary key, indexes and foreign keys are added after the copy,
    as building them in one go is faster than maintaining them row by row, and leaves the indexes compact.
    The trigger is installed last, as sensor_data_source already lists every sensor and source that has beliefs.
    It all happens in the session's transaction,
    which holds exclusive locks on timed_belief and on the tables its foreign keys refer to from the start,
    so queries on any of them wait until it is committed or rolled back.

    The new table is owned by the role that runs this,
    so privileges granted on the hypertable to other roles must be granted again.
    What hosts added to the hypertable themselves is dropped with it (see ``objects_lost_by_going_back``).

    :returns: the number of beliefs copied.
    :raises TablesInUse:  if other connections keep using those tables. Nothing has been copied then.
    :raises CannotGoBack: if the plain table would not hold everything. Nothing has been copied then.
    """
    connection = session.connection()
    old_schema = session.execute(
        select(hypertables.c.hypertable_schema).where(
            _qualified_regclass(
                hypertables.c.hypertable_schema, hypertables.c.hypertable_name
            )
            == _timed_belief_regclass()
        )
    ).scalar_one()
    if old_schema != session.execute(select(func.current_schema())).scalar_one():
        # The plain table is created through the search path, so it would land in another schema than the hypertable's.
        raise TimescaleDBUnavailable(
            f"{TABLE} is in schema {old_schema}, which is not the first schema in the search path."
        )
    # Dropping a table with foreign keys needs an exclusive lock on the tables they refer to, too.
    _lock_tables(session, referred_tables_mode="ACCESS EXCLUSIVE")
    check_can_go_back(session)
    session.execute(CreateSchema(OLD_HYPERTABLE_SCHEMA))
    session.execute(
        DDL(
            f"ALTER TABLE %(fullname)s SET SCHEMA {connection.dialect.identifier_preparer.quote_schema(OLD_HYPERTABLE_SCHEMA)}"
        ).against(TIMED_BELIEF)
    )
    old_timed_belief = table(
        TABLE,
        *[column(c.name) for c in TIMED_BELIEF.columns],
        schema=OLD_HYPERTABLE_SCHEMA,
    )

    session.execute(CreateTable(TIMED_BELIEF, include_foreign_key_constraints=[]))
    primary_key = TIMED_BELIEF.primary_key
    session.execute(DropConstraint(primary_key))
    # SQLAlchemy only keeps the row count of an INSERT when asked to.
    n_copied = session.execute(
        insert(TIMED_BELIEF)
        .from_select(
            [c.name for c in TIMED_BELIEF.columns],
            select(*[old_timed_belief.c[c.name] for c in TIMED_BELIEF.columns]),
        )
        .execution_options(preserve_rowcount=True)
    ).rowcount
    # Without isolate_from_table=False, SQLAlchemy would leave the constraint out of any CREATE TABLE that follows in this process.
    session.execute(AddConstraint(primary_key, isolate_from_table=False))
    for index in TIMED_BELIEF.indexes:
        index.create(bind=connection)
    for foreign_key in TIMED_BELIEF.foreign_key_constraints:
        session.execute(AddConstraint(foreign_key, isolate_from_table=False))
    create_sensor_data_source_trigger(TIMED_BELIEF, connection)
    session.execute(DropSchema(OLD_HYPERTABLE_SCHEMA, cascade=True))
    session.execute(DDL("ANALYZE %(fullname)s").against(TIMED_BELIEF))
    return n_copied
