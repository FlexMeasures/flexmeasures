"""Tests for automation monitoring subscriptions: which accounts a user may monitor, and setting them."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from flexmeasures.data.models.automations import AutomationMonitoring
from flexmeasures.data.models.user import User
from flexmeasures.data.services.automation_monitoring import (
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
    assert subscriptions == [(user.account, True)]

    set_monitored_accounts(user, [])
    assert get_monitored_account_ids(user) == set()
    assert fresh_db.session.scalars(select(AutomationMonitoring)).all() == []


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
