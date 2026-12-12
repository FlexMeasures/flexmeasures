"""The notifications dialogue shows a subscription that no longer takes effect, so that a user can see why no mail arrives."""

from __future__ import annotations

import re

from flask import url_for

from flexmeasures.auth.policy import CONSULTANT_ROLE
from flexmeasures.data.services.automation_monitoring import (
    get_notification_subscriptions,
    set_monitored_accounts,
)
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.ui.tests.utils import login, logout


def test_a_subscription_without_the_consultant_role_is_shown_with_a_warning(
    client, fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """A consultant who lost the role still sees the client organisation ticked and disabled, with a warning, and cannot add another."""
    consultant = find_user_by_email("test_consultant@seita.nl")
    client_account_id = setup_accounts_fresh_db["ConsultancyClient"].id
    set_monitored_accounts(consultant, [client_account_id])
    consultant.flexmeasures_roles = [
        role for role in consultant.flexmeasures_roles if role.name != CONSULTANT_ROLE
    ]
    fresh_db.session.commit()

    login(client, "test_consultant@seita.nl", "testtest")
    page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    logout(client)

    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert (
        "The ticked client organisations have no effect until you have the consultant role again"
        in html
    )
    # The client organisation is still listed, ticked, and refused for editing.
    client_checkbox = _checkbox(html, client_account_id)
    assert "checked" in client_checkbox
    assert "disabled" in client_checkbox
    # Their own organisation is offered as usual, so the dialogue still saves.
    own_checkbox = _checkbox(html, consultant.account_id)
    assert "checked" not in own_checkbox
    assert "disabled" not in own_checkbox


def _checkbox(html: str, account_id: int) -> str:
    """Return the dialogue's checkbox tag for this account."""
    match = re.search(rf'<input[^>]*value="{account_id}"[^>]*>', html)
    assert match is not None, f"no checkbox for account {account_id}"
    return match.group(0)


def test_the_subscription_of_a_lost_role_is_reported_as_ineffective(
    fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """The dialogue's rows say whether a subscription is effective, which is what the warning rests on."""
    consultant = find_user_by_email("test_consultant@seita.nl")
    client_account_id = setup_accounts_fresh_db["ConsultancyClient"].id
    set_monitored_accounts(consultant, [client_account_id])
    consultant.flexmeasures_roles = [
        role for role in consultant.flexmeasures_roles if role.name != CONSULTANT_ROLE
    ]
    fresh_db.session.commit()

    rows = {
        row.account.id: (row.subscribed, row.effective)
        for row in get_notification_subscriptions(consultant)
    }

    assert rows == {
        consultant.account_id: (False, True),
        client_account_id: (True, False),
    }
