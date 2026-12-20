"""Spell the configs stored on the data sources of PandasReporters and ProfitOrLossReporters in kebab-case

A reporter's config is stored on its data source, and the hash of the stored attributes is how a reporter finds its data source again.
These reporters now dump their config in kebab-case, such as ``required-input`` rather than ``required_input``,
so without this migration their next report would be recorded under a new data source,
splitting a sensor's reports between two sources.
This migration renames the keys in the stored configs and recomputes their hashes, so each reporter keeps its data source.

The ProfitOrLossReporter's prices were also renamed, from ``consumption_price_sensor`` to ``consumption-price`` (and likewise for production),
and are now dumped as a sensor reference, such as ``{"sensor": 2}``, rather than as a bare sensor ID.
So this migration stores them as that reference, exactly as the reporter dumps it, or the hashes would differ:
with the sensor only, as the reporter leaves the source filters a reference does not set out of its dump.
A downgrade leaves a ProfitOrLossReporter's data source alone if a price reference filters by source, which a bare sensor ID cannot say.

Only the data sources of FlexMeasures' own PandasReporter and ProfitOrLossReporter are migrated, recognised by their model.
A plugin's reporter may have a config schema of its own that knows only the snake_case spelling, so its data sources are left alone.
A renamed config can still clash with another data source, which the unique index on data sources would refuse.
A data source holding the kebab-case config already exists where the new code ran a report before this migration ran.
And two data sources with the same snake_case config exist where one of them has a hash that does not match its attributes,
such as one written by code older than the hash that sorts keys, after the migration that recomputed hashes (a5b26c3f8e91);
recomputing the hashes here then makes them identical.
So data sources that would end up identical are merged first, as migration 7c4e1a9d2b58 merges duplicates:
the one that recorded most recently keeps its ID, and the others' beliefs, annotations and references move to it.
A downgrade merges data sources the same way, where spelling configs in snake_case again makes them identical.

Revision ID: 2c845b27d1af
Revises: 579b6c3cb52f
Create Date: 2026-12-09 15:00:00.000000

"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision = "2c845b27d1af"
down_revision = "579b6c3cb52f"
branch_labels = None
depends_on = None

# The keys renamed at the top level of a config, per model.
CONFIG_KEYS = {
    "PandasReporter": {
        "required_input": "required-input",
        "required_output": "required-output",
    },
    "ProfitOrLossReporter": {
        "consumption_price_sensor": "consumption-price",
        "production_price_sensor": "production-price",
        "loss_is_positive": "loss-is-positive",
    },
}

# The ProfitOrLossReporter's prices, which changed from a bare sensor ID to a sensor reference, by their kebab-case keys.
PRICE_KEYS = ("consumption-price", "production-price")

# The unique index on data sources, as migration 7c4e1a9d2b58 created it.
INDEX_NAME = "data_source_identity_idx"
IDENTITY_EXPRESSIONS = (
    "name",
    "coalesce(type, '')",
    "coalesce(user_id, -1)",
    "coalesce(account_id, -1)",
    "coalesce(model, '')",
    "coalesce(version, '')",
    "coalesce(attributes_hash, '\\x'::bytea)",
)

# The keys renamed in each of a PandasReporter's transformations.
TRANSFORMATION_KEYS = {
    "df_input": "df-input",
    "df_output": "df-output",
    "skip_if_empty": "skip-if-empty",
}


def _hash(attributes: dict) -> bytes:
    """Hash attributes as `DataSource.hash_attributes` does."""
    return hashlib.sha256(
        json.dumps(attributes, sort_keys=True).encode("utf-8")
    ).digest()


def _rename(obj: dict, keys: dict[str, str]) -> bool:
    """Rename the keys of a dict in place, from each key to its value in `keys`, and say whether any was renamed.

    A key whose new name is already taken is left as it is.
    """
    renamed = False
    for old_key, new_key in keys.items():
        if old_key in obj and new_key not in obj:
            obj[new_key] = obj.pop(old_key)
            renamed = True
    return renamed


def _keys(keys: dict[str, str], to_kebab_case: bool) -> dict[str, str]:
    """The keys to rename, from snake_case to kebab-case or the other way round."""
    return keys if to_kebab_case else {new: old for old, new in keys.items()}


def _respell_prices(config: dict, as_reference: bool) -> bool:
    """Turn each price in a stored ProfitOrLossReporter config, under its kebab-case key, into a sensor reference in place.

    Or, with `as_reference` set to False, turn each reference back into the bare sensor ID it holds.
    Says whether any was changed.
    """
    changed = False
    for key in PRICE_KEYS:
        price = config.get(key)
        if as_reference and price is not None and not isinstance(price, dict):
            config[key] = {"sensor": price}
            changed = True
        elif not as_reference and isinstance(price, dict) and "sensor" in price:
            config[key] = price["sensor"]
            changed = True
    return changed


def _rename_config(model: str, config: dict, to_kebab_case: bool) -> bool:
    """Rename the keys of a stored config in place, and say whether any was renamed.

    A ProfitOrLossReporter's prices are respelled with their keys: as sensor references once in kebab-case, and as bare sensor IDs before.
    """
    if model == "ProfitOrLossReporter" and not to_kebab_case:
        if any(
            isinstance(config.get(key), dict) and set(config[key]) != {"sensor"}
            for key in PRICE_KEYS
        ):
            # A reference filtering by source has no spelling as a bare sensor ID.
            return False
        _respell_prices(config, as_reference=False)
    renamed = _rename(config, _keys(CONFIG_KEYS[model], to_kebab_case))
    if model == "ProfitOrLossReporter" and to_kebab_case:
        _respell_prices(config, as_reference=True)
    if model == "PandasReporter":
        for transformation in config.get("transformations") or []:
            if isinstance(transformation, dict):
                renamed |= _rename(
                    transformation, _keys(TRANSFORMATION_KEYS, to_kebab_case)
                )
    return renamed


def _migrate(to_kebab_case: bool):
    bind = op.get_bind()
    other_references = _find_other_references(bind)
    # Pointing references at a kept data source can make two data sources that record such references identical,
    # until the next round merges them, so the unique index is set aside meanwhile, as migration 7c4e1a9d2b58 does.
    bind.execute(text(f"DROP INDEX {INDEX_NAME}"))
    while True:
        sources = bind.execute(
            text(
                "SELECT id, name, coalesce(type, ''), coalesce(user_id, -1), coalesce(account_id, -1), "
                "coalesce(model, ''), coalesce(version, ''), coalesce(attributes_hash, '\\x'::bytea), model, attributes "
                "FROM data_source"
            )
        ).fetchall()
        rewritten = _rewritten_attributes(sources, to_kebab_case)
        mapping = _choose_survivors(bind, _clashes(sources, rewritten))
        if not mapping:
            break
        # Pointing stored references at the survivors can change the attributes of other data sources, so they are read again.
        _remap_json_references(bind, mapping)
        for duplicate, keep in sorted(mapping.items()):
            _merge_source(bind, keep, duplicate, other_references)
    for row_id, attributes in rewritten.items():
        bind.execute(
            text(
                "UPDATE data_source "
                "SET attributes = CAST(:a AS jsonb), attributes_hash = :h "
                "WHERE id = :id"
            ),
            {"a": json.dumps(attributes), "h": _hash(attributes), "id": row_id},
        )
    bind.execute(
        text(
            f"CREATE UNIQUE INDEX {INDEX_NAME} ON data_source ({', '.join(IDENTITY_EXPRESSIONS)})"
        )
    )


def _rewritten_attributes(sources, to_kebab_case: bool) -> dict[int, dict]:
    """The attributes of each data source whose stored config gets renamed, as they will be after renaming it."""
    rewritten = {}
    for row_id, *_, model, attributes in sources:
        if model not in CONFIG_KEYS or not isinstance(attributes, dict):
            continue
        config = (attributes.get("data_generator") or {}).get("config")
        if not isinstance(config, dict):
            continue
        if _rename_config(model, config, to_kebab_case):
            rewritten[row_id] = attributes
    return rewritten


def _clashes(sources, rewritten: dict[int, dict]) -> list[list[int]]:
    """Groups of data sources that would be identical, as the unique index on data sources defines it, once their configs are renamed."""
    groups = defaultdict(list)
    for row_id, *identity, stored_hash, _model, _attributes in sources:
        new_hash = (
            _hash(rewritten[row_id]) if row_id in rewritten else bytes(stored_hash)
        )
        groups[(*identity, new_hash)].append(row_id)
    return [ids for ids in groups.values() if len(ids) > 1]


def _choose_survivors(bind, clashes: list[list[int]]) -> dict[int, int]:
    """Map each clashing data source onto the one of its group that keeps its ID.

    As in migration 7c4e1a9d2b58, that is the one that recorded most recently, by belief time,
    since that is the one an installation is most likely to refer to; a group where none recorded falls back to the oldest.
    """
    if not clashes:
        return {}
    ids = [row_id for group in clashes for row_id in group]
    last_recorded = dict(
        bind.execute(
            text(
                "SELECT sds.source_id, max(tb.event_start - tb.belief_horizon) "
                "FROM sensor_data_source sds "
                "JOIN timed_belief tb ON tb.sensor_id = sds.sensor_id AND tb.source_id = sds.source_id "
                "WHERE sds.source_id = ANY(:ids) "
                "GROUP BY sds.source_id"
            ),
            {"ids": ids},
        ).fetchall()
    )
    mapping = {}
    for group in clashes:
        recorded = [row_id for row_id in group if last_recorded.get(row_id)]
        keep = (
            max(recorded, key=lambda row_id: (last_recorded[row_id], -row_id))
            if recorded
            else min(group)
        )
        mapping.update({row_id: keep for row_id in group if row_id != keep})
    return mapping


# What follows merges a data source into another, as a frozen copy of what migration 7c4e1a9d2b58 does, since a migration cannot import from another.

# References that moving to the kept source can make collide with that source's own rows, so they get merged rather than just moved.
MERGED_REFERENCES = {
    ("timed_belief", "source_id"),
    ("sensor_data_source", "source_id"),
    ("annotation", "source_id"),
}

# The tables linking an annotation to what it annotates, and the column naming what it annotates.
ANNOTATION_LINK_TABLES = {
    "annotations_accounts": "account_id",
    "annotations_assets": "generic_asset_id",
    "annotations_sensors": "sensor_id",
}

# JSON columns that can store source IDs, with a condition selecting the rows that still describe work to be done.
JSON_REFERENCE_COLUMNS = [
    ("generic_asset", "flex_context", None),
    ("generic_asset", "flex_model", None),
    ("generic_asset", "attributes", None),
    ("sensor", "attributes", None),
    ("automation", "parameters", None),
    ("automation_run_job", "payload", "status = 'pending'"),
    ("data_source", "attributes", None),
]

# Keys holding a list of source IDs, and the key holding a single source ID next to a "sensor" key (in reporter inputs).
SOURCE_LIST_KEYS = ("sources", "user_source_ids")
SOURCE_KEY = "source"


def _find_other_references(bind) -> list[tuple[str, str]]:
    """Find the foreign keys to data_source that are simply moved, including any that plugins added."""
    references = bind.execute(text("""
        SELECT c.conrelid::regclass::text, a.attname
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.confrelid = 'data_source'::regclass AND cardinality(c.conkey) = 1
        """)).all()
    return [
        (table, column)
        for table, column in references
        if (table, column) not in MERGED_REFERENCES
    ]


def _merge_source(bind, keep: int, duplicate: int, other_references):
    """Merge the duplicate source into the kept one, and delete it."""
    ids = dict(keep=keep, duplicate=duplicate)
    moved, dropped = _merge_beliefs(bind, **ids)
    _merge_annotations(bind, **ids)
    bind.execute(
        text("""
            INSERT INTO sensor_data_source (sensor_id, source_id)
            SELECT sensor_id, :keep FROM sensor_data_source WHERE source_id = :duplicate
            ON CONFLICT DO NOTHING
            """),
        ids,
    )
    for table, column in other_references:
        bind.execute(
            text(
                f'UPDATE {table} SET "{column}" = :keep WHERE "{column}" = :duplicate'
            ),
            ids,
        )
    # Its remaining sensor_data_source rows cascade.
    bind.execute(text("DELETE FROM data_source WHERE id = :duplicate"), ids)
    print(
        f"Merged data source {duplicate} into data source {keep}, as this migration would make them identical: "
        f"moved {moved} beliefs, and dropped {dropped} beliefs that data source {keep} already held."
    )


def _merge_beliefs(bind, keep: int, duplicate: int) -> tuple[int, int]:
    """Move the beliefs of the duplicate source to the kept one, dropping those the kept source already holds.

    The sensor_data_source summary names the sensors the duplicate has beliefs on,
    so that both statements search timed_belief by its primary key, rather than scanning it whole.
    """
    ids = dict(keep=keep, duplicate=duplicate)
    sensor_ids = (
        bind.execute(
            text(
                "SELECT sensor_id FROM sensor_data_source WHERE source_id = :duplicate"
            ),
            ids,
        )
        .scalars()
        .all()
    )
    if not sensor_ids:
        return 0, 0
    ids["sensor_ids"] = sensor_ids
    dropped = bind.execute(
        text("""
            DELETE FROM timed_belief d
            USING timed_belief k
            WHERE d.source_id = :duplicate AND d.sensor_id = ANY(:sensor_ids)
              AND k.source_id = :keep AND k.sensor_id = d.sensor_id
              AND k.event_start = d.event_start AND k.belief_horizon = d.belief_horizon
              AND k.cumulative_probability = d.cumulative_probability
            """),
        ids,
    ).rowcount
    moved = bind.execute(
        text("""
            UPDATE timed_belief SET source_id = :keep
            WHERE source_id = :duplicate AND sensor_id = ANY(:sensor_ids)
            """),
        ids,
    ).rowcount
    return moved, dropped


def _merge_annotations(bind, keep: int, duplicate: int):
    """Move the annotations of the duplicate source to the kept one.

    An annotation the kept source already made (same content, start, belief time and type) is not moved, but merged:
    the kept annotation takes over what it annotates, and the duplicate annotation is deleted.
    """
    ids = dict(keep=keep, duplicate=duplicate)
    same_annotations = """
        SELECT d.id AS duplicate_annotation, k.id AS kept_annotation
        FROM annotation d
        JOIN annotation k
          ON k.source_id = :keep AND k.content = d.content AND k.start = d.start
         AND k.belief_time IS NOT DISTINCT FROM d.belief_time AND k.type = d.type
        WHERE d.source_id = :duplicate
    """
    for link_table, annotated_column in ANNOTATION_LINK_TABLES.items():
        bind.execute(
            text(f"""
                INSERT INTO {link_table} ({annotated_column}, annotation_id)
                SELECT l.{annotated_column}, same.kept_annotation
                FROM {link_table} l
                JOIN ({same_annotations}) AS same ON l.annotation_id = same.duplicate_annotation
                ON CONFLICT DO NOTHING
                """),
            ids,
        )
    # Their links cascade.
    bind.execute(
        text(
            f"DELETE FROM annotation WHERE id IN (SELECT duplicate_annotation FROM ({same_annotations}) AS same)"
        ),
        ids,
    )
    bind.execute(
        text("UPDATE annotation SET source_id = :keep WHERE source_id = :duplicate"),
        ids,
    )


def _remap_json_references(bind, mapping: dict[int, int]):
    """Point source IDs stored in JSON columns at the sources their sources are merged into.

    When the attributes of a data source change, its attributes hash is recomputed,
    unless the hash did not match its attributes to begin with (attributes set after its creation are not hashed).
    """
    for table, column, condition in JSON_REFERENCE_COLUMNS:
        hash_column = ", attributes_hash" if table == "data_source" else ""
        where = f"({column}::text LIKE '%\"source%' OR {column}::text LIKE '%\"user_source_ids\"%')"
        if condition:
            where += f" AND {condition}"
        rows = bind.execute(
            text(f"SELECT id, {column}{hash_column} FROM {table} WHERE {where}")
        ).all()
        for row in rows:
            value = row[1]
            new_value = _remap_source_ids(value, mapping)
            if new_value == value:
                continue
            params = dict(id=row[0], value=json.dumps(new_value))
            assignments = f"{column} = CAST(:value AS jsonb)"
            if table == "data_source":
                old_hash = bytes(row[2]) if row[2] is not None else None
                if old_hash is not None and old_hash == _hash(value):
                    params["hash"] = _hash(new_value)
                    assignments += ", attributes_hash = :hash"
            bind.execute(
                text(f"UPDATE {table} SET {assignments} WHERE id = :id"), params
            )


def _remap_source_ids(value, mapping: dict[int, int]):
    """Return a copy of a JSON value, with the source IDs it holds mapped."""
    if isinstance(value, list):
        return [_remap_source_ids(item, mapping) for item in value]
    if not isinstance(value, dict):
        return value
    remapped = {}
    for key, item in value.items():
        if key in SOURCE_LIST_KEYS and isinstance(item, list):
            ids = [
                mapping.get(i, i) if _is_id(i) else _remap_source_ids(i, mapping)
                for i in item
            ]
            # Two sources merged into one leave one reference.
            remapped[key] = [
                i for n, i in enumerate(ids) if not _is_id(i) or i not in ids[:n]
            ]
        elif key == SOURCE_KEY and "sensor" in value and _is_id(item):
            remapped[key] = mapping.get(item, item)
        else:
            remapped[key] = _remap_source_ids(item, mapping)
    return remapped


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def upgrade():
    """Rename the snake_case keys of the stored configs to kebab-case, store prices as sensor references, and recompute the hashes."""
    _migrate(to_kebab_case=True)


def downgrade():
    """Rename the kebab-case keys of the stored configs back to snake_case, store prices as bare sensor IDs, and recompute the hashes."""
    _migrate(to_kebab_case=False)
