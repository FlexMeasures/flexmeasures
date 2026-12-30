"""Listing users, and exporting them as a list of contacts."""

from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import select

from flexmeasures.cli.tests.utils import check_command_ran_without_error
from flexmeasures.data.models.user import Role, User
from flexmeasures.data.services.users import find_user_by_email

ACCOUNT_ADMIN = "test_prosumer_user_2@seita.nl"


def run_list_users(app, *args: str):
    """Run `flexmeasures show users`, imported here as the CLI modules need an app to be imported."""
    from flexmeasures.cli.data_show import list_users

    return app.test_cli_runner().invoke(list_users, args)


def emails_of_account_admins(db) -> set[str]:
    return set(
        db.session.scalars(
            select(User.email).where(
                User.flexmeasures_roles.any(Role.name == "account-admin")
            )
        )
    )


def test_all_users_are_listed(app, fresh_db, setup_roles_users_fresh_db):
    """Without options, every active user is listed."""
    result = run_list_users(app)

    check_command_ran_without_error(result)
    for email in fresh_db.session.scalars(select(User.email)):
        assert email in result.output


def test_contacts_with_a_role_are_exported(
    app, fresh_db, setup_roles_users_fresh_db, tmp_path
):
    """The file holds exactly the users with the role, with whom to address, where, and for which account."""
    account_admins = emails_of_account_admins(fresh_db)
    path = tmp_path / "contacts.csv"

    result = run_list_users(app, "--role", "account-admin", "--to-file", str(path))

    check_command_ran_without_error(result)
    contacts = pd.read_csv(path).set_index("Email")
    assert set(contacts.index) == account_admins
    account_admin = find_user_by_email(ACCOUNT_ADMIN)
    assert contacts.loc[ACCOUNT_ADMIN, "Name"] == account_admin.username
    assert contacts.loc[ACCOUNT_ADMIN, "Account"] == account_admin.account.name


@pytest.mark.parametrize("include_inactive", [False, True])
def test_inactive_users_are_listed_on_request(
    app, fresh_db, setup_roles_users_fresh_db, include_inactive
):
    find_user_by_email(ACCOUNT_ADMIN).active = False
    fresh_db.session.commit()

    result = run_list_users(app, *["--include-inactive"] * include_inactive)

    check_command_ran_without_error(result)
    assert (ACCOUNT_ADMIN in result.output) == include_inactive


@pytest.mark.parametrize("role_name", ["no-such-role", "role-without-users"])
def test_an_earlier_export_is_kept_if_there_is_nobody_to_list(
    app, fresh_db, setup_roles_users_fresh_db, tmp_path, role_name
):
    """A mistyped role fails the command, rather than replacing the contacts by an empty list."""
    fresh_db.session.add(Role(name="role-without-users"))
    fresh_db.session.commit()
    path = tmp_path / "contacts.csv"
    path.write_text("earlier export")

    result = run_list_users(app, "--role", role_name, "--to-file", str(path))

    assert result.exit_code == 1
    assert path.read_text() == "earlier export"
