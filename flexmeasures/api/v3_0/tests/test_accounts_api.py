from __future__ import annotations

import json

from flask import url_for
import pytest
from sqlalchemy import select

from flexmeasures.data.models.user import Account, AccountRole, Plan
from flexmeasures.auth.policy import CONSULTANCY_ACCOUNT_ROLE
from flexmeasures.data.services.users import find_user_by_email


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),
    ],
    indirect=["requesting_user"],
)
def test_get_accounts_missing_auth(client, requesting_user, status_code):
    """
    Attempt to get accounts with missing auth.
    """
    # the case without auth: authentication will fail
    get_accounts_response = client.get(url_for("AccountAPI:index"))
    print("Server responded with:\n%s" % get_accounts_response.data)
    assert get_accounts_response.status_code == status_code


@pytest.mark.parametrize(
    "requesting_user, num_accounts, sort_by, sort_dir, expected_name_of_first_account",
    [
        ("test_admin_user@seita.nl", 7, None, None, None),
        ("test_prosumer_user@seita.nl", 1, None, None, None),
        ("test_consultant@seita.nl", 2, None, None, None),
        (
            "test_consultancy_user_without_consultant_access@seita.nl",
            1,
            None,
            None,
            None,
        ),
        ("test_admin_user@seita.nl", 7, "name", "asc", "Multi Role Account"),
        ("test_admin_user@seita.nl", 7, "name", "desc", "Test Supplier Account"),
    ],
    indirect=["requesting_user"],
)
def test_get_accounts(
    client,
    setup_api_test_data,
    requesting_user,
    num_accounts,
    sort_by,
    sort_dir,
    expected_name_of_first_account,
):
    """
    Get accounts for:
    - A normal user.
    - An admin user.
    - A user with a consultant role, belonging to a consultancy account with a linked consultancy client account.
    - A user without a consultant role, belonging to a consultancy account with a linked consultancy client account.
    """
    query = {}

    if sort_by:
        query["sort_by"] = sort_by

    if sort_dir:
        query["sort_dir"] = sort_dir

    get_accounts_response = client.get(
        url_for("AccountAPI:index"),
        query_string=query,
    )

    print("Server responded with:\n%s" % get_accounts_response.json)

    accounts = get_accounts_response.json
    assert len(accounts) == num_accounts
    account_names = [a["name"] for a in accounts]
    assert requesting_user.account.name in account_names

    if sort_by:
        assert accounts[0]["name"] == expected_name_of_first_account


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize(
    "sort_by, count_field", [("assets", "asset_count"), ("users", "user_count")]
)
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
def test_get_accounts_sorted_by_counts(
    client, setup_api_test_data, requesting_user, sort_by, count_field, sort_dir
):
    """Sorting accounts by their number of assets or users follows that number alone, with the account ID breaking ties."""
    response = client.get(
        url_for("AccountAPI:index"),
        query_string={
            "page": 1,
            "per-page": 100,
            "sort-by": sort_by,
            "sort-dir": sort_dir,
        },
    )
    assert response.status_code == 200, response.json
    accounts = response.json["data"]
    assert len({a[count_field] for a in accounts}) > 1, "the test needs varying counts"
    keys = [(a[count_field], a["id"]) for a in accounts]
    expected = sorted(keys, key=lambda k: (-k[0] if sort_dir == "desc" else k[0], k[1]))
    assert keys == expected


@pytest.mark.parametrize(
    "requesting_user, role, expected_names",
    [
        (
            "test_admin_user@seita.nl",
            "Dummy",
            {"Test Dummy Account", "Multi Role Account"},
        ),
        (
            "test_admin_user@seita.nl",
            "Prosumer",
            {"Test Prosumer Account", "Multi Role Account"},
        ),
        ("test_prosumer_user@seita.nl", "Supplier", set()),
    ],
    indirect=["requesting_user"],
)
def test_get_accounts_filters_by_role_within_accessible_accounts(
    client,
    setup_api_test_data,
    requesting_user,
    role,
    expected_names,
):
    response = client.get(
        url_for("AccountAPI:index"),
        query_string={"role": role},
    )

    assert response.status_code == 200
    assert {account["name"] for account in response.json} == expected_names


@pytest.mark.parametrize(
    "requesting_user",
    ["test_admin_user@seita.nl"],
    indirect=True,
)
def test_get_accounts_filters_by_role_before_pagination(
    client,
    setup_api_test_data,
    requesting_user,
):
    unfiltered_response = client.get(
        url_for("AccountAPI:index"),
        query_string={"page": 1, "per_page": 10},
    )
    response = client.get(
        url_for("AccountAPI:index"),
        query_string={"role": "Dummy", "page": 1, "per_page": 10},
    )

    assert response.status_code == 200
    assert {account["name"] for account in response.json["data"]} == {
        "Test Dummy Account",
        "Multi Role Account",
    }
    # num-records counts all accessible accounts, before the role filter
    assert response.json["num-records"] == unfiltered_response.json["num-records"]
    assert response.json["num-records"] > 2
    assert response.json["filtered-records"] == 2


@pytest.mark.parametrize(
    "requesting_user",
    ["test_admin_user@seita.nl"],
    indirect=True,
)
def test_get_accounts_rejects_unknown_role(
    client,
    setup_api_test_data,
    requesting_user,
):
    response = client.get(
        url_for("AccountAPI:index"),
        query_string={"role": "Unknown role"},
    )

    assert response.status_code == 422
    assert response.json["message"]["query"]["role"] == [
        "No account role found with name Unknown role."
    ]


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),  # no auth is not allowed
        ("test_prosumer_user_2@seita.nl", 200),  # gets their own account, okay
        ("test_dummy_user_3@seita.nl", 403),  # gets from other account
        ("test_admin_user@seita.nl", 200),  # admin can do this from another account
    ],
    indirect=["requesting_user"],
)
def test_get_one_account(client, setup_api_test_data, requesting_user, status_code):
    """Get one account"""
    test_user2_account_id = find_user_by_email(
        "test_prosumer_user_2@seita.nl"
    ).account.id
    get_account_response = client.get(
        url_for("AccountAPI:get", id=test_user2_account_id),
    )
    print("Server responded with:\n%s" % get_account_response.data)
    assert get_account_response.status_code == status_code
    if status_code == 200:
        assert get_account_response.json["name"] == "Test Prosumer Account"
        assert get_account_response.json["account_roles"] == [
            {"id": 1, "name": "Prosumer"}
        ]


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),  # no auth is not allowed
        (
            "test_prosumer_user@seita.nl",
            403,
        ),  # non account admin cant view account audit log
        (
            "test_prosumer_user_2@seita.nl",
            200,
        ),  # account-admin can view his account audit log
        (
            "test_dummy_account_admin@seita.nl",
            403,
        ),  # account-admin cannot view other account audit logs
        ("test_admin_user@seita.nl", 200),  # admin can view another account audit log
        (
            "test_admin_reader_user@seita.nl",
            200,
        ),  # admin reader can view another account audit log
    ],
    indirect=["requesting_user"],
)
def test_get_one_account_audit_log(
    client, setup_api_test_data, requesting_user, status_code
):
    """Get one account"""
    test_user_account_id = find_user_by_email("test_prosumer_user@seita.nl").account.id
    get_account_response = client.get(
        url_for("AccountAPI:auditlog", id=test_user_account_id),
    )
    print("Server responded with:\n%s" % get_account_response.data)
    assert get_account_response.status_code == status_code
    if status_code == 200:
        assert get_account_response.json[0] is not None


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        # Consultant users can see the audit log of all users in the client accounts.
        ("test_consultant@seita.nl", 200),
        # Has no consultant role.
        ("test_consultancy_user_without_consultant_access@seita.nl", 403),
    ],
    indirect=["requesting_user"],
)
def test_get_one_user_audit_log_consultant(
    client, setup_api_test_data, requesting_user, status_code
):
    """Check correctness of consultant account audit log access rules"""
    test_user_account_id = find_user_by_email(
        "test_consultant_client@seita.nl"
    ).account.id

    get_account_response = client.get(
        url_for("AccountAPI:auditlog", id=test_user_account_id),
    )
    print("Server responded with:\n%s" % get_account_response.data)
    assert get_account_response.status_code == status_code
    if status_code == 200:
        assert get_account_response.json[0] is not None


@pytest.mark.parametrize(
    "requesting_user, expected_status_code",
    [
        ("test_consultant@seita.nl", 403),
    ],
    indirect=["requesting_user"],
)
def test_consultant_cannot_update_account_consultant(
    db,
    client,
    setup_api_test_data,
    requesting_user,
    expected_status_code,
):
    """Test that consultant cannot change consultancy_account_id to a different account."""
    client_accounts = requesting_user.account.consultancy_client_accounts
    test_user_account_id = client_accounts[0].id if client_accounts else None

    patch_account_response = client.patch(
        url_for("AccountAPI:patch", id=test_user_account_id),
        json={"consultancy_account_id": 3},
    )

    print("Server responded with:\n%s" % patch_account_response.data)
    print("Status code: %s" % patch_account_response.status_code)
    assert patch_account_response.status_code == expected_status_code


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl"],
    indirect=["requesting_user"],
)
@pytest.mark.parametrize("key", ["consultancy-account-id", "consultancy_account_id"])
def test_consultant_can_set_own_account_as_consultancy_account(
    client, setup_api_test_data, requesting_user, key
):
    """consultancy-account-id PATCH validation is handled by AccountPatchSchema (the snake_case key remains accepted)."""
    client_account = requesting_user.account.consultancy_client_accounts[0]

    response = client.patch(
        url_for("AccountAPI:patch", id=client_account.id),
        json={key: requesting_user.account.id},
    )

    assert response.status_code == 200
    assert response.json["consultancy_account_id"] == requesting_user.account.id


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_patch_account_attributes(client, setup_api_test_data, requesting_user, db):
    """Check whether updating an account's attributes with valid JSON succeeds."""
    account_id = requesting_user.account_id
    new_attrs = {"integration_key": "abc123", "max_power_kw": 50}

    response = client.patch(
        url_for("AccountAPI:patch", id=account_id),
        json={"attributes": json.dumps(new_attrs)},
    )
    print(f"Response: {response.json}")
    assert response.status_code == 200
    assert response.json["id"] == account_id
    # attributes are returned as a JSON string in the schema
    stored = json.loads(response.json["attributes"])
    assert stored["integration_key"] == "abc123"
    assert stored["max_power_kw"] == 50


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_patch_account_attributes_bad_json(
    client, setup_api_test_data, requesting_user
):
    """Check whether updating an account's attributes with invalid JSON fails with 422."""
    account_id = requesting_user.account_id

    response = client.patch(
        url_for("AccountAPI:patch", id=account_id),
        json={"attributes": "not valid json {{{"},
    )
    print(f"Response: {response.json}")
    assert response.status_code == 422


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_patch_account_attributes_empty_dict(
    client, setup_api_test_data, requesting_user, db
):
    """Check that an empty attributes dict can be stored."""
    account_id = requesting_user.account_id

    response = client.patch(
        url_for("AccountAPI:patch", id=account_id),
        json={"attributes": json.dumps({})},
    )
    assert response.status_code == 200
    assert json.loads(response.json["attributes"]) == {}


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_attributes_with_consultancy(
    client, setup_api_test_data, requesting_user, db
):
    """Updating attributes on an account that has a consultancy_account_id must not
    return 'Invalid consultancy_account_id' when consultancy_account_id is not part
    of the PATCH body."""
    consultancy_client_account = find_user_by_email(
        "test_consultant_client@seita.nl"
    ).account
    assert consultancy_client_account.consultancy_account_id is not None

    new_attrs = {"key": "value"}
    response = client.patch(
        url_for("AccountAPI:patch", id=consultancy_client_account.id),
        json={"attributes": json.dumps(new_attrs)},
    )
    print(f"Response: {response.json}")
    assert response.status_code == 200
    stored = json.loads(response.json["attributes"])
    assert stored["key"] == "value"
    # consultancy_account_id must remain unchanged
    assert (
        response.json["consultancy_account_id"]
        == consultancy_client_account.consultancy_account_id
    )


@pytest.mark.parametrize(
    "requesting_user, expected_status_code",
    [
        ("test_admin_user@seita.nl", 200),
        ("test_prosumer_user@seita.nl", 403),  # only admins hand out plans
    ],
    indirect=["requesting_user"],
)
def test_patch_account_plan(
    db, client, setup_api_test_data, requesting_user, expected_status_code
):
    """Only an admin may put an account on a plan."""
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    plan = Plan(
        name=f"test-plan-patch-{expected_status_code}",
        trigger_rate_limit="60 per 5 minutes",
    )
    db.session.add(plan)
    db.session.commit()

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"plan_id": plan.id},
    )
    assert response.status_code == expected_status_code, response.json
    if expected_status_code == 200:
        assert response.json["plan_id"] == plan.id
        assert account.plan == plan
    else:
        assert account.plan != plan


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_unknown_plan(db, client, setup_api_test_data, requesting_user):
    """A plan which does not exist cannot be assigned."""
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    plan_before = account.plan

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"plan_id": 999999},
    )
    assert response.status_code == 422, response.json
    assert account.plan == plan_before


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_legacy_plan(db, client, setup_api_test_data, requesting_user):
    """A legacy plan is no longer handed out, not even by an admin."""
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    plan_before = account.plan
    legacy_plan = Plan(name="test-plan-retired", legacy=True)
    db.session.add(legacy_plan)
    db.session.commit()

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"plan_id": legacy_plan.id},
    )
    assert response.status_code == 422, response.json
    # The refusal uses the standard error envelope, keyed by field
    assert "retired" in str(response.json["message"]["json"]["plan_id"])
    assert account.plan == plan_before


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_already_on_legacy_plan(
    db, client, setup_api_test_data, requesting_user
):
    """An account already on a legacy plan must stay editable.

    The account edit form always resends the current plan_id, so resubmitting the
    account's own (legacy) plan alongside another change is not an assignment and passes.
    """
    account = find_user_by_email("test_prosumer_user@seita.nl").account
    legacy_plan = Plan(name="test-plan-grandfathered", legacy=True)
    account.plan = legacy_plan
    db.session.commit()

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"plan_id": legacy_plan.id, "logo_url": "https://example.com/logo.png"},
    )
    assert response.status_code == 200, response.json
    assert account.plan == legacy_plan
    assert account.logo_url == "https://example.com/logo.png"


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),
        ("test_prosumer_user@seita.nl", 403),
        ("test_admin_user@seita.nl", 201),
        ("test_consultant@seita.nl", 201),
        ("test_consultancy_user_without_consultant_access@seita.nl", 403),
    ],
    indirect=["requesting_user"],
)
def test_post_account(client, setup_api_test_data, requesting_user, status_code, db):
    payload = {
        "name": f"Created Account {requesting_user.id if requesting_user else 'anon'}",
    }

    response = client.post(url_for("AccountAPI:post"), json=payload)
    assert response.status_code == status_code

    if status_code == 201:
        created = db.session.execute(
            select(Account).filter_by(name=payload["name"])
        ).scalar_one_or_none()
        assert created is not None

        if requesting_user.has_role("consultant"):
            assert created.consultancy_account_id == requesting_user.account.id
        else:
            assert created.consultancy_account_id is None


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl"],
    indirect=["requesting_user"],
)
def test_post_account_consultant_without_required_account_role_forbidden(
    client, setup_api_test_data, requesting_user, db
):

    role = db.session.execute(
        select(AccountRole).filter_by(name=CONSULTANCY_ACCOUNT_ROLE)
    ).scalar_one_or_none()
    assert role is not None

    # Save original roles to restore later
    original_roles = list(requesting_user.account.account_roles)

    # Remove Consultancy role temporarily
    requesting_user.account.account_roles = [
        r
        for r in requesting_user.account.account_roles
        if r.name != CONSULTANCY_ACCOUNT_ROLE
    ]
    db.session.commit()

    payload = {
        "name": "Consultant Forbidden Account",
    }
    response = client.post(url_for("AccountAPI:post"), json=payload)
    assert response.status_code == 403

    # Restore original roles to avoid polluting other tests
    requesting_user.account.account_roles = original_roles
    db.session.commit()


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_roles(client, setup_api_test_data, requesting_user, db):
    target_account = find_user_by_email("test_prosumer_user_2@seita.nl").account
    prosumer_role = db.session.execute(
        select(AccountRole).filter_by(name="Prosumer")
    ).scalar_one()
    supplier_role = db.session.execute(
        select(AccountRole).filter_by(name="Supplier")
    ).scalar_one()

    response = client.patch(
        url_for("AccountAPI:patch", id=target_account.id),
        json={"account_roles": [prosumer_role.id, supplier_role.id]},
    )

    assert response.status_code == 200
    role_names = {role["name"] for role in response.json["account_roles"]}
    assert role_names == {"Prosumer", "Supplier"}


@pytest.mark.parametrize(
    "requesting_user",
    ["test_prosumer_user_2@seita.nl"],
    indirect=True,
)
def test_patch_own_account_roles_is_refused_for_non_admins(
    client, setup_api_test_data, requesting_user, db
):
    """An account-admin may not give their own account another role
    (such as Consultancy), but may resend the roles it already has.
    (Members may not edit their account at all.)"""
    account = requesting_user.account
    original_role_ids = sorted(role.id for role in account.account_roles)
    consultancy_role = db.session.execute(
        select(AccountRole).filter_by(name=CONSULTANCY_ACCOUNT_ROLE)
    ).scalar_one()
    assert consultancy_role.id not in original_role_ids

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"account_roles": original_role_ids + [consultancy_role.id]},
    )
    assert response.status_code == 403, response.json
    db.session.expire_all()
    assert sorted(role.id for role in account.account_roles) == original_role_ids

    # Dropping a role is a change, too
    if original_role_ids:
        response = client.patch(
            url_for("AccountAPI:patch", id=account.id),
            json={"account_roles": []},
        )
        assert response.status_code == 403, response.json
        db.session.expire_all()
        assert sorted(role.id for role in account.account_roles) == original_role_ids

    # Resending the current roles, in another order, is not a change
    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"account_roles": list(reversed(original_role_ids))},
    )
    assert response.status_code == 200, response.json


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_account_roles_invalid_role_id(
    client, setup_api_test_data, requesting_user
):
    target_account = find_user_by_email("test_prosumer_user_2@seita.nl").account

    response = client.patch(
        url_for("AccountAPI:patch", id=target_account.id),
        json={"account_roles": [999999]},
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    "requesting_user, consultancy_account_id_type, status_code, error_message",
    [
        # Consultant explicitly setting their own account ID - success
        ("test_consultant@seita.nl", "own", 201, None),
        # Consultant trying to set another account ID - forbidden (authorization error)
        (
            "test_consultant@seita.nl",
            "other",
            403,
            "You can only set consultancy-account-id to your own account",
        ),
        # Consultant setting non-existent account ID - validation error
        ("test_consultant@seita.nl", 999999, 422, "No account found with id 999999"),
        # Admin setting any account ID - success
        ("test_admin_user@seita.nl", "other", 201, None),
        # User without consultant role - forbidden
        ("test_consultancy_user_without_consultant_access@seita.nl", None, 403, None),
    ],
    indirect=["requesting_user"],
)
def test_post_account_with_consultancy_account_id(
    client,
    setup_api_test_data,
    requesting_user,
    consultancy_account_id_type,
    status_code,
    error_message,
    db,
):
    """Test creating accounts with various consultancy_account_id scenarios."""
    # Build payload with appropriate consultancy_account_id
    payload = {
        "name": f"Test Account {requesting_user.id if requesting_user else 'anon'}"
    }

    if consultancy_account_id_type == "own":
        payload["consultancy_account_id"] = requesting_user.account.id
    elif consultancy_account_id_type == "other":
        other_account = db.session.execute(
            select(Account).filter_by(name="Test Prosumer Account")
        ).scalar_one()
        payload["consultancy_account_id"] = other_account.id
    elif isinstance(consultancy_account_id_type, int):
        payload["consultancy_account_id"] = consultancy_account_id_type
    # else: None, don't add to payload

    response = client.post(url_for("AccountAPI:post"), json=payload)
    assert response.status_code == status_code

    # For 422 validation errors, check the specific error message
    # For 403 authorization errors, Flask uses a generic message
    if error_message and status_code == 422:
        assert error_message in str(response.json)

    if status_code == 201:
        created = db.session.execute(
            select(Account).filter_by(name=payload["name"])
        ).scalar_one_or_none()
        assert created is not None

        if consultancy_account_id_type == "own":
            assert created.consultancy_account_id == requesting_user.account.id
        elif consultancy_account_id_type == "other":
            other_account = db.session.execute(
                select(Account).filter_by(name="Test Prosumer Account")
            ).scalar_one()
            assert created.consultancy_account_id == other_account.id


@pytest.mark.parametrize(
    "requesting_user, account_of, expected_status_code",
    [
        # Plain members may read their organisation, but not edit it.
        ("test_prosumer_user@seita.nl", "test_prosumer_user@seita.nl", 403),
        # Account-admins may edit their own organisation, but no other.
        ("test_prosumer_user_2@seita.nl", "test_prosumer_user@seita.nl", 200),
        ("test_dummy_account_admin@seita.nl", "test_prosumer_user@seita.nl", 403),
        # Consultants may edit their client organisations, as before.
        ("test_consultant@seita.nl", "test_consultant_client@seita.nl", 200),
        ("test_admin_user@seita.nl", "test_prosumer_user@seita.nl", 200),
    ],
    indirect=["requesting_user"],
)
def test_patch_account_needs_account_admin(
    client, setup_api_test_data, requesting_user, account_of, expected_status_code, db
):
    """Editing an organisation (name, colors, logo, attributes) is for its account-admins, consultants and admins."""
    account = find_user_by_email(account_of).account
    original_name, original_attributes = account.name, dict(account.attributes or {})

    response = client.patch(
        url_for("AccountAPI:patch", id=account.id),
        json={"name": "Renamed", "attributes": json.dumps({"key": "value"})},
    )

    assert response.status_code == expected_status_code, response.json
    db.session.expire_all()
    if expected_status_code == 200:
        assert account.name == "Renamed"
        # the test data is shared with other tests
        account.name, account.attributes = original_name, original_attributes
        db.session.commit()
    else:
        assert account.name == original_name
        assert account.attributes == original_attributes


@pytest.mark.parametrize("attributes", [[1, 2], 5, "[1, 2]", '"text"'])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_account_attributes_must_be_a_json_object(
    client, setup_api_test_data, requesting_user, attributes
):
    """Attributes that are not a JSON object are refused with a 422 that says so, rather than a 500."""
    response = client.patch(
        url_for("AccountAPI:patch", id=requesting_user.account_id),
        json={"attributes": attributes},
    )
    print(f"Response: {response.json}")
    assert response.status_code == 422
    assert "Must be a JSON object" in response.json["message"]["json"]["attributes"][0]
