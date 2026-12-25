"""Checks on the JSON columns of all models."""

from sqlalchemy import JSON

from flexmeasures.data import db


def test_nullable_json_columns_store_none_as_sql_null(app):
    """Every nullable JSON (or JSONB) column stores None as SQL NULL, so that an IS NULL query finds it.

    Without none_as_null, SQLAlchemy stores None as the JSON value null, which IS NULL misses:
    a migration or query looking for unset values then skips those rows.
    """
    json_columns = [
        column
        for table in db.Model.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, JSON) and column.nullable
    ]
    assert (
        json_columns
    ), "expected at least one nullable JSON column (e.g. generic_asset.sensors_to_show)"
    for column in json_columns:
        assert column.type.none_as_null is True, (
            f"{column.table.name}.{column.name} is a nullable JSON column, so it should use none_as_null=True,"
            " or None is stored as the JSON value null rather than as SQL NULL."
        )
