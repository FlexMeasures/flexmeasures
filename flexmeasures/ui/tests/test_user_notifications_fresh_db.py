"""The notifications dialogue shows a subscription that no longer takes effect, so that a user can see why no mail arrives."""

from __future__ import annotations

import re

from flask import url_for

from flexmeasures.data.services.automation_monitoring import (
    get_notification_subscriptions,
    set_monitored_accounts,
)
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.ui.tests.utils import login, logout


def _tick_own_and_move(fresh_db, setup_accounts_fresh_db, email: str):
    """A plain user ticks their own organisation (an explicit choice), then is moved to another organisation."""
    user = find_user_by_email(email)
    left_account_id = user.account_id
    set_monitored_accounts(user, [left_account_id])
    user.account = setup_accounts_fresh_db["Dummy"]
    fresh_db.session.commit()
    return user, left_account_id


def test_a_subscription_to_the_organisation_a_user_left_is_shown_with_a_warning(
    client, fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """A user moved to another organisation still sees the one they left ticked and disabled, with a warning, and cannot add another."""
    user, left_account_id = _tick_own_and_move(
        fresh_db, setup_accounts_fresh_db, "test_prosumer_user@seita.nl"
    )

    login(client, "test_prosumer_user@seita.nl", "testtest")
    page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    logout(client)

    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert (
        "The ticked organisations have no effect until you may monitor them again"
        in html
    )
    # The organisation they left is still listed, ticked, and refused for editing.
    left_checkbox = _checkbox(html, left_account_id)
    assert "checked" in left_checkbox
    assert "disabled" in left_checkbox
    # Their new organisation is offered as usual, so the dialogue still saves.
    own_checkbox = _checkbox(html, user.account_id)
    assert "checked" not in own_checkbox
    assert "disabled" not in own_checkbox


def _checkbox(html: str, account_id: int) -> str:
    """Return the dialogue's checkbox tag for this account."""
    match = re.search(rf'<input[^>]*value="{account_id}"[^>]*>', html)
    assert match is not None, f"no checkbox for account {account_id}"
    return match.group(0)


def test_the_subscription_to_a_left_organisation_is_reported_as_ineffective(
    fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """The dialogue's rows say whether a subscription is effective, which is what the warning rests on."""
    user, left_account_id = _tick_own_and_move(
        fresh_db, setup_accounts_fresh_db, "test_prosumer_user@seita.nl"
    )

    rows = {
        row.account.id: (row.subscribed, row.effective)
        for row in get_notification_subscriptions(user)
    }

    assert rows == {
        user.account_id: (False, True),
        left_account_id: (True, False),
    }
