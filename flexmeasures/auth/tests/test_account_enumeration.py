"""Login, token and password recovery answers do not tell whether a user with some email address exists."""

import re

import pytest
from flask import url_for
from flask_login import logout_user

from flexmeasures.data.models.user import Role
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.auth.policy import ACCOUNT_READER_ROLE

KNOWN = "test_prosumer_user@seita.nl"
UNKNOWN = "nobody-at-all@seita.nl"


@pytest.fixture(autouse=True)
def logged_out():
    yield
    logout_user()


def visible_text(response) -> str:
    """The page's text without its tags and the email address we sent, which the form shows back."""
    text = re.sub(r"<[^>]+>", " ", response.get_data(as_text=True))
    text = text.replace(KNOWN, "<email>").replace(UNKNOWN, "<email>")
    text = re.sub(r'value="[^"]*"', "", text)
    return " ".join(text.split())


def test_token_endpoint_answers_unknown_email_like_wrong_password(
    app, client, setup_roles_users
):
    url = url_for("flexmeasures_api.request_auth_token")
    wrong_password = client.post(url, json=dict(email=KNOWN, password="wrong"))
    unknown_email = client.post(url, json=dict(email=UNKNOWN, password="wrong"))
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json == unknown_email.json


def test_login_form_answers_unknown_email_like_wrong_password(
    app, client, setup_roles_users
):
    url = url_for("security.login")
    wrong_password = client.post(url, data=dict(email=KNOWN, password="wrong"))
    unknown_email = client.post(url, data=dict(email=UNKNOWN, password="wrong"))
    assert wrong_password.status_code == unknown_email.status_code
    assert visible_text(wrong_password) == visible_text(unknown_email)
    assert "does not exist" not in visible_text(unknown_email)


def test_password_recovery_answers_alike_for_every_email(
    app, db, client, setup_roles_users
):
    url = url_for("security.forgot_password")
    with app.mail.record_messages() as outbox:
        known = client.post(url, data=dict(email=KNOWN))
        unknown = client.post(url, data=dict(email=UNKNOWN))
    assert len(outbox) == 1  # only the known user gets instructions
    assert known.status_code == unknown.status_code == 200
    assert visible_text(known) == visible_text(unknown)

    # A user without self-service recovery gets no mail, and the same answer
    user = find_user_by_email(KNOWN)
    original_roles = list(user.flexmeasures_roles)
    reader_role = Role.query.filter_by(name=ACCOUNT_READER_ROLE).one_or_none()
    if reader_role is None:
        reader_role = Role(name=ACCOUNT_READER_ROLE)
        db.session.add(reader_role)
    user.flexmeasures_roles = [reader_role]
    db.session.flush()
    try:
        with app.mail.record_messages() as outbox:
            without_grant = client.post(url, data=dict(email=KNOWN))
        assert not outbox
        assert without_grant.status_code == 200
        assert visible_text(without_grant) == visible_text(unknown)
        assert "unavailable" not in visible_text(without_grant)
    finally:
        user.flexmeasures_roles = original_roles
        db.session.flush()


def test_password_recovery_shows_its_message_once(app, client, setup_roles_users):
    """The page that answers a recovery request shows the flashed message only once."""
    response = client.post(url_for("security.forgot_password"), data=dict(email=KNOWN))
    assert response.status_code == 200
    assert (
        visible_text(response).count(
            "Instructions to reset your password have been sent"
        )
        == 1
    )
