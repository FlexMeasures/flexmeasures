import re
from datetime import datetime, timezone

import pytest

from flask import url_for
from flask_login import current_user
from sqlalchemy import select

from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import Account, AccountRole, Plan
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.auth.policy import CONSULTANCY_ACCOUNT_ROLE
from flexmeasures.utils.time_utils import server_now

from flexmeasures.ui.tests.utils import (
    assert_asset_listing_filter_row,
    login,
    logout,
)

account_api_path = "http://localhost//api/v3_0/accounts"


@pytest.fixture
def as_dummy_user3(client):
    """Login a plain user from the Dummy account (different from Prosumer or Supplier)."""
    login(client, "test_dummy_user_3@seita.nl", "testtest")
    yield
    logout(client)


def test_account_page(db, client, as_prosumer_user1):
    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=current_user.account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert f"<h3>{current_user.account.name}</h3>" in account_page.data.decode()
    assert '<div class="fm-subtitle">Organisation</div>' in account_page.data.decode()
    assert b'<h3 class="fm-listing-title">Users</h3>' in account_page.data
    assert b'<h3 class="fm-listing-title">Assets</h3>' in account_page.data
    assert str(current_user.username) in str(account_page.data)


def test_account_page_asset_filter_checkboxes(db, client, as_prosumer_user1):
    """The account's asset listing offers both filter checkboxes in one row: 'Top-level only' checked, 'Include public assets' not."""
    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=current_user.account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert_asset_listing_filter_row(account_page.data)


def test_account_page_breadcrumb(db, client, as_prosumer_user1):
    """Account page should show the account name in a breadcrumb."""
    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=current_user.account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    # Breadcrumb nav should be present
    assert b'aria-label="breadcrumb' in account_page.data
    # Account name should appear in the breadcrumb
    assert current_user.account.name.encode() in account_page.data


def test_account_page_shows_plan(db, client, setup_accounts, as_prosumer_user1):
    """The account page says which plan the account is on."""
    prosumer_account = setup_accounts["Prosumer"]
    prosumer_account.plan = Plan(name="Pro", trigger_rate_limit="60 per 5 minutes")
    db.session.commit()

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=prosumer_account.id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert b"Pro" in account_page.data
    # A regular user does not get to change the plan
    assert b'name="plan_id"' not in account_page.data


def test_account_page_lets_admin_change_the_plan(
    db, client, setup_accounts, setup_roles_users, as_admin
):
    """Admins get a dropdown of the plans they can put the account on."""
    prosumer_account = setup_accounts["Prosumer"]
    db.session.add(Plan(name="Enterprise", max_users=1, max_assets=12, max_clients=0))
    # The UI fixture adds a site admin to the three prosumer users.
    db.session.add(Plan(name="At user quota", max_users=4))
    db.session.add(Plan(name="Retired plan", legacy=True))
    db.session.commit()

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=prosumer_account.id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert b'name="plan_id"' in account_page.data
    assert b"Enterprise" in account_page.data
    assert (
        b'data-quota-warning="The selected plan allows at most 1 active user. The organisation has 4.'
        in account_page.data
    )
    # The prosumer serves no clients, so a plan without clients takes nothing away
    assert b"The selected plan allows no client organisations." not in account_page.data
    assert b"The selected plan allows at most 4 active users." in account_page.data
    assert b"The selected plan allows at most 12 assets." not in account_page.data
    assert (
        b"FlexMeasures refuses additions or reactivations that would exceed a quota."
        in account_page.data
    )
    assert b'id="plan-quota-warning"' in account_page.data
    # A plan we no longer hand out is not on offer
    assert b"Retired plan" not in account_page.data


@pytest.mark.parametrize("mode, note_visible", [("play", True), ("development", False)])
def test_account_plan_tooltip_explains_play_mode(
    app,
    client,
    setup_accounts,
    setup_roles_users,
    as_admin,
    monkeypatch,
    mode,
    note_visible,
):
    """Admins see when the configured API and trigger limits are not enforced."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_MODE", mode)

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=setup_accounts["Prosumer"].id)
    )

    assert account_page.status_code == 200
    assert b"Default API rate limit:" in account_page.data
    assert b"Trigger rate limit:" in account_page.data
    assert (
        b"Neither limit is enforced in play mode" in account_page.data
    ) is note_visible


def _set_consultant_account_role(db, enable: bool):
    consultant_account = find_user_by_email("test_consultant@seita.nl").account
    role = db.session.execute(
        select(AccountRole).filter_by(name=CONSULTANCY_ACCOUNT_ROLE)
    ).scalar_one_or_none()
    if role is None:
        role = AccountRole(
            name=CONSULTANCY_ACCOUNT_ROLE,
            description="Consultancy account that can create own client accounts",
        )
        db.session.add(role)
        db.session.flush()

    has_role = consultant_account.has_role(CONSULTANCY_ACCOUNT_ROLE)
    if enable and not has_role:
        consultant_account.account_roles.append(role)
    if not enable and has_role:
        consultant_account.account_roles = [
            r
            for r in consultant_account.account_roles
            if r.name != CONSULTANCY_ACCOUNT_ROLE
        ]
    db.session.commit()


@pytest.mark.parametrize(
    "login_fixture, consultant_account_role_enabled, expect_create_button",
    [
        ("as_admin", True, True),
        ("as_consultant", True, True),
        ("as_consultant", False, False),
        ("as_prosumer_user1", True, False),
    ],
)
def test_accounts_index_create_account_button_visibility(
    db,
    client,
    request,
    login_fixture,
    consultant_account_role_enabled,
    expect_create_button,
):
    _set_consultant_account_role(db, consultant_account_role_enabled)
    request.getfixturevalue(login_fixture)

    account_page = client.get(url_for("AccountCrudUI:index"), follow_redirects=True)
    assert account_page.status_code == 200
    if expect_create_button:
        assert b"Create organisation" in account_page.data
    else:
        assert b"Create organisation" not in account_page.data


def test_accounts_index_role_filter_lists_accessible_roles(db, client, as_admin):
    account_page = client.get(url_for("AccountCrudUI:index"), follow_redirects=True)

    assert account_page.status_code == 200
    assert b'id="accountRoleFilter"' in account_page.data
    assert b"Organisation role" in account_page.data
    assert b'<option value="">All roles</option>' in account_page.data
    assert b'<option value="Prosumer">Prosumer</option>' in account_page.data
    assert b'<option value="Supplier">Supplier</option>' in account_page.data
    assert b'role: $("#accountRoleFilter").val()' in account_page.data
    assert b"table.ajax.reload()" in account_page.data


def test_accounts_index_role_filter_hides_inaccessible_roles(
    db, client, as_prosumer_user1
):
    account_page = client.get(url_for("AccountCrudUI:index"), follow_redirects=True)

    assert account_page.status_code == 200
    assert b'<option value="Prosumer">Prosumer</option>' in account_page.data
    assert b'<option value="Supplier">Supplier</option>' not in account_page.data


@pytest.mark.parametrize(
    "login_fixture, consultant_account_role_enabled, expected_status_code",
    [
        ("as_admin", True, 200),
        ("as_consultant", True, 200),
        ("as_consultant", False, 403),
        ("as_prosumer_user1", True, 403),
    ],
)
def test_create_account_page_access_control(
    db,
    client,
    request,
    login_fixture,
    consultant_account_role_enabled,
    expected_status_code,
):
    _set_consultant_account_role(db, consultant_account_role_enabled)
    request.getfixturevalue(login_fixture)

    response = client.get(url_for("AccountCrudUI:new"), follow_redirects=True)
    assert response.status_code == expected_status_code


def test_create_account_page_shows_default_consultancy_for_non_admin(
    db, client, as_consultant
):
    _set_consultant_account_role(db, True)

    response = client.get(url_for("AccountCrudUI:new"), follow_redirects=True)

    assert response.status_code == 200
    assert b"Consultancy organisation" in response.data
    assert b"Test Consultancy Account" in response.data
    assert b"The new account will be linked as a client account" in response.data


def test_account_page_add_client_account_button_for_consultancy_account(
    db, client, as_consultant
):
    _set_consultant_account_role(db, True)
    consultancy_account_id = find_user_by_email("test_consultant@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=consultancy_account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert b"Add client organisation" in account_page.data


def test_account_page_no_add_client_account_button_for_client_account(
    db, client, as_consultant
):
    _set_consultant_account_role(db, True)
    client_account_id = find_user_by_email("test_consultant_client@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=client_account_id),
        follow_redirects=True,
    )

    assert account_page.status_code == 200
    assert b"Add client organisation" not in account_page.data


def test_account_page_shows_consultancy_account_for_client_account(
    db, client, as_consultant
):
    client_account_id = find_user_by_email("test_consultant_client@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=client_account_id),
        follow_redirects=True,
    )

    assert account_page.status_code == 200
    assert b"Consultancy" in account_page.data
    assert b"Test Consultancy Account" in account_page.data


def test_account_page_lists_client_accounts_for_consultancy_account(
    db, client, as_consultant
):
    consultancy_account_id = find_user_by_email("test_consultant@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=consultancy_account_id),
        follow_redirects=True,
    )

    assert account_page.status_code == 200
    assert b"Client organisations" in account_page.data
    assert b"Test ConsultancyClient Account" in account_page.data


@pytest.fixture
def client_of_client_account(db):
    """An organisation served by the consultancy's client, so two levels below the consultancy."""
    client_account = find_user_by_email("test_consultant_client@seita.nl").account
    client_of_client = Account(
        name="Test ClientOfClient Account", consultancy_account=client_account
    )
    db.session.add(client_of_client)
    db.session.flush()
    yield client_of_client
    db.session.delete(client_of_client)
    db.session.flush()


def _client_organisations_row(account_page) -> str:
    """The text of the account page's "Client organisations" row (the breadcrumb lists accounts, too)."""
    row = re.search(
        r"<td>Client organisations</td>\s*<td>(.*?)</td>",
        account_page.get_data(as_text=True),
        re.DOTALL,
    )
    assert row is not None
    return row.group(1)


def test_account_page_lists_only_direct_client_accounts(
    db, client, client_of_client_account, as_consultant
):
    """A client's own clients are listed on the client's page, not on the consultancy's page."""
    consultancy_account_id = find_user_by_email("test_consultant@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=consultancy_account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    listed_clients = _client_organisations_row(account_page)
    assert "Test ConsultancyClient Account" in listed_clients
    assert "Test ClientOfClient Account" not in listed_clients

    client_account_page = client.get(
        url_for(
            "AccountCrudUI:get",
            account_id=client_of_client_account.consultancy_account_id,
        ),
        follow_redirects=True,
    )
    assert client_account_page.status_code == 200
    assert "Test ClientOfClient Account" in _client_organisations_row(
        client_account_page
    )


def test_account_page_shows_no_client_accounts_for_non_consultancy_account(
    db, client, as_prosumer_user1
):
    account_id = find_user_by_email("test_prosumer_user@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=account_id),
        follow_redirects=True,
    )

    assert account_page.status_code == 200
    assert b"Client organisations" in account_page.data
    assert b"None" in account_page.data


def test_account_page_no_add_client_account_button_for_non_consultancy_account(
    db, client, as_consultant
):
    _set_consultant_account_role(db, False)
    non_consultancy_account_id = find_user_by_email(
        "test_consultant@seita.nl"
    ).account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=non_consultancy_account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert b"Add client organisation" not in account_page.data


def test_account_page_add_client_account_button_for_site_admin(db, client, as_admin):
    account_id = find_user_by_email("test_prosumer_user@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=account_id),
        follow_redirects=True,
    )
    assert account_page.status_code == 200
    assert b"Add client organisation" in account_page.data


def test_account_page_account_roles_are_editable_for_site_admin(db, client, as_admin):
    account_id = find_user_by_email("test_prosumer_user@seita.nl").account.id

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=account_id),
        follow_redirects=True,
    )

    assert account_page.status_code == 200
    assert b'id="account_roles"' in account_page.data
    assert b'name="account_roles"' in account_page.data
    assert b"Prosumer" in account_page.data


def test_account_audit_log_shows_acting_user_name_and_id(db, client, as_admin):
    user = find_user_by_email("test_prosumer_user@seita.nl")
    audit_log = AuditLog(
        event_datetime=server_now(),
        event="Test account audit event",
        active_user_id=user.id,
        active_user_name=user.username,
        affected_account_id=user.account.id,
    )
    db.session.add(audit_log)
    db.session.commit()

    audit_log_page = client.get(
        url_for("AccountCrudUI:auditlog", account_id=user.account.id),
        follow_redirects=True,
    )

    assert audit_log_page.status_code == 200
    assert b"<th>By</th>" in audit_log_page.data
    assert f"{user.username} (ID {user.id})".encode() in audit_log_page.data
    # The time is stored in UTC without a timezone, and the page gives it with the user's offset.
    shown = [
        datetime.fromisoformat(value.decode())
        for value in re.findall(rb'data-event-datetime="([^"]+)"', audit_log_page.data)
    ]
    assert shown and all(time.tzinfo is not None for time in shown)
    stored = audit_log.event_datetime
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored in shown
    assert re.search(
        rb'<span class="audit-log-datetime"[^>]*>[^<\s][^<]*</span>',
        audit_log_page.data,
    )


def test_account_audit_log_shows_system_for_unattributed_event(db, client, as_admin):
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    db.session.add(
        AuditLog(
            event_datetime=server_now(),
            event="API rate limit breached",
            affected_account_id=account.id,
        )
    )
    db.session.commit()

    audit_log_page = client.get(
        url_for("AccountCrudUI:auditlog", account_id=account.id),
        follow_redirects=True,
    )

    assert audit_log_page.status_code == 200
    assert b"API rate limit breached" in audit_log_page.data
    assert b"System" in audit_log_page.data
    assert b"None (Id: None)" not in audit_log_page.data


@pytest.mark.parametrize(
    "login_fixture, may_read",
    [
        ("as_prosumer_account_admin", True),
        # A member without a role may read the account, but not its audit log.
        ("as_prosumer_user1", False),
    ],
)
def test_account_audit_log_is_for_whoever_may_read_it(
    db, client, request, login_fixture, may_read
):
    """The account audit log page follows the same rule as the API, which is stricter than reading the account."""
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    db.session.add(
        AuditLog(
            event_datetime=server_now(),
            event=f"Event only some may read ({login_fixture})",
            affected_account_id=account.id,
        )
    )
    db.session.commit()
    request.getfixturevalue(login_fixture)

    response = client.get(url_for("AccountCrudUI:auditlog", account_id=account.id))

    assert response.status_code == (200 if may_read else 403)
    assert (
        f"Event only some may read ({login_fixture})".encode() in response.data
    ) == may_read


def test_account_page_forbidden_for_different_account_user(
    db, client, setup_accounts, as_dummy_user3
):
    """A user from the Dummy account must not be able to view the Prosumer account page.

    ``AccountCrudUI.get`` calls ``check_access(account, "read")``, which blocks
    users who are not members of the requested account.
    """
    prosumer_account = setup_accounts["Prosumer"]

    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=prosumer_account.id),
        follow_redirects=True,
    )
    assert account_page.status_code == 403


@pytest.mark.parametrize(
    "login_fixture, expect_edit_panel",
    [
        ("as_prosumer_user1", False),
        ("as_prosumer_account_admin", True),
        ("as_admin", True),
    ],
)
def test_account_page_offers_editing_to_account_admins(
    db, client, request, login_fixture, expect_edit_panel
):
    """Only those who may edit the organisation get the edit panel and the attributes editor."""
    request.getfixturevalue(login_fixture)
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    account_page = client.get(
        url_for("AccountCrudUI:get", account_id=account.id), follow_redirects=True
    )
    assert account_page.status_code == 200
    assert (b"Edit organisation" in account_page.data) == expect_edit_panel
    assert (b'id="editaccount"' in account_page.data) == expect_edit_panel
