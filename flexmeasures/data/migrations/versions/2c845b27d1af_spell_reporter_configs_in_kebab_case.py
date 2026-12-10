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
No other data source can already hold a renamed config, as these reporters refused kebab-case config fields before, so the new hashes clash with none.

Revision ID: 2c845b27d1af
Revises: 579b6c3cb52f
Create Date: 2026-12-09 15:00:00.000000

"""

import hashlib
import json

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
    rows = bind.execute(
        text(
            "SELECT id, model, attributes FROM data_source "
            "WHERE model IN ('PandasReporter', 'ProfitOrLossReporter')"
        )
    ).fetchall()
    for row_id, model, attributes in rows:
        if not isinstance(attributes, dict):
            continue
        config = (attributes.get("data_generator") or {}).get("config")
        if not isinstance(config, dict):
            continue
        if not _rename_config(model, config, to_kebab_case):
            continue
        bind.execute(
            text(
                "UPDATE data_source "
                "SET attributes = CAST(:a AS jsonb), attributes_hash = :h "
                "WHERE id = :id"
            ),
            {"a": json.dumps(attributes), "h": _hash(attributes), "id": row_id},
        )


def upgrade():
    """Rename the snake_case keys of the stored configs to kebab-case, store prices as sensor references, and recompute the hashes."""
    _migrate(to_kebab_case=True)


def downgrade():
    """Rename the kebab-case keys of the stored configs back to snake_case, store prices as bare sensor IDs, and recompute the hashes."""
    _migrate(to_kebab_case=False)
