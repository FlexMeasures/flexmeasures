"""The pages where admins send notifications, and the choice of notifications in the dialogue on the user pages."""

from __future__ import annotations

import re

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures.data.models.system_notifications import SystemNotification
from flexmeasures.data.services.system_notifications import (
    get_subscribers,
    set_system_notification_types,
)
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.ui.tests.utils import login, logout

ADMIN = "test_admin_user@seita.nl"
ACCOUNT_ADMIN = "test_prosumer_user_2@seita.nl"


@pytest.fixture
def as_user(client, fresh_db, setup_roles_users_fresh_db):
    """Log in as the user with the given email address, and log out afterwards."""
    fresh_db.session.commit()
    yield lambda email: login(client, email, "testtest")
    logout(client)


def form_data(notification_type, **overrides) -> dict:
    return {
        "title": "Upgrade <b>soon</b>",
        "type_id": notification_type.id,
        "body": "Line 1\r\nLine 2 & more",
        **overrides,
    }


def test_sending_a_notification_adds_it_to_the_history(
    app, client, fresh_db, as_user, system_notification_types_fresh_db
):
    """An admin sends a notification, which then shows in the history, with its text escaped."""
    downtime, _ = system_notification_types_fresh_db
    recipients = {user.email for user in get_subscribers(downtime)}
    as_user(ADMIN)

    with app.mail.record_messages() as outbox:
        response = client.post(url_for("NotificationUI:post"), data=form_data(downtime))

    assert response.status_code == 302
    assert response.location.startswith(url_for("NotificationUI:history"))
    assert {message.recipients[0] for message in outbox} == recipients
    assert "/logged-in-user" in outbox[0].body

    page = client.get(url_for("NotificationUI:history")).get_data(as_text=True)
    assert "Upgrade &lt;b&gt;soon&lt;/b&gt;" in page
    assert "Upgrade <b>soon</b>" not in page
    assert "Line 1\nLine 2 &amp; more" in page
    assert find_user_by_email(ADMIN).username in page


@pytest.mark.parametrize(
    "invalid",
    [
        {"title": ""},
        {"title": "Hi\nBcc: somebody@example.com"},
        {"body": " "},
        {"type_id": 987654},
    ],
)
def test_an_invalid_form_sends_nothing(
    app, client, fresh_db, as_user, system_notification_types_fresh_db, invalid
):
    """The form comes back with what was filled in, and nobody is emailed."""
    downtime, _ = system_notification_types_fresh_db
    data = form_data(downtime, **invalid)
    as_user(ADMIN)

    with app.mail.record_messages() as outbox:
        response = client.post(url_for("NotificationUI:post"), data=data)

    assert response.status_code == 200
    assert "text-danger" in response.get_data(as_text=True)
    assert outbox == []
    assert fresh_db.session.scalars(select(SystemNotification)).all() == []


def test_a_form_from_elsewhere_sends_nothing(
    app, client, as_user, system_notification_types_fresh_db, monkeypatch
):
    """Without a CSRF token, so possibly sent by a page elsewhere, nobody is emailed."""
    downtime, _ = system_notification_types_fresh_db
    data = form_data(downtime)
    as_user(ADMIN)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)

    with app.mail.record_messages() as outbox:
        response = client.post(url_for("NotificationUI:post"), data=data)

    assert "The CSRF token is missing." in response.get_data(as_text=True)
    assert outbox == []


def test_without_subscribers_the_form_is_kept(
    client, fresh_db, as_user, system_notification_types_fresh_db
):
    """If nobody is subscribed, the admin hears so, and does not lose the text."""
    downtime, _ = system_notification_types_fresh_db
    data = form_data(downtime)
    for user in get_subscribers(downtime):
        set_system_notification_types(user, [])
    fresh_db.session.commit()
    as_user(ADMIN)

    response = client.post(url_for("NotificationUI:post"), data=data)

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Nobody is subscribed" in page
    assert "Line 2 &amp; more" in page


@pytest.mark.parametrize(
    "email, status_code",
    [
        (ADMIN, 200),
        (ACCOUNT_ADMIN, 403),
        ("test_admin_reader_user@seita.nl", 403),
    ],
)
def test_only_admins_reach_the_pages(
    client, as_user, system_notification_types_fresh_db, email, status_code
):
    """The pages and their menu item are for admins only."""
    downtime, _ = system_notification_types_fresh_db
    data = form_data(downtime, title="")
    as_user(email)

    assert client.get(url_for("NotificationUI:index")).status_code == status_code
    assert client.get(url_for("NotificationUI:history")).status_code == status_code
    assert (
        client.post(url_for("NotificationUI:post"), data=data).status_code
        == status_code
    )
    page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    has_menu_item = 'href="/notifications"' in page.get_data(as_text=True)
    assert has_menu_item == (status_code == 200)


def test_the_dialogue_offers_each_type(
    client, fresh_db, as_user, system_notification_types_fresh_db
):
    """The dialogue shows the types with their descriptions, ticked as the user is subscribed, also to their account admin."""
    downtime, releases = system_notification_types_fresh_db
    downtime_id, releases_id = downtime.id, releases.id
    user = find_user_by_email("test_prosumer_user@seita.nl")
    user_id = user.id
    set_system_notification_types(user, [releases_id])
    fresh_db.session.commit()

    def ticked(page) -> dict[int, bool]:
        boxes = re.findall(
            r'<input[^>]*name="system_notification_type_id"[^>]*>',
            page.get_data(as_text=True),
        )
        return {
            int(re.search(r'value="(\d+)"', box).group(1)): "checked" in box.split()
            or "checked>" in box
            for box in boxes
        }

    as_user(ACCOUNT_ADMIN)
    own_page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    assert ticked(own_page) == {downtime_id: True, releases_id: True}
    assert "Planned maintenance" in own_page.get_data(as_text=True)
    user_page = client.get(url_for("UserCrudUI:get", id=user_id))
    assert ticked(user_page) == {downtime_id: False, releases_id: True}
