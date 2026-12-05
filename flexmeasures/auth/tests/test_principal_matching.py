from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from flexmeasures.data.models.user import Role

from flexmeasures.auth.policy import (
    CONSULTANT_ROLE,
    can_modify_role,
    user_matches_principals,
)


class MockAccount:

    id: int
    account_roles: list[str]

    def __init__(self, id, roles, consultancy_account=None):
        self.id = id
        self.account_roles = roles
        self.consultancy_account = consultancy_account

    def has_role(self, role):
        return role in self.account_roles

    def get_consultancy_ancestors(self):
        ancestors = []
        current = self.consultancy_account
        while current is not None:
            ancestors.append(current)
            current = current.consultancy_account
        return ancestors


class MockUser:

    id: int
    roles: list[str]
    account: MockAccount

    def __init__(self, id, username, roles, account):
        self.id = id
        self.username = username
        self.roles = roles
        self.account = account

    def has_role(self, role):
        return role in self.roles

    @property
    def flexmeasures_roles(self):
        return [SimpleNamespace(name=role) for role in self.roles]


def make_mock_user(
    user_id: int,
    user_roles: list[str],
    account_id: int,
    account_roles: list[str],
    consultancy_account_id: int | None = None,
) -> MockUser:
    consultancy_account = None
    if consultancy_account_id is not None:
        consultancy_account = MockAccount(consultancy_account_id, [], None)
    account = MockAccount(account_id, account_roles, consultancy_account)
    return MockUser(id=user_id, username="Tester", roles=user_roles, account=account)


@pytest.mark.parametrize(
    "mock_user,principals,should_match",
    [
        # atomic principals (one item needs to match)
        (make_mock_user(19, [], 1, []), "user:19", True),
        (make_mock_user(19, [], 1, []), "user:28", False),
        (make_mock_user(19, ["gardener"], 1, []), "role:gardener", True),
        # principals with >1 items (as a tuple)
        (
            make_mock_user(19, ["gardener"], 1, ["castle"]),
            ("role:gardener", "account-role:castle"),
            True,
        ),
        (
            make_mock_user(19, ["gardener"], 1, ["castle"]),
            ("role:gardener", "account-role:villa"),
            False,
        ),
        (make_mock_user(19, [], 113, []), "account:114", False),
        (make_mock_user(19, [], 113, []), "account:113", True),
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            ("user:19", "account:113", "role:waitress", "account-role:restaurant"),
            True,
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["hotel"]),
            ("user:13", "account:113", "role:waitress", "role:chef"),
            False,
        ),
        (
            make_mock_user(19, ["waitress", "chef"], 113, ["hotel", "cinema"]),
            (
                "user:19",
                "account:113",
                "role:waitress",
                "role:chef",
                "account-role:hotel",
                "account-role:cinema",
            ),
            True,
        ),
        # more than one principal (as a list)
        (
            make_mock_user(19, ["waitress"], 113, ["hotel"]),
            ["user:13", ("account:113", "role:waitress", "role:chef")],
            False,  # not user 13; well a waitress, but not also a chef of hotel 113
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["hotel"]),
            ["user:13", ("account:113", "role:waitress"), "role:chef"],
            True,  # not user 13; well a waitress of hotel 113 -
        ),
        # finally, testing that empty principals are not accepted
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            (),
            False,
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            [],
            False,
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            None,
            False,
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            "",
            False,
        ),
        (
            make_mock_user(19, ["waitress"], 113, ["restaurant"]),
            [(), "role:waitress"],
            True,
        ),
    ],
)
def test_principals_match(mock_user, principals, should_match):
    assert user_matches_principals(mock_user, principals) == should_match


@pytest.mark.parametrize(
    "mock_user, modified_user, roles_to_modify, can_modify_roles",
    [
        # Admin user should be able to modify (admin-reader & consultant) roles
        (
            make_mock_user(19, ["admin"], 1, []),
            make_mock_user(20, ["admin-reader", "consultant"], 1, []),
            [3, 4],
            True,
        ),
        # Consultant user should not be able to modify (admin-reader) role
        (
            make_mock_user(19, ["consultant"], 1, []),
            make_mock_user(21, ["admin-reader"], 1, []),
            [3],
            False,
        ),
        # Admin-reader user should not be able to modify (admin-reader) role
        (
            make_mock_user(19, ["admin-reader"], 1, []),
            make_mock_user(22, ["admin-reader"], 1, []),
            [3],
            False,
        ),
        # Account-admin user should not be able to modify (admin-reader) role
        (
            make_mock_user(19, ["account-admin"], 1, []),
            make_mock_user(23, ["admin-reader"], 1, []),
            [3],
            False,
        ),
        # Account-admin user should be able to remove the (consultant) role
        (
            make_mock_user(18, ["account-admin"], 4, []),
            make_mock_user(24, ["consultant"], 4, []),
            [4],
            True,
        ),
        # Account-admin user should not be able to give the consultant role in an account without the Consultancy role
        (
            make_mock_user(18, ["account-admin"], 4, []),
            make_mock_user(24, [], 4, []),
            [4],
            False,
        ),
        # Account-admin user should be able to give the consultant role in a consultancy account
        (
            make_mock_user(18, ["account-admin"], 4, ["Consultancy"]),
            make_mock_user(24, [], 4, ["Consultancy"]),
            [4],
            True,
        ),
        # Account-admin user should not be able to modify (consultant) role of another account
        (
            make_mock_user(17, ["account-admin"], 1, []),
            make_mock_user(25, ["consultant"], 2, []),
            [4],
            False,
        ),
        # Consultant user should be able to modify (account-admin) role of the accoumt its consulting
        (
            make_mock_user(19, ["consultant"], 1, []),
            make_mock_user(26, ["account-admin"], 2, [], 1),
            [1],
            True,
        ),
    ],
)
def test_can_modify_role(
    db, setup_roles_users, mock_user, roles_to_modify, can_modify_roles, modified_user
):
    old_role_ids = {1: "account-admin", 3: "admin-reader", 4: "consultant"}
    roles_to_modify = [
        (
            db.session.scalar(select(Role.id).where(Role.name == old_role_ids[role]))
            if isinstance(role, int)
            else role
        )
        for role in roles_to_modify
    ]
    assert (
        can_modify_role(mock_user, roles_to_modify, modified_user) == can_modify_roles
    )


@pytest.mark.parametrize(
    "mock_user, modified_user, roles_to_modify",
    [
        # Empty role changes are not explicitly allowed.
        (
            make_mock_user(19, ["consultant"], 1, []),
            make_mock_user(20, ["account-admin"], 2, [], 1),
            [],
        ),
        # None is not an explicitly supported role.
        (
            make_mock_user(19, ["consultant"], 1, []),
            make_mock_user(21, ["account-admin"], 2, [], 1),
            [None],
        ),
        # Unsupported roles must not be allowed by falling through supported checks.
        (
            make_mock_user(19, ["consultant"], 1, []),
            make_mock_user(22, [], 2, [], 1),
            [SimpleNamespace(name="unsupported-role")],
        ),
        # Every requested role must be explicitly allowed, so one unsupported role denies the whole change.
        (
            make_mock_user(19, ["admin"], 1, []),
            make_mock_user(23, ["consultant"], 1, []),
            [
                SimpleNamespace(name="unsupported-role"),
                SimpleNamespace(name=CONSULTANT_ROLE),
            ],
        ),
    ],
)
def test_can_modify_role_denies_unexplicit_role_changes(
    db, setup_roles_users, mock_user, modified_user, roles_to_modify
):
    assert can_modify_role(mock_user, roles_to_modify, modified_user) is False


def test_consultant_can_modify_roles_at_any_depth_in_the_consultancy_chain():
    top = MockAccount(1, ["Consultancy"])
    mid = MockAccount(2, ["Consultancy"], consultancy_account=top)
    leaf = MockAccount(3, [], consultancy_account=mid)
    consultant = MockUser(19, "Tester", ["consultant"], top)
    leaf_user = MockUser(20, "Leaf user", ["account-admin"], leaf)

    # two levels down: the top consultancy's consultant may manage the leaf account's users
    assert can_modify_role(
        consultant, [SimpleNamespace(name="account-admin")], leaf_user
    )
    assert can_modify_role(
        consultant, [SimpleNamespace(name="account-member")], leaf_user
    )

    # a user of an unrelated account is not a consultancy ancestor
    other = MockAccount(9, [])
    other_user = MockUser(21, "Other user", ["account-member"], other)
    assert not can_modify_role(
        consultant, [SimpleNamespace(name="account-member")], other_user
    )
