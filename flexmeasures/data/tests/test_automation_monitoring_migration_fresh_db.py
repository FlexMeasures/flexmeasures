"""Test the backfill of the automation_monitoring migration, while the migration is still unreleased.

Per .github/instructions/testing.instructions.md ("Tests of a data migration"), these tests run the
migration's own upgrade() against a real database, and are to be removed in the release cycle after
the release that ships the migration.
"""

from __future__ import annotations

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from flexmeasures.data import db
from flexmeasures.data.migrations.versions import (
    e872b1143fef_add_automation_monitoring_table as migration,
)
from flexmeasures.data.models.automations import AutomationMonitoring
from flexmeasures.data.models.user import Account, Role
from flexmeasures.data.services.users import find_user_by_email


def _run_migration_upgrade():
    """Run the migration's upgrade() against the test database, as `alembic upgrade` would."""
    AutomationMonitoring.__table__.drop(db.engine)
    db.session.commit()
    ctx = MigrationContext.configure(db.session.connection())
    with Operations.context(ctx):
        migration.upgrade()
    db.session.commit()


def _monitored_account_ids(user_id: int) -> set[int]:
    return set(
        db.session.scalars(
            select(AutomationMonitoring.account_id).where(
                AutomationMonitoring.user_id == user_id
            )
        ).all()
    )


def test_backfill_subscribes_admins_to_their_own_and_consultants_to_all_clients(
    fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """Each account admin monitors their own account; each consultant every client account of theirs, at any depth."""
    consultancy = setup_accounts_fresh_db["Consultancy"]
    client = setup_accounts_fresh_db["ConsultancyClient"]
    # A client of the client, to exercise the recursive term, and a cycle back to the consultancy,
    # to exercise the path guard (a cycle in this single-parent graph must run through the root).
    nested_client = Account(
        name="Test Nested Client Account", consultancy_account_id=client.id
    )
    db.session.add(nested_client)
    consultancy.consultancy_account_id = client.id
    db.session.commit()

    _run_migration_upgrade()

    consultant = find_user_by_email("test_consultant@seita.nl")
    # The recursive term reaches the client's client, and the path guard keeps the cycle from looping or duplicating rows.
    assert _monitored_account_ids(consultant.id) == {
        client.id,
        nested_client.id,
        consultancy.id,
    }

    for email, account in (
        ("test_prosumer_user_2@seita.nl", setup_accounts_fresh_db["Prosumer"]),
        ("test_dummy_account_admin@seita.nl", setup_accounts_fresh_db["Dummy"]),
    ):
        admin = find_user_by_email(email)
        assert _monitored_account_ids(admin.id) == {account.id}

    # A plain user is subscribed to nothing.
    plain = find_user_by_email("test_prosumer_user_3@seita.nl")
    assert _monitored_account_ids(plain.id) == set()


def test_backfill_gives_a_user_who_is_admin_and_consultant_both(
    fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """A user holding both roles gets their own account (as admin) and the client accounts (as consultant), without duplicates."""
    client = setup_accounts_fresh_db["ConsultancyClient"]
    consultant = find_user_by_email("test_consultant@seita.nl")
    consultant.roles.append(
        db.session.scalars(select(Role).filter_by(name="account-admin")).one()
    )
    db.session.commit()

    _run_migration_upgrade()

    rows = db.session.scalars(
        select(AutomationMonitoring.account_id).where(
            AutomationMonitoring.user_id == consultant.id
        )
    ).all()
    assert sorted(rows) == sorted({consultant.account_id, client.id})
