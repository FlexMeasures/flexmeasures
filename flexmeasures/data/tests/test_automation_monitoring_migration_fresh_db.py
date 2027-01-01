"""Test the automation_monitoring migration, while the migration is still unreleased.

Per .github/instructions/testing.instructions.md ("Tests of a data migration"), these tests run the
migration's own upgrade() against a real database, and are to be removed in the release cycle after
the release that ships the migration.
"""

from __future__ import annotations

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select

from flexmeasures.data import db
from flexmeasures.data.migrations.versions import (
    e872b1143fef_add_automation_monitoring_table as migration,
)
from flexmeasures.data.models.automations import AutomationMonitoring


def _run_migration_upgrade():
    """Run the migration's upgrade() against the test database, as `alembic upgrade` would.

    On a connection of its own, closed afterwards, so the test session's connection is left clean.
    """
    db.session.commit()
    AutomationMonitoring.__table__.drop(db.engine)
    connection = db.engine.connect()
    try:
        ctx = MigrationContext.configure(connection)
        with Operations.context(ctx):
            migration.upgrade()
        connection.commit()
    finally:
        connection.close()
    db.session.expire_all()


def test_upgrade_creates_an_empty_choice_table(
    fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """The table starts out empty: subscriptions default to the role at send time, so nothing is backfilled."""
    _run_migration_upgrade()

    columns = {
        column["name"]
        for column in inspect(db.engine).get_columns("automation_monitoring")
    }
    assert {"id", "user_id", "account_id", "subscribed"} <= columns
    assert db.session.scalars(select(AutomationMonitoring.id)).all() == []

    # An explicit unsubscribe can be stored.
    db.session.add(AutomationMonitoring(user_id=1, account_id=1, subscribed=False))
    db.session.commit()
    assert (
        db.session.scalars(
            select(AutomationMonitoring.subscribed).where(
                AutomationMonitoring.user_id == 1
            )
        ).one()
        is False
    )
