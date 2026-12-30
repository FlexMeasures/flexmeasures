"""Test the migration that adds system notifications, while it is still unreleased.

To be removed in the release cycle after the release that ships the migration,
see .github/instructions/testing.instructions.md ("Tests of a data migration").
"""

from __future__ import annotations

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from flexmeasures.data import db
from flexmeasures.data.migrations.versions import (
    c7e15b9a3d42_add_system_notifications as migration,
)
from flexmeasures.data.models.system_notifications import (
    SystemNotification,
    SystemNotificationSubscription,
    SystemNotificationType,
)
from flexmeasures.data.services.system_notifications import (
    get_system_notification_types,
)

MODELS = (SystemNotification, SystemNotificationSubscription, SystemNotificationType)
TABLES = {model.__tablename__ for model in MODELS}


def test_migration_matches_the_models_and_adds_the_types(fresh_db):
    """The migration creates the tables as the models describe them, with two types to start with, and can be undone."""
    db.session.commit()
    for model in MODELS:
        model.__table__.drop(db.engine)

    with db.engine.connect() as connection:
        context = MigrationContext.configure(
            connection,
            opts=dict(
                include_object=lambda obj, name, type_, reflected, compare_to: (
                    type_ != "table" or name in TABLES
                )
            ),
        )
        with Operations.context(context):
            migration.upgrade()
            connection.commit()
            assert compare_metadata(context, db.metadata) == []
            assert [
                notification_type.name
                for notification_type in get_system_notification_types()
            ] == ["Downtime", "New releases"]
            db.session.commit()

            migration.downgrade()
            connection.commit()
            assert TABLES.isdisjoint(inspect(connection).get_table_names())

            # Leave the tables in place for the clean-up of the test database.
            migration.upgrade()
            connection.commit()
