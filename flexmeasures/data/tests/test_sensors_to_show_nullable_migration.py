"""Checks for the migration that lets sensors_to_show be NULL (graphs never chosen), apart from [] (no graphs)."""

import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType


def _sensors_to_show_column(connection) -> tuple[str, str | None]:
    return connection.execute(
        text(
            "SELECT is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'generic_asset' AND column_name = 'sensors_to_show'"
        )
    ).one()


def test_migration_turns_empty_sensors_to_show_into_null_and_back(
    fresh_db, monkeypatch
):
    """The upgrade makes every [] NULL, keeping chosen graphs, and the downgrade makes NULL [] again."""
    asset_type = GenericAssetType(name="test type for the sensors_to_show migration")
    fresh_db.session.add(asset_type)
    unset = GenericAsset(name="graphs never chosen", generic_asset_type=asset_type)
    json_null = GenericAsset(
        name="graphs never chosen, as JSON null", generic_asset_type=asset_type
    )
    chosen = GenericAsset(
        name="graphs chosen",
        generic_asset_type=asset_type,
        sensors_to_show=[{"title": "Power", "plots": [{"sensor": 1}]}],
    )
    fresh_db.session.add_all([unset, json_null, chosen])
    fresh_db.session.flush()

    connection = fresh_db.session.connection()
    # Before the migration, the column is NOT NULL and defaults to []
    connection.execute(
        text("UPDATE generic_asset SET sensors_to_show = '[]'::jsonb WHERE id = :id"),
        dict(id=unset.id),
    )
    connection.execute(
        text("UPDATE generic_asset SET sensors_to_show = 'null'::jsonb WHERE id = :id"),
        dict(id=json_null.id),
    )
    connection.execute(
        text(
            "ALTER TABLE generic_asset ALTER COLUMN sensors_to_show SET DEFAULT '[]'::json, "
            "ALTER COLUMN sensors_to_show SET NOT NULL"
        )
    )

    migration = importlib.import_module(
        "flexmeasures.data.migrations.versions.a56d565a6037_sensors_to_show_nullable"
    )
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )

    def stored(asset):
        return connection.execute(
            text("SELECT sensors_to_show FROM generic_asset WHERE id = :id"),
            dict(id=asset.id),
        ).scalar_one()

    def is_sql_null(asset) -> bool:
        return connection.execute(
            text("SELECT sensors_to_show IS NULL FROM generic_asset WHERE id = :id"),
            dict(id=asset.id),
        ).scalar_one()

    migration.upgrade()
    assert is_sql_null(unset)
    assert is_sql_null(json_null)
    assert stored(chosen) == [{"title": "Power", "plots": [{"sensor": 1}]}]
    assert _sensors_to_show_column(connection) == ("YES", None)

    # A JSON null, as an ORM stores None without none_as_null, is turned into [] as well
    connection.execute(
        text("UPDATE generic_asset SET sensors_to_show = 'null'::jsonb WHERE id = :id"),
        dict(id=json_null.id),
    )
    migration.downgrade()
    assert stored(unset) == []
    assert stored(json_null) == []
    assert stored(chosen) == [{"title": "Power", "plots": [{"sensor": 1}]}]
    is_nullable, default = _sensors_to_show_column(connection)
    assert is_nullable == "NO"
    assert default.startswith("'[]'")
