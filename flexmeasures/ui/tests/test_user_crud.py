import json
import re
from types import SimpleNamespace

import pytest
from flask import render_template_string, url_for
from flask_login import current_user
from sqlalchemy import select

from flexmeasures.auth.policy import ADMIN_ROLE
from flexmeasures.data.models.user import Role
from flexmeasures.data.services.users import find_user_by_email

"""
Testing if the UI crud views do auth checks and display answers.
Actual logic is tested in the API tests.
"""


def _opening_tag(html: str, element_id: str) -> str:
    """The opening tag of the element with this ID, as the page rendered it."""
    match = re.search(rf'<[a-zA-Z][^<>]*\bid="{element_id}"[^<>]*>', html)
    assert match is not None, f"no element with ID {element_id}"
    return match.group(0)


def test_user_list(client, as_admin):
    user_index = client.get(url_for("UserCrudUI:index"), follow_redirects=True)
    assert user_index.status_code == 200
    assert b'<h2 class="fm-listing-title">Users</h2>' in user_index.data
    # Regression test: hovering over a user said "View this asset".
    assert b'title="View this user"' in user_index.data
    assert b"View this asset" not in user_index.data


@pytest.mark.parametrize(
    "query, expect_checked", [({}, False), ({"include_inactive": "1"}, True)]
)
def test_user_list_includes_inactive_users_if_asked(
    client, as_admin, query, expect_checked
):
    """The switch to include inactive users starts out as the URL asks."""
    user_index = client.get(url_for("UserCrudUI:index", **query))
    assert user_index.status_code == 200
    switch = re.search(
        rb'<input\s[^>]*id="inactiveUsersCheckbox"[^>]*>', user_index.data
    )
    assert switch is not None
    assert (b"checked" in switch.group(0)) == expect_checked


@pytest.mark.parametrize(
    "login_fixture, expected_organisations",
    [
        ("as_admin", None),  # every organisation
        ("as_prosumer_account_admin", ["Test Prosumer Account"]),
        ("as_prosumer_user1", []),
    ],
)
def test_user_list_offers_to_create_users_where_allowed(
    client, request, login_fixture, expected_organisations
):
    """The user listing offers to create a user in the organisations where the current user may manage users, if any."""
    request.getfixturevalue(login_fixture)
    user_index = client.get(url_for("UserCrudUI:index"))
    assert user_index.status_code == 200
    offered = re.findall(
        rb'<select class="form-select" id="createUserAccount".*?</select>',
        user_index.data,
        re.S,
    )
    if expected_organisations == []:
        assert b'data-bs-target="#createUserModal"' not in user_index.data
        assert not offered
        return
    assert b'data-bs-target="#createUserModal"' in user_index.data
    names = re.findall(rb"<option value=\"\d+\"[^>]*>([^<]*)</option>", offered[0])
    names = [name.decode() for name in names]
    if expected_organisations is None:
        assert len(names) > 1
        assert names == sorted(names, key=str.lower)
    else:
        assert names == expected_organisations


def organisation_select(page_data: bytes) -> bytes:
    select = re.search(
        rb'<select class="form-select" id="createUserAccount".*?</select>',
        page_data,
        re.S,
    )
    assert select is not None, "no organisation select in the create-user modal"
    return select.group(0)


def test_user_list_preselects_own_organisation(client, as_admin):
    """An admin creating a user from the user listing starts with their own organisation, and may choose another."""
    select = organisation_select(client.get(url_for("UserCrudUI:index")).data)
    selected = re.findall(rb'<option value="\d+" selected>([^<]*)</option>', select)
    assert selected == [current_user.account.name.encode()]
    assert b" disabled" not in select.split(b">")[0]
    assert b"Choose an organisation" not in select


def test_user_list_fixes_a_consultants_only_client(client, as_consultant):
    """A consultant who may manage users of one client organisation only gets that one, fixed."""
    select = organisation_select(client.get(url_for("UserCrudUI:index")).data)
    assert b" disabled" in select.split(b">")[0]
    assert re.findall(rb'<option value="\d+"[^>]*>([^<]*)</option>', select) == [
        b"Test ConsultancyClient Account"
    ]


@pytest.mark.parametrize(
    "preselected_account_id, expect_choice", [(None, True), (99, True), (2, False)]
)
def test_create_user_modal_asks_to_choose_unless_it_can_preselect(
    app, preselected_account_id, expect_choice
):
    """With several organisations and none of them preselected (such as for a consultant, who may not create users in their own), the modal asks to choose one."""
    accounts = [
        SimpleNamespace(id=1, name="Client A"),
        SimpleNamespace(id=2, name="Own"),
    ]
    with app.test_request_context():
        html = render_template_string(
            '{% from "includes/create_user_modal.html" import create_user_modal %}'
            "{{ create_user_modal(accounts, preselected_account_id=preselected_account_id) }}",
            accounts=accounts,
            preselected_account_id=preselected_account_id,
        ).encode()
    select = organisation_select(html)
    assert (
        b'<option value="" selected disabled>Choose an organisation</option>' in select
    ) == expect_choice
    assert (b'<option value="2" selected>Own</option>' in select) != expect_choice


def test_user_page_as_nonadmin_from_other_account(client, as_prosumer_user1):
    dummy_user_id = find_user_by_email("test_dummy_user_3@seita.nl").id
    user_page = client.get(
        url_for("UserCrudUI:get", id=dummy_user_id), follow_redirects=True
    )
    assert user_page.status_code == 403


def test_user_page(client, as_admin, setup_accounts):
    user2 = find_user_by_email("test_prosumer_user_2@seita.nl")
    user_page = client.get(
        url_for("UserCrudUI:get", id=user2.id), follow_redirects=True
    )
    assert user_page.status_code == 200
    assert ("User: %s" % user2.username).encode() in user_page.data
    assert (f">{user2.account.number_of_assets}</a>").encode() in user_page.data
    assert user2.email.encode() in user_page.data


def test_user_role_editor_shows_role_descriptions(client, as_admin):
    user = find_user_by_email("test_prosumer_user_2@seita.nl")
    response = client.get(url_for("UserCrudUI:get", id=user.id))
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert (
        '<option value="account-admin">account-admin — Admin for this account</option>'
        in html
    )
    assert '"account-admin": "Admin for this account"' in html
    assert (
        '<span data-bs-toggle="tooltip" title="Admin for this account" '
        'tabindex="0">account-admin</span>' in html
    )
    assert "Roles add permissions. Remove account-member" in html
    option_positions = [
        html.index(f'<option value="{role}">')
        for role in ("account-member", "account-admin", "consultant", "admin-reader")
    ]
    assert option_positions == sorted(option_positions)


def test_user_editor_round_trips_roles_it_does_not_offer(client, as_admin, db):
    """A role the picker does not offer, such as admin, keeps its ID for the form to submit, rather than becoming null."""
    user = find_user_by_email("flexmeasures-admin@seita.nl")
    html = client.get(url_for("UserCrudUI:get", id=user.id)).get_data(as_text=True)

    role_ids = json.loads(
        re.search(r"const roleIds = JSON\.parse\('(.*?)'\);", html).group(1)
    )
    assignable_roles = json.loads(
        re.search(r"const assignableRoles = JSON\.parse\('(.*?)'\);", html).group(1)
    )
    admin_role = db.session.scalars(select(Role).filter_by(name=ADMIN_ROLE)).one()

    assert role_ids[ADMIN_ROLE] == admin_role.id
    assert ADMIN_ROLE not in assignable_roles
    assert '<option value="admin">' not in html


def test_user_editor_freezes_the_fields_one_may_not_edit_of_oneself(client, as_admin):
    """One's own roles and active status cannot be edited through the API, so the form does not offer them."""
    own = find_user_by_email("flexmeasures-admin@seita.nl")
    html = client.get(url_for("UserCrudUI:get", id=own.id)).get_data(as_text=True)

    assert "const canEditSecurityFields = false;" in html
    for element_id in ("tagsInput", "addRoleBtn", "rolesHiddenInput", "active"):
        assert "disabled" in _opening_tag(html, element_id), element_id
    assert "You cannot change your own roles" in html
    assert "You cannot change your own active status" in html

    colleague = find_user_by_email("test_prosumer_user_2@seita.nl")
    html = client.get(url_for("UserCrudUI:get", id=colleague.id)).get_data(as_text=True)

    assert "const canEditSecurityFields = true;" in html
    for element_id in ("tagsInput", "addRoleBtn", "rolesHiddenInput", "active"):
        assert "disabled" not in _opening_tag(html, element_id), element_id


def test_user_page_shows_no_time_for_a_user_who_never_logged_in(db, client, as_admin):
    """Regression test: hovering over "never" showed the current time."""
    user = find_user_by_email("test_prosumer_user_2@seita.nl")
    user.last_login_at = None
    user.last_seen_at = None
    db.session.commit()
    html = client.get(url_for("UserCrudUI:get", id=user.id)).get_data(as_text=True)
    assert len(re.findall(r'<td title="">\s*never\s*</td>', html)) == 2


def test_user_page_breadcrumb(client, as_admin, setup_accounts):
    """User page should show account name and username in a breadcrumb."""
    user2 = find_user_by_email("test_prosumer_user_2@seita.nl")
    user_page = client.get(
        url_for("UserCrudUI:get", id=user2.id), follow_redirects=True
    )
    assert user_page.status_code == 200
    # Breadcrumb nav should be present
    assert b'aria-label="breadcrumb' in user_page.data
    # Both account name and username should appear in the breadcrumb ancestors
    assert user2.account.name.encode() in user_page.data
    assert user2.username.encode() in user_page.data


def test_reset_password_button_resets_through_the_api(client, as_admin):
    """The reset button names the user whose password it resets through the API; a GET on a UI route no longer resets it.

    The reset itself is tested in the API tests.
    """
    user2 = find_user_by_email("test_prosumer_user_2@seita.nl", keep_in_session=False)
    user_page = client.get(url_for("UserCrudUI:get", id=user2.id))
    assert user_page.status_code == 200
    assert (
        f'data-user-id="{user2.id}" data-own-password="false"'.encode()
        in user_page.data
    )
    assert client.get(f"/users/reset_password_for/{user2.id}").status_code == 404


def test_user_audit_log_is_for_whoever_may_read_it(client, as_prosumer_user1):
    """The user audit log page follows the same rule as the API, so it names no user from another account."""
    own = find_user_by_email("test_prosumer_user@seita.nl", keep_in_session=False)
    other = find_user_by_email("test_dummy_user_3@seita.nl", keep_in_session=False)

    response = client.get(url_for("UserCrudUI:auditlog", id=own.id))
    assert response.status_code == 200
    # The table comes from audit-log.js, which shows event texts as text (see tests/js/test_audit_log.py)
    assert b"js/audit-log.js" in response.data
    response = client.get(url_for("UserCrudUI:auditlog", id=other.id))
    assert response.status_code == 403
    assert other.username.encode() not in response.data


def test_notifications_button_sits_in_the_right_action_column(client, as_admin):
    """The Notifications button belongs below the audit logs, not crowded between Log out and Reset password."""
    page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    left_column, right_column = html.split("col-action-right")

    assert 'data-bs-target="#notificationsModal"' not in left_column
    # It comes after both audit log buttons, not between them.
    assert right_column.index("Organisation audit log") < right_column.index(
        'data-bs-target="#notificationsModal"'
    )
    assert right_column.index("User audit log") < right_column.index(
        'data-bs-target="#notificationsModal"'
    )


def test_user_page_shows_notifications_dialogue(client, as_admin, setup_roles_users):
    """The user page offers a notifications dialogue with a checkbox per subscribable account, labelled with the account's name and whose account it is."""
    user2 = find_user_by_email("test_prosumer_user_2@seita.nl")
    page = client.get(url_for("UserCrudUI:get", id=user2.id))
    assert page.status_code == 200
    assert b'id="notificationsModal"' in page.data
    assert (
        f"{user2.account.name} ({user2.username}'s organisation)".encode() in page.data
    )
    assert f'id="account_{user2.account_id}"'.encode() in page.data


def test_user_page_hides_notifications_dialogue_from_whoever_may_not_edit(
    client, as_prosumer_user1
):
    """A colleague who may read the page but not edit it gets no notifications dialogue, so the subscriptions do not leak."""
    colleague = find_user_by_email("test_prosumer_user_3@seita.nl")
    page = client.get(url_for("UserCrudUI:get", id=colleague.id))
    assert page.status_code == 200
    assert b'id="notificationsModal"' not in page.data


def test_consultant_notifications_dialogue_lists_client_accounts(
    client, as_consultant, setup_roles_users
):
    """A consultant's dialogue also offers each client account of their own account."""
    user = find_user_by_email("test_consultant@seita.nl")
    page = client.get(url_for("UserCrudUI:get", id=user.id))
    assert page.status_code == 200
    assert b"Test ConsultancyClient Account" in page.data


def test_logged_in_user_page_shows_the_notifications_dialogue(
    client, as_prosumer_user1, setup_roles_users
):
    """The logged-in user's own page has the same dialogue, which saves through the API, and names their own account as such."""
    page = client.get(url_for("flexmeasures_ui.logged_in_user_view"))
    assert page.status_code == 200
    assert b'id="notificationsModal"' in page.data
    assert b"js-notifications-form" in page.data
    assert b"Test Prosumer Account (my organisation)" in page.data
