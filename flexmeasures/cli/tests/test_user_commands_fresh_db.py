"""Tests for the ``users`` and ``roles`` commands, which Flask-Security provides."""

import pytest

from flexmeasures.data.services.users import find_user_by_email

EMAIL = "test_prosumer_user@seita.nl"


def run(app, *args: str) -> bool:
    """Run a command, and return whether it reported success."""
    return app.test_cli_runner().invoke(args=args).exit_code == 0


def role_names(fresh_db) -> set[str]:
    fresh_db.session.expire_all()
    return {role.name for role in find_user_by_email(EMAIL).flexmeasures_roles}


@pytest.mark.parametrize("active", [True, False])
def test_add_and_remove_role(app, fresh_db, setup_roles_users_fresh_db, active):
    """The roles of a user can be changed also while the user is inactive."""
    if not active:
        assert run(app, "users", "deactivate", EMAIL)
    original_roles = role_names(fresh_db)
    assert "consultant" not in original_roles

    assert run(app, "roles", "add", EMAIL, "consultant")
    assert role_names(fresh_db) == original_roles | {"consultant"}
    # Adding a role the user already has is refused.
    assert not run(app, "roles", "add", EMAIL, "consultant")

    # An inactive user still has no rights, whatever their roles.
    user = find_user_by_email(EMAIL)
    assert user.active is active
    assert bool(user.roles) is active

    assert run(app, "roles", "remove", EMAIL, "consultant")
    assert role_names(fresh_db) == original_roles
    # Removing a role the user does not have is refused.
    assert not run(app, "roles", "remove", EMAIL, "consultant")
