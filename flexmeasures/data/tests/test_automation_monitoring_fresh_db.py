"""Tests for automation monitoring subscriptions: which accounts a user may monitor, and setting them."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from flexmeasures.data.models.automations import AutomationMonitoring
from flexmeasures.data.models.user import Account, Role, User
from flexmeasures.auth.policy import CONSULTANT_ROLE
from flexmeasures.data.services.automation_monitoring import (
    get_effective_monitored_account_ids,
    get_monitored_account_ids,
    get_notification_subscriptions,
    get_subscribable_accounts,
    set_monitored_accounts,
)
from flexmeasures.data.services.users import find_user_by_email


def _user(email: str) -> User:
    return find_user_by_email(email)


def test_plain_user_may_subscribe_only_to_own_account(
    fresh_db, setup_roles_users_fresh_db
):
    """A user without the consultant role can only monitor their own account."""
    user = _user("test_prosumer_user@seita.nl")
    subscribable = get_subscribable_accounts(user)
    assert [account.name for account in subscribable] == ["Test Prosumer Account"]


def test_consultant_may_subscribe_to_client_accounts(
    fresh_db, setup_roles_users_fresh_db
):
    """A consultant may monitor their own account and every client account of it."""
    consultant = _user("test_consultant@seita.nl")
    subscribable = get_subscribable_accounts(consultant)
    assert {account.name for account in subscribable} == {
        "Test Consultancy Account",
        "Test ConsultancyClient Account",
    }


def test_set_monitored_accounts_roundtrip(fresh_db, setup_roles_users_fresh_db):
    """Setting subscriptions replaces the old ones, and is read back by get_monitored_account_ids."""
    user = _user("test_prosumer_user@seita.nl")
    account_id = user.account_id
    assert get_monitored_account_ids(user) == set()

    set_monitored_accounts(user, [account_id])
    assert get_monitored_account_ids(user) == {account_id}

    subscriptions = get_notification_subscriptions(user)
    assert [(row.account, row.subscribed, row.effective) for row in subscriptions] == [
        (user.account, True, True)
    ]

    set_monitored_accounts(user, [])
    assert get_monitored_account_ids(user) == set()
    # The untick is an explicit choice, not just a missing row.
    row = fresh_db.session.scalars(select(AutomationMonitoring)).one()
    assert row.account_id == account_id and row.subscribed is False


def test_set_monitored_accounts_refuses_other_accounts(
    fresh_db, setup_roles_users_fresh_db
):
    """A user cannot subscribe to an account they may not monitor."""
    user = _user("test_prosumer_user@seita.nl")
    other_account_id = fresh_db.session.execute(
        select(User.account_id).where(User.email == "test_dummy_user_3@seita.nl")
    ).scalar_one()
    with pytest.raises(ValueError, match="may not monitor"):
        set_monitored_accounts(user, [other_account_id])
    assert get_monitored_account_ids(user) == set()


def test_consultant_can_subscribe_to_client_account_but_not_to_unrelated_account(
    fresh_db, setup_roles_users_fresh_db
):
    """A consultant may monitor a client account, but not an account outside the consultancy chain."""
    consultant = _user("test_consultant@seita.nl")
    client_account_id = fresh_db.session.execute(
        select(User.account_id).where(User.email == "test_consultant_client@seita.nl")
    ).scalar_one()
    set_monitored_accounts(consultant, [client_account_id])
    assert get_monitored_account_ids(consultant) == {client_account_id}

    prosumer_account_id = fresh_db.session.execute(
        select(User.account_id).where(User.email == "test_prosumer_user@seita.nl")
    ).scalar_one()
    with pytest.raises(ValueError, match="may not monitor"):
        set_monitored_accounts(consultant, [prosumer_account_id])


def _client_account_id(fresh_db) -> int:
    return fresh_db.session.scalars(
        select(User.account_id).where(User.email == "test_consultant_client@seita.nl")
    ).one()


def test_a_subscription_counts_only_while_the_user_may_monitor_the_account(
    fresh_db, setup_roles_users_fresh_db
):
    """Losing the consultant role keeps the client subscription, but it takes no effect until the role is back."""
    consultant = _user("test_consultant@seita.nl")
    client_account_id = _client_account_id(fresh_db)
    set_monitored_accounts(consultant, [client_account_id])
    assert get_effective_monitored_account_ids(consultant) == {client_account_id}

    consultant.flexmeasures_roles = [
        role for role in consultant.flexmeasures_roles if role.name != CONSULTANT_ROLE
    ]
    fresh_db.session.commit()

    # The subscription is still there, so it comes back with the role.
    assert get_monitored_account_ids(consultant) == {client_account_id}
    assert get_effective_monitored_account_ids(consultant) == set()

    consultant.roles.append(
        fresh_db.session.scalars(select(Role).filter_by(name=CONSULTANT_ROLE)).one()
    )
    fresh_db.session.commit()

    assert get_effective_monitored_account_ids(consultant) == {client_account_id}


def test_a_subscription_to_the_account_the_user_left_takes_no_effect(
    fresh_db, setup_roles_users_fresh_db
):
    """A user moved to another account keeps the subscription of the account they left, which no longer counts."""
    user = _user("test_prosumer_user@seita.nl")
    own_account_id = user.account_id
    set_monitored_accounts(user, [own_account_id])
    assert get_effective_monitored_account_ids(user) == {own_account_id}

    user.account = fresh_db.session.scalars(
        select(Account).filter_by(name="Test Dummy Account")
    ).one()
    fresh_db.session.commit()

    assert get_monitored_account_ids(user) == {own_account_id}
    assert get_effective_monitored_account_ids(user) == set()


def test_saving_subscriptions_keeps_a_subscription_that_takes_no_effect(
    fresh_db, setup_roles_users_fresh_db
):
    """Saving replaces only the subscribable subscriptions, so a stale one survives an unrelated save and comes back with the role."""
    consultant = _user("test_consultant@seita.nl")
    client_account_id = _client_account_id(fresh_db)
    set_monitored_accounts(consultant, [client_account_id])
    consultant.flexmeasures_roles = [
        role for role in consultant.flexmeasures_roles if role.name != CONSULTANT_ROLE
    ]
    fresh_db.session.commit()

    set_monitored_accounts(consultant, [consultant.account_id])

    assert get_monitored_account_ids(consultant) == {
        consultant.account_id,
        client_account_id,
    }


def test_the_role_decides_the_default_subscription(
    fresh_db, setup_roles_users_fresh_db
):
    """Without an explicit choice, account admins are subscribed to their own account and consultants to each client account; other users to nothing."""
    admin = _user("test_prosumer_user_2@seita.nl")
    assert get_monitored_account_ids(admin) == set()
    assert get_effective_monitored_account_ids(admin) == {admin.account_id}

    consultant = _user("test_consultant@seita.nl")
    client_account_id = _client_account_id(fresh_db)
    assert get_effective_monitored_account_ids(consultant) == {client_account_id}

    plain = _user("test_prosumer_user@seita.nl")
    assert get_effective_monitored_account_ids(plain) == set()


def test_an_explicit_untick_overrides_the_role_default(
    fresh_db, setup_roles_users_fresh_db
):
    """An account admin who unticks their own account stays unsubscribed, also across later saves."""
    admin = _user("test_prosumer_user_2@seita.nl")
    assert get_effective_monitored_account_ids(admin) == {admin.account_id}

    set_monitored_accounts(admin, [])
    assert get_effective_monitored_account_ids(admin) == set()

    set_monitored_accounts(admin, [admin.account_id])
    set_monitored_accounts(admin, [])
    assert get_effective_monitored_account_ids(admin) == set()
