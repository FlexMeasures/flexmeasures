from copy import deepcopy
import json
from datetime import datetime, timedelta

from flask import url_for
import pandas as pd
import pytest
from sqlalchemy import select, func, event, text

from pytz import utc

from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.generic_assets import GenericAssetType
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import Account
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.api.tests.utils import get_auth_token, UserContext, AccountContext
from flexmeasures.api.v3_0.tests.utils import get_asset_post_data, check_audit_log_event
from flexmeasures.api.common.utils.api_utils import copy_asset
from flexmeasures.utils.unit_utils import is_valid_unit


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_asset_types(
    client, setup_api_test_data, setup_roles_users, requesting_user
):
    get_asset_types_response = client.get(url_for("AssetTypesAPI:index"))
    print("Server responded with:\n%s" % get_asset_types_response.json)
    assert get_asset_types_response.status_code == 200
    assert isinstance(get_asset_types_response.json, list)
    assert len(get_asset_types_response.json) > 0
    assert isinstance(get_asset_types_response.json[0], dict)
    for key in ("id", "name", "description"):
        assert key in get_asset_types_response.json[0].keys()


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),  # the case without auth: authentication will fail
        (
            "test_dummy_user_3@seita.nl",
            403,
        ),  # fails authorization to get assets on another account
    ],
    indirect=["requesting_user"],
)
def test_get_assets_badauth(client, setup_api_test_data, requesting_user, status_code):
    """
    Attempt to get assets with wrong or missing auth.
    """
    test_prosumer = find_user_by_email("test_prosumer_user@seita.nl")
    query = {"account_id": test_prosumer.account.id}

    get_assets_response = client.get(url_for("AssetAPI:index"), query_string=query)
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == status_code


@pytest.mark.parametrize(
    ("whose_asset", "exp_status"),
    [
        # okay to look at assets in own account
        ("test_supplier_user_4@seita.nl", 200),
        # not okay to see assets owned by other accounts
        ("test_prosumer_user@seita.nl", 403),
        # proper 404 for non-existing asset
        (None, 404),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_asset_nonaccount_access(
    client, setup_api_test_data, whose_asset, exp_status, requesting_user
):
    """Without being on the same account, test correct responses when accessing one asset."""
    if isinstance(whose_asset, str):
        with UserContext(whose_asset) as owner:
            asset_id = owner.account.generic_assets[0].id
    else:
        asset_id = 8171766575  # non-existent asset ID

    asset_response = client.get(
        url_for("AssetAPI:fetch_one", id=asset_id),
        follow_redirects=True,
    )
    assert asset_response.status_code == exp_status
    if exp_status == 404:
        assert asset_response.json["message"] == "No asset found with ID 8171766575."


@pytest.mark.parametrize(
    "requesting_user, account_name, num_assets, use_pagination, sort_by, sort_dir, expected_name_of_first_asset",
    [
        ("test_admin_user@seita.nl", "Prosumer", 1, False, None, None, None),
        ("test_admin_user@seita.nl", "Supplier", 2, False, None, None, None),
        (
            "test_admin_user@seita.nl",
            "Supplier",
            2,
            False,
            "name",
            "asc",
            "incineration line",
        ),
        (
            "test_admin_user@seita.nl",
            "Supplier",
            2,
            False,
            "name",
            "desc",
            "Test wind turbine",
        ),
        ("test_consultant@seita.nl", "ConsultancyClient", 1, False, None, None, None),
        ("test_admin_user@seita.nl", "Prosumer", 1, True, None, None, None),
    ],
    indirect=["requesting_user"],
)
def test_get_assets(
    client,
    setup_api_test_data,
    setup_accounts,
    account_name,
    num_assets,
    use_pagination,
    sort_by,
    sort_dir,
    expected_name_of_first_asset,
    requesting_user,
):
    """
    Get assets per account.
    Our user here is admin, so is allowed to see all assets.
    Pagination is tested only in passing, we should test filtering and page > 1
    """
    query = {"account_id": setup_accounts[account_name].id}
    if use_pagination:
        query["page"] = 1

    if sort_by:
        query["sort_by"] = sort_by

    if sort_dir:
        query["sort_dir"] = sort_dir

    get_assets_response = client.get(
        url_for("AssetAPI:index"),
        query_string=query,
    )
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 200

    if use_pagination:
        assets = get_assets_response.json["data"]
        assert get_assets_response.json["num-records"] == num_assets
        assert get_assets_response.json["filtered-records"] == num_assets
    else:
        assets = get_assets_response.json

        if sort_by:
            assert assets[0]["name"] == expected_name_of_first_asset

    assert len(assets) == num_assets

    if account_name == "Supplier":  # one deep dive
        turbine = {}
        for asset in assets:
            if asset["name"] == "Test wind turbine":
                turbine = asset
        assert turbine
        assert turbine["account_id"] == setup_accounts["Supplier"].id


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_sort_by_owner_uses_account_name(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    """Sorting by 'owner' should order by the account's name, not its (arbitrary) id."""
    account_name_by_id = {
        account.id: account.name for account in setup_accounts.values()
    }

    query = {"all_accessible": True, "sort_by": "owner", "sort_dir": "asc"}
    response = client.get(url_for("AssetAPI:index"), query_string=query)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200

    account_names_seen = [
        account_name_by_id.get(asset["account_id"])
        for asset in response.json
        if asset["account_id"] is not None
    ]
    assert account_names_seen == sorted(account_names_seen)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize("sort_by", ["id", "name", "owner"])
def test_get_assets_sort_with_search_filter(
    client, setup_api_test_data, setup_accounts, sort_by, requesting_user
):
    """Sorting must still apply when combined with a search filter.

    Regression test: sorting is applied to a UNION ALL of a private-assets and
    a public-assets query; ordering the individual union members doesn't
    guarantee the combined result is ordered, and the "owner" sort clause
    used to raise a 500 (auto-correlation error) when combined with a filter.

    We compare the asc- and desc-sorted asset ID sequences (rather than
    asserting a specific order) to sidestep Postgres/Python string collation
    differences: what matters here is that both directions are actually
    sorted (each other's reverse) and that the filter is respected.
    """

    def get_sort_key(asset):
        # for ties (e.g. two assets under the same owner), only the sorted-on
        # value's order is guaranteed to reverse between asc and desc, not
        # the tie-breaking order of ids within a repeated value
        if sort_by == "owner":
            return asset["account_id"]
        return asset[sort_by]

    def get_ids_and_values(sort_dir):
        query = {
            "all_accessible": True,
            "filter": "e",  # broad filter matching multiple assets/accounts
            "sort_by": sort_by,
            "sort_dir": sort_dir,
        }
        response = client.get(url_for("AssetAPI:index"), query_string=query)
        print("Server responded with:\n%s" % response.json)
        assert response.status_code == 200
        ids = [asset["id"] for asset in response.json]
        values = [get_sort_key(asset) for asset in response.json]
        return ids, values

    ids_asc, values_asc = get_ids_and_values("asc")
    ids_desc, values_desc = get_ids_and_values("desc")

    assert len(ids_asc) > 1  # otherwise sorting isn't actually tested
    assert set(ids_asc) == set(ids_desc)  # filter is respected either way
    assert values_asc == list(reversed(values_desc))
    assert values_asc != values_desc  # sorting actually took effect


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_paging_without_sort_sees_all_assets(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """Paging through the asset list without a sort order must not skip assets.

    Regression test: without a sort order (or when sorting ties on e.g. owner),
    the query had no total order, so Postgres was free to return rows in
    whatever order each query plan produced. Walking LIMIT/OFFSET pages then
    showed some assets twice and never showed others (#2572).
    """
    account = setup_accounts["Prosumer"]
    asset_type = db.session.query(GenericAssetType).first()
    for i in range(30):
        db.session.add(
            GenericAsset(
                name=f"paging-test asset {i:02d}",
                generic_asset_type_id=asset_type.id,
                account_id=account.id,
            )
        )
    db.session.commit()

    per_page = 3
    seen_ids: list[int] = []
    page = 1
    total_pages = None
    while total_pages is None or page <= total_pages:
        response = client.get(
            url_for("AssetAPI:index"),
            query_string={"page": page, "per_page": per_page, "all_accessible": True},
        )
        assert response.status_code == 200
        seen_ids.extend(asset["id"] for asset in response.json["data"])
        total_pages = -(-response.json["filtered-records"] // per_page)
        page += 1
        assert page <= 100  # pagination terminates

    duplicates = len(seen_ids) - len(set(seen_ids))
    assert duplicates == 0, f"unsorted paging duplicated {duplicates} rows"
    num_assets = db.session.query(GenericAsset).count()
    assert (
        len(set(seen_ids)) == num_assets
    ), f"unsorted paging skipped {num_assets - len(set(seen_ids))} assets"

    # Clean up: later tests count the assets the fixtures seeded.
    db.session.query(GenericAsset).filter(
        GenericAsset.name.like("paging-test asset%")
    ).delete(synchronize_session=False)
    db.session.commit()


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_unsupported_sort_by_still_orders_by_id(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    """An unsupported sort_by must not silently drop the ordering.

    The public API validates sort_by, but query_assets_by_search_terms is a utility other callers
    may use; an unsupported field used to leave the query unordered, which reintroduces the unstable
    paging from #2572. We assert the ordering on the compiled statement rather than on observed row
    order, since an unordered query may happen to return ascending ids.
    """
    from flexmeasures.data.queries.generic_assets import (
        query_assets_by_search_terms,
    )

    for search_terms, filter_statement in (
        (None, True),
        (["e"], GenericAsset.account_id.isnot(None)),
    ):
        for sort_dir in ("asc", "desc"):
            query = query_assets_by_search_terms(
                search_terms=search_terms,
                filter_statement=filter_statement,
                sort_by="unsupported_field",
                sort_dir=sort_dir,
            )
            compiled = query.compile(compile_kwargs={"literal_binds": False})
            compiled_str = str(compiled)
            assert "ORDER BY" in compiled_str, compiled_str[-200:]
            order_by_clause = compiled_str.split("ORDER BY")[-1]
            # exactly one ordering expression: the asset id, ascending
            assert order_by_clause.strip() in (
                "anon_1.id ASC",
                "anon_1.id",
                "generic_asset.id ASC",
                "generic_asset.id",
            ), order_by_clause


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_filtered_by_asset_type(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    supplier_account = setup_accounts["Supplier"]
    supplier_account_id = supplier_account.id
    supplier_assets = supplier_account.generic_assets

    requested_type_id = supplier_assets[0].generic_asset_type_id
    expected_assets = [
        asset
        for asset in supplier_assets
        if asset.generic_asset_type_id == requested_type_id
    ]

    response = client.get(
        url_for("AssetAPI:index"),
        query_string={
            "account_id": supplier_account_id,
            "asset_type": requested_type_id,
        },
    )

    assert response.status_code == 200
    assert len(response.json) == len(expected_assets)
    assert all(
        asset["generic_asset_type"]["id"] == requested_type_id
        for asset in response.json
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_does_not_scale_query_count_with_catalog_size(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    """The assets-list endpoint dumps each asset's owner, generic_asset_type, sensors and child_assets.

    Those relations must be eager-loaded, so the SQL statement count stays constant as the
    catalog grows, rather than scaling with it (an N+1 query per asset per relation).
    """

    def seed_assets(num_assets: int, tag: str) -> GenericAssetType:
        """Create num_assets assets, each with its own owner (so the identity map can't mask
        an N+1 by reusing an already-loaded owner) and a sensor, under a shared, tagged type.
        """
        asset_type = GenericAssetType(name=f"n1-bench-type-{tag}")
        db.session.add(asset_type)
        db.session.flush()
        for i in range(num_assets):
            asset = GenericAsset(
                name=f"n1-bench-asset-{tag}-{i}",
                generic_asset_type=asset_type,
                owner=Account(name=f"n1-bench-account-{tag}-{i}"),
            )
            db.session.add(asset)
            db.session.flush()
            db.session.add(
                Sensor(
                    name=f"n1-bench-sensor-{tag}-{i}",
                    generic_asset=asset,
                    event_resolution="PT15M",
                    unit="MW",
                )
            )
        db.session.commit()
        return asset_type

    def count_queries_for_index_request(asset_type: GenericAssetType) -> int:
        count = {"n": 0}

        def _count(*args, **kwargs):
            count["n"] += 1

        event.listen(db.engine, "before_cursor_execute", _count)
        try:
            response = client.get(
                url_for("AssetAPI:index"),
                query_string={"all_accessible": "true", "asset_type": asset_type.id},
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", _count)
        assert response.status_code == 200
        return count["n"]

    small_count = count_queries_for_index_request(seed_assets(2, tag="small"))
    large_count = count_queries_for_index_request(seed_assets(20, tag="large"))

    # A few extra statements (auth, account lookups) are fine, but the count must not grow with catalog size.
    assert large_count <= small_count + 5, (
        f"SQL statement count grew with catalog size ({small_count} for 2 assets vs "
        f"{large_count} for 20), which points to a reintroduced N+1 query pattern."
    )


@pytest.mark.parametrize(
    "requesting_user, sort_by, sort_dir, expected_name_of_first_sensor",
    [
        ("test_admin_user@seita.nl", None, None, None),
        ("test_admin_user@seita.nl", "name", "asc", "empty temperature sensor"),
        ("test_admin_user@seita.nl", "name", "desc", "some temperature sensor"),
    ],
    indirect=["requesting_user"],
)
def test_fetch_asset_sensors(
    client,
    setup_api_test_data,
    requesting_user,
    sort_by,
    sort_dir,
    expected_name_of_first_sensor,
):
    """
    Retrieve all sensors associated with a specific asset.

    This test checks for these metadata fields and the number of sensors returned, as well as
    confirming that the response is a list of dictionaries, each containing a valid unit.
    """

    query = {}

    if sort_by:
        query["sort_by"] = sort_by

    if sort_dir:
        query["sort_dir"] = sort_dir

    asset_id = setup_api_test_data["some gas sensor"].generic_asset_id
    response = client.get(
        url_for("AssetAPI:asset_sensors", id=asset_id), query_string=query
    )

    print("Server responded with:\n%s" % response.json)

    assert response.status_code == 200
    assert response.json["status"] == 200
    assert isinstance(response.json["data"], list)
    assert isinstance(response.json["data"][0], dict)
    assert is_valid_unit(response.json["data"][0]["unit"])
    assert response.json["num-records"] == 3
    assert response.json["filtered-records"] == 3

    if sort_by:
        assert response.json["data"][0]["name"] == expected_name_of_first_sensor


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_fetch_asset_sensors_forbidden_without_asset_read_access(
    client,
    setup_api_test_data,
    requesting_user,
):
    supplier_asset_id = setup_api_test_data["some gas sensor"].generic_asset_id

    response = client.get(url_for("AssetAPI:asset_sensors", id=supplier_asset_id))

    assert response.status_code == 403


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_fetch_asset_sensors_uses_all_parsed_filter_terms(
    client,
    setup_api_test_data,
    requesting_user,
):
    sensor = setup_api_test_data["some gas sensor"]

    response = client.get(
        url_for("AssetAPI:asset_sensors", id=sensor.generic_asset_id),
        query_string={"filter": f"does-not-match {sensor.id}"},
    )

    assert response.status_code == 200
    assert [s["id"] for s in response.json["data"]] == [sensor.id]
    assert response.json["filtered-records"] == 1


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_asset_with_children(client, add_asset_with_children, requesting_user):
    """
    Get asset `parent` with children `child_1` and `child_2`.
    We expect the response to be the serialized asset including its
    child assets in the field `child_assets`.
    """

    parent = add_asset_with_children["parent"]
    get_assets_response = client.get(
        url_for("AssetAPI:fetch_one", id=parent.id),
    )
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 200
    assert len(get_assets_response.json["child_assets"]) == 2


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_top_level_only(client, add_asset_with_children, requesting_user):
    """
    Listing assets with `depth=0` returns only assets without a parent asset.
    The unfiltered listing is checked as well, to show that the children would otherwise be included.
    """
    parent = add_asset_with_children["parent"]
    child_ids = {add_asset_with_children[f"child_{i}"].id for i in (1, 2)}

    full_response = client.get(
        url_for("AssetAPI:index"),
        query_string={"all_accessible": "true"},
    )
    assert full_response.status_code == 200
    full_asset_ids = {asset["id"] for asset in full_response.json}
    assert parent.id in full_asset_ids
    assert child_ids <= full_asset_ids

    top_level_response = client.get(
        url_for("AssetAPI:index"),
        query_string={"all_accessible": "true", "depth": 0},
    )
    print("Server responded with:\n%s" % top_level_response.json)
    assert top_level_response.status_code == 200
    top_level_asset_ids = {asset["id"] for asset in top_level_response.json}
    assert parent.id in top_level_asset_ids
    assert not child_ids & top_level_asset_ids


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_top_level_only_record_counts(
    client, add_asset_with_children, requesting_user
):
    """
    `num-records` reports the size of the scope that the search filter is applied to, so it respects `depth` just like the paginated query does.
    Without that, a client showing the listing would report the descendants as having been filtered out by the search.
    """
    response = client.get(
        url_for("AssetAPI:index"),
        query_string={
            "all_accessible": "true",
            "depth": 0,
            "page": 1,
            "per_page": 100,
        },
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    assert response.json["num-records"] == len(response.json["data"])
    assert response.json["num-records"] == response.json["filtered-records"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_assets_can_exclude_public(client, setup_api_test_data, requesting_user):
    """An explicit include_public=false leaves public assets out of a listing across accounts, where they come along per default.

    The default listing is checked as well, to show that the public asset would otherwise be included.
    """
    default_response = client.get(
        url_for("AssetAPI:index"),
        query_string={"all_accessible": "true"},
    )
    assert default_response.status_code == 200
    assert "troposphere" in {asset["name"] for asset in default_response.json}

    response = client.get(
        url_for("AssetAPI:index"),
        query_string={"all_accessible": "true", "include_public": "false"},
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    names = {asset["name"] for asset in response.json}
    assert "troposphere" not in names
    assert names, "excluding public assets should not empty the listing"


@pytest.mark.parametrize("requesting_user", [None], indirect=True)
def test_get_public_assets_noauth(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    get_assets_response = client.get(url_for("AssetAPI:public"))
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 401


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_public_assets(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    get_assets_response = client.get(
        url_for("AssetAPI:public"), headers={"Authorization": auth_token}
    )
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 200
    assert len(get_assets_response.json) == 1
    assert get_assets_response.json[0]["name"] == "troposphere"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_alter_an_asset(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    # Without being an account-admin, no top-level asset can be created.
    with AccountContext("Test Prosumer Account") as prosumer:
        prosumer_asset = prosumer.generic_assets[0]
        prosumer_asset_type_id = prosumer_asset.generic_asset_type_id
        prosumer_id = prosumer.id
    asset_creation_response = client.post(
        url_for("AssetAPI:post"),
        json={
            "name": "Should be forbidden top-level asset",
            "latitude": 30.1,
            "longitude": 100.42,
            "generic_asset_type_id": prosumer_asset_type_id,
            "account_id": prosumer_id,
        },
    )
    print(f"Creation Response: {asset_creation_response.json}")
    assert asset_creation_response.status_code == 403
    # Editing is allowed. Deletion of an empty asset is tested separately.
    latitude, name = prosumer_asset.latitude, prosumer_asset.name
    asset_edit_response = client.patch(
        url_for("AssetAPI:patch", id=prosumer_asset.id),
        json={
            "latitude": 11.1,
            "name": "other",
            "account_id": prosumer_id,
        },
    )
    print(f"Editing Response: {asset_edit_response.json}")
    assert asset_edit_response.status_code == 200
    assert asset_edit_response.json["account_id"] == prosumer_id

    for other_account_id in (None, setup_accounts["Supplier"].id):
        ownership_change_response = client.patch(
            url_for("AssetAPI:patch", id=prosumer_asset.id),
            json={"account_id": other_account_id},
        )
        assert ownership_change_response.status_code == 422
        assert ownership_change_response.json["message"]["json"] == {
            "account_id": ["Cannot change the account of an asset."]
        }
        assert prosumer_asset.account_id == prosumer_id

    # Resetting changes to keep other tests clean here
    asset_edit_response = client.patch(
        url_for("AssetAPI:patch", id=prosumer_asset.id),
        json={
            "latitude": latitude,
            "name": name,
        },
    )
    print(f"Editing Response: {asset_edit_response.json}")
    assert asset_edit_response.status_code == 200

    check_audit_log_event(
        db=db,
        event=f"Updated: name, From: {name}, To: other",
        user=requesting_user,
        asset=prosumer_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Updated: latitude, From: {latitude}, To: 11.1",
        user=requesting_user,
        asset=prosumer_asset,
    )


@pytest.mark.parametrize(
    "bad_json_str, error_msg",
    [
        (None, "may not be null"),
        ("{", "Not a valid JSON"),
        ('{"hallo": world}', "Not a valid JSON"),
        ('{"sensors_to_show": [0, 1]}', "No sensor found"),  # no sensor with ID 0
        ('{"sensors_to_show": [1, [0, 2]]}', "No sensor found"),  # no sensor with ID 0
        (
            '{"sensors_to_show": [1, [2, [3, 4]]]}',
            "All elements in a list within 'sensors_to_show' must be integers.",
        ),  # nesting level max 1
        (
            '{"sensors_to_show": [1, "2"]}',
            "Invalid item type in 'sensors_to_show'. Expected int, list, or dict.",
        ),  # non-integer sensor ID
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_alter_an_asset_with_bad_json_attributes(
    client,
    setup_api_test_data,
    setup_accounts,
    bad_json_str,
    error_msg,
    requesting_user,
):
    """Check whether updating an asset's attributes with a badly structured JSON fails."""
    with AccountContext("Test Prosumer Account") as prosumer:
        prosumer_asset = prosumer.generic_assets[0]
    asset_edit_response = client.patch(
        url_for("AssetAPI:patch", id=prosumer_asset.id),
        json={"attributes": bad_json_str},
    )
    print(f"Editing Response: {asset_edit_response.json}")
    assert asset_edit_response.status_code == 422
    assert error_msg in asset_edit_response.json["message"]["json"]["attributes"][0]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_alter_an_asset_with_json_attributes(
    client, setup_api_test_data, setup_accounts, requesting_user
):
    """Check whether updating an asset's attributes with a properly structured JSON succeeds."""
    with AccountContext("Test Prosumer Account") as prosumer:
        prosumer_asset = prosumer.generic_assets[0]
        assert prosumer_asset.attributes[
            "sensors_to_show"
        ]  # make sure we run this test on an asset with a non-empty sensors_to_show attribute
    asset_edit_response = client.patch(
        url_for("AssetAPI:patch", id=prosumer_asset.id),
        json={
            "attributes": json.dumps(prosumer_asset.attributes)
        },  # we're not changing values to keep other tests clean here
    )
    print(f"Editing Response: {asset_edit_response.json}")
    assert asset_edit_response.status_code == 200


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_alter_an_asset_to_no_graphs_and_back_to_suggested_graphs(
    client, setup_api_test_data, requesting_user, db
):
    """Setting sensors_to_show to [] means no graphs, and setting it to null resets it, so graphs are suggested."""
    with AccountContext("Test Prosumer Account") as prosumer:
        prosumer_asset_id = prosumer.generic_assets[0].id
    prosumer_asset = db.session.get(GenericAsset, prosumer_asset_id)
    original_sensors_to_show = prosumer_asset.sensors_to_show
    try:
        for sensors_to_show, expected_event in (
            ([], "Updated sensors_to_show: no graphs"),
            (None, "Updated sensors_to_show: not set, so graphs are suggested"),
        ):
            response = client.patch(
                url_for("AssetAPI:patch", id=prosumer_asset.id),
                json={"sensors_to_show": sensors_to_show},
            )
            assert response.status_code == 200, response.json
            assert json.loads(response.json["sensors_to_show"]) == sensors_to_show
            db.session.refresh(prosumer_asset)
            assert prosumer_asset.sensors_to_show == sensors_to_show
            # null is stored as SQL NULL (not as the JSON value null), so the migration's IS NULL finds it
            assert db.session.execute(
                text(
                    "SELECT sensors_to_show IS NULL FROM generic_asset WHERE id = :id"
                ),
                dict(id=prosumer_asset.id),
            ).scalar_one() == (sensors_to_show is None)
            check_audit_log_event(
                db=db,
                event=expected_event,
                user=requesting_user,
                asset=prosumer_asset,
            )
    finally:
        prosumer_asset.sensors_to_show = original_sensors_to_show
        db.session.commit()


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_post_an_asset_with_other_account(client, setup_api_test_data, requesting_user):
    """Catch auth error, when account-admin posts an asset for another account"""
    with AccountContext("Test Supplier Account") as supplier:
        supplier_id = supplier.id
    post_data = get_asset_post_data()
    post_data["account_id"] = supplier_id
    asset_creation_response = client.post(
        url_for("AssetAPI:post"),
        json=post_data,
    )
    print(f"Creation Response: {asset_creation_response.json}")
    assert asset_creation_response.status_code == 403


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_an_asset_with_nonexisting_field(
    client, setup_api_test_data, requesting_user
):
    """Posting a field that is unexpected leads to a 422"""
    post_data = get_asset_post_data()
    post_data["nnname"] = "This field does not exist"
    asset_creation = client.post(
        url_for("AssetAPI:post"),
        json=post_data,
    )
    assert asset_creation.status_code == 422
    assert asset_creation.json["message"]["json"]["nnname"][0] == "Unknown field."


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_posting_multiple_assets(client, setup_api_test_data, requesting_user):
    """We can only send one at a time"""
    post_data1 = get_asset_post_data()
    post_data2 = get_asset_post_data()
    post_data2["name"] = "Test battery 3"
    asset_creation = client.post(
        url_for("AssetAPI:post"),
        json=[post_data1, post_data2],
    )
    print(f"Response: {asset_creation.json}")
    assert asset_creation.status_code == 422
    assert asset_creation.json["message"]["json"]["_schema"][0] == "Invalid input type."


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_an_asset_with_invalid_data(
    client, setup_api_test_data, requesting_user, db
):
    """
    Add an asset with some fields having invalid data and one field missing.
    The right error messages should be in the response and the number of assets has not increased.
    """
    num_assets_before = len(requesting_user.account.generic_assets)

    post_data = get_asset_post_data()
    post_data["name"] = "Something new"
    post_data["longitude"] = 300.9
    del post_data["generic_asset_type_id"]

    post_asset_response = client.post(
        url_for("AssetAPI:post"),
        json=post_data,
    )
    print("Server responded with:\n%s" % post_asset_response.json)
    assert post_asset_response.status_code == 422

    assert (
        "exceeds the maximum longitude"
        in post_asset_response.json["message"]["json"]["longitude"][0]
    )
    assert (
        "required field"
        in post_asset_response.json["message"]["json"]["generic_asset_type_id"][0]
    )

    assert (
        db.session.scalar(
            select(func.count())
            .select_from(GenericAsset)
            .filter_by(account_id=requesting_user.account.id)
        )
        == num_assets_before
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_an_asset(client, setup_api_test_data, requesting_user, db):
    """
    Post one extra asset, as an admin user.
    TODO: Soon we'll allow creating assets on an account-basis, i.e. for users
          who have the user role "account-admin" or something similar. Then we'll
          test that here.
    """
    post_data = get_asset_post_data()
    post_assets_response = client.post(
        url_for("AssetAPI:post"),
        json=post_data,
    )
    print("Server responded with:\n%s" % post_assets_response.json)
    assert post_assets_response.status_code == 201
    assert post_assets_response.json["latitude"] == 30.1

    asset: GenericAsset = db.session.execute(
        select(GenericAsset).filter_by(name="Test battery 2")
    ).scalar_one_or_none()
    assert asset is not None
    assert asset.latitude == 30.1

    check_audit_log_event(
        db=db,
        event=f"Created asset '{asset.name}': {asset.id}",
        user=requesting_user,
        asset=asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_an_asset(client, setup_api_test_data, requesting_user, db):
    existing_asset = setup_api_test_data["some gas sensor"].generic_asset
    existing_asset_id, existing_asset_name = existing_asset.id, existing_asset.name

    delete_asset_response = client.delete(
        url_for("AssetAPI:delete", id=existing_asset_id),
    )
    assert delete_asset_response.status_code == 204
    deleted_asset = db.session.execute(
        select(GenericAsset).filter_by(id=existing_asset_id)
    ).scalar_one_or_none()
    assert deleted_asset is None

    audit_log = db.session.execute(
        select(AssetAuditLog).filter_by(
            event=f"Deleted asset '{existing_asset_name}': {existing_asset_id}",
            active_user_id=requesting_user.id,
            active_user_name=requesting_user.username,
        )
    ).scalar_one_or_none()
    assert audit_log.affected_asset_id is None


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl"],
    indirect=True,
)
def test_consultant_can_read(
    client,
    setup_api_test_data,
    setup_accounts,
    requesting_user,
):
    """
    The Consultant Account reads the assets from the ConsultancyClient Account.
    """
    account_name = "ConsultancyClient"
    query = {"account_id": setup_accounts[account_name].id}

    get_assets_response = client.get(
        url_for("AssetAPI:index"),
        query_string=query,
    )
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 200
    assert len(get_assets_response.json) == 1
    assert get_assets_response.json[0]["name"] == "Test ConsultancyClient Asset"


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_patch(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """
    Try to edit an asset belonging to the ConsultancyClient account with the Consultant account.
    The Consultant account only has read access.
    """
    consultancy_client_asset = db.session.execute(
        select(GenericAsset).filter_by(name="Test ConsultancyClient Asset")
    ).scalar_one_or_none()
    print(consultancy_client_asset)

    asset_edit_response = client.patch(
        url_for("AssetAPI:patch", id=consultancy_client_asset.id),
        json={
            "latitude": 0,
        },
    )
    print(f"Editing Response: {asset_edit_response.json}")
    assert asset_edit_response.status_code == 200


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultancy_user_without_consultant_access@seita.nl"],
    indirect=True,
)
def test_consultancy_user_without_consultant_role(
    client,
    setup_api_test_data,
    setup_accounts,
    requesting_user,
):
    """
    The Consultant Account user without customer manager role can not read.
    """
    account_name = "ConsultancyClient"
    query = {"account_id": setup_accounts[account_name].id}

    get_assets_response = client.get(
        url_for("AssetAPI:index"),
        query_string=query,
    )
    print("Server responded with:\n%s" % get_assets_response.json)
    assert get_assets_response.status_code == 403


@pytest.mark.parametrize(
    "parent_name, child_name, pre_existing_root, fails",
    [
        ("parent", "child_4", False, False),
        (None, "child_1", False, False),
        (None, "duplicate_root_name", True, True),
        ("parent", "child_1", False, True),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_an_asset_with_existing_name(
    client,
    add_asset_with_children,
    parent_name,
    child_name,
    pre_existing_root,
    fails,
    requesting_user,
    db,
):
    """Catch DB error (Unique key violated) correctly.

    Cases:
        1) Create a child asset
        2) Create an orphan asset with a name that already exists under a parent asset
        3) Create an orphan asset with an existing root asset name in the same account.
        4) Create a child asset with a name that already exists among its siblings.
    """

    post_data = get_asset_post_data()

    def get_asset_by_name(asset_name):
        return db.session.execute(
            select(GenericAsset).filter_by(name=asset_name)
        ).scalar_one_or_none()

    parent = None
    if parent_name:
        parent = get_asset_by_name(parent_name)

    post_data["name"] = child_name
    post_data["account_id"] = (
        parent.account_id if parent else requesting_user.account_id
    )

    if parent:
        post_data["parent_asset_id"] = parent.id
    else:
        post_data["parent_asset_id"] = None

    if pre_existing_root:
        db.session.add(
            GenericAsset(
                name=child_name,
                generic_asset_type=add_asset_with_children[
                    "child_1"
                ].generic_asset_type,
                account_id=requesting_user.account_id,
            )
        )
        db.session.flush()

    asset_creation_response = client.post(
        url_for("AssetAPI:post"),
        json=post_data,
    )

    if fails:
        assert asset_creation_response.status_code == 422
        assert (
            "already exists"
            in asset_creation_response.json["message"]["json"]["name"][0]
        )
    else:
        assert asset_creation_response.status_code == 201

        for key, val in post_data.items():
            assert asset_creation_response.json[key] == val

        # check that the asset exists
        assert (
            db.session.get(GenericAsset, asset_creation_response.json["id"]) is not None
        )


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl"],
    indirect=True,
)
def test_consultant_get_asset(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """
    The Consultant Account reads an asset from the ConsultancyClient Account.
    """
    asset = db.session.execute(
        select(GenericAsset).filter_by(name="Test ConsultancyClient Asset")
    ).scalar_one_or_none()

    get_asset_response = client.get(url_for("AssetAPI:get", id=asset.id))
    print("Server responded with:\n%s" % get_asset_response.json)
    assert get_asset_response.status_code == 200
    assert get_asset_response.json["name"] == "Test ConsultancyClient Asset"


def test_copy_asset(setup_api_test_data, setup_accounts, db):
    """
    Test all four placement use cases for copy_asset and verify direct sensors are copied.

    1. Neither account nor parent given  → same account, same parent (sibling copy).
    2. Only account given                → top-level asset in the given account.
    3. Only parent given                 → under the parent, inheriting its account.
    4. Both account and parent given     → under the parent, in the given account
                                           (cross-account parent relationship allowed).
    """
    prosumer_account = setup_accounts["Prosumer"]
    supplier_account = setup_accounts["Supplier"]

    # Source assets created by setup_generic_assets (via setup_api_test_data dependency)
    battery = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    turbine = db.session.scalars(
        select(GenericAsset).filter_by(name="Test wind turbine")
    ).first()

    assert battery is not None, "Battery asset must exist in Prosumer account"
    assert turbine is not None, "Wind turbine asset must exist in Supplier account"

    # Add a deterministic sensor on battery so we can verify deep copy behavior.
    source_sensor = Sensor(
        name="copy-source-sensor",
        generic_asset=battery,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(source_sensor)
    db.session.flush()

    # Create a parent asset in the Supplier account for use cases 3 and 4.
    parent = GenericAsset(
        name="Test parent for copy",
        generic_asset_type=battery.generic_asset_type,
        owner=supplier_account,
    )
    db.session.add(parent)
    db.session.flush()

    # 1. Neither given → sibling copy (same account, same parent)
    copy1 = copy_asset(battery).asset
    assert copy1.name == f"{battery.name} (Copy)"
    assert copy1.account_id == battery.account_id
    assert copy1.parent_asset_id == battery.parent_asset_id  # None

    copied_sensor = db.session.scalars(
        select(Sensor).filter(
            Sensor.generic_asset_id == copy1.id,
            Sensor.name == source_sensor.name,
        )
    ).first()
    assert copied_sensor is not None
    assert copied_sensor.unit == source_sensor.unit
    assert copied_sensor.event_resolution == source_sensor.event_resolution

    # 2. Only account given → top-level in target account
    # Use the turbine so the name doesn't clash with copy1 (parent_asset_id is None for both).
    copy2 = copy_asset(turbine, account=prosumer_account).asset
    assert copy2.name == f"{turbine.name} (Copy)"
    assert copy2.account_id == prosumer_account.id
    assert copy2.parent_asset_id is None

    # 3. Only parent given → under parent, inherits parent's account
    copy3 = copy_asset(battery, parent_asset=parent).asset
    assert copy3.name == f"{battery.name} (Copy)"
    assert copy3.account_id == parent.account_id  # Supplier account
    assert copy3.parent_asset_id == parent.id

    # 4. Both given → under parent, in explicitly given account (cross-account)
    copy4 = copy_asset(turbine, account=prosumer_account, parent_asset=parent).asset
    assert copy4.name == f"{turbine.name} (Copy)"
    assert copy4.account_id == prosumer_account.id
    assert copy4.parent_asset_id == parent.id


def test_copy_asset_increments_name_under_same_parent(
    setup_api_test_data, setup_accounts, db
):
    """
    Copying the same asset repeatedly under the same parent increments copy names.

    Expected pattern:
    - first copy  -> ``<name> (Copy)``
    - second copy -> ``<name> (Copy 2)``
    - third copy  -> ``<name> (Copy 3)``
    """
    prosumer_account = setup_accounts["Prosumer"]
    battery = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert battery is not None

    # Create a dedicated parent so this test is independent of others.
    parent = GenericAsset(
        name="Test parent for duplicate-name failure",
        generic_asset_type_id=battery.generic_asset_type_id,
        account_id=prosumer_account.id,
    )
    db.session.add(parent)
    db.session.flush()

    # First copy under the parent.
    first_copy = copy_asset(battery, parent_asset=parent).asset
    assert first_copy.parent_asset_id == parent.id
    assert first_copy.name == f"{battery.name} (Copy)"

    # Second and third copies increment the suffix.
    second_copy = copy_asset(battery, parent_asset=parent).asset
    assert second_copy.parent_asset_id == parent.id
    assert second_copy.name == f"{battery.name} (Copy 2)"

    third_copy = copy_asset(battery, parent_asset=parent).asset
    assert third_copy.parent_asset_id == parent.id
    assert third_copy.name == f"{battery.name} (Copy 3)"


def test_copy_template_asset_drops_template_metadata(
    setup_api_test_data, setup_accounts, db
):
    """Copying a template should yield a regular asset in the target account."""
    prosumer_account = setup_accounts["Prosumer"]
    battery = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert battery is not None

    template_asset = GenericAsset(
        name="Battery Template",
        generic_asset_type_id=battery.generic_asset_type_id,
        account_id=None,
        description=(
            "Single battery asset with example power and state-of-charge sensors, "
            "plus a basic storage flex-model. Copy this to start modeling a battery."
        ),
        attributes={"template": {"key": "battery-template", "has_scenarios": False}},
    )
    db.session.add(template_asset)
    db.session.flush()
    template_sensor = Sensor(
        name="electricity-power",
        generic_asset_id=template_asset.id,
        unit="kW",
        timezone="UTC",
        event_resolution=timedelta(minutes=15),
        attributes={"template_role": "power", "consumption_is_positive": True},
    )
    db.session.add(template_sensor)
    db.session.flush()

    assert template_asset.attributes["template"]["key"] == "battery-template"
    assert "Copy this" in template_asset.description

    copied_asset = copy_asset(template_asset, account=prosumer_account).asset
    copied_sensor = db.session.scalars(
        select(Sensor).filter_by(generic_asset_id=copied_asset.id)
    ).one()

    assert copied_asset.account_id == prosumer_account.id
    assert copied_asset.parent_asset_id is None
    assert copied_asset.attributes == {}
    assert copied_asset.description == (
        "Single battery asset with example power and state-of-charge sensors, "
        "plus a basic storage flex-model."
    )
    assert copied_sensor.attributes == {"consumption_is_positive": True}

    # The source template stays available as a template for future copies.
    assert template_asset.attributes["template"]["key"] == "battery-template"
    assert "Copy this" in template_asset.description
    assert template_sensor.attributes["template_role"] == "power"


def test_copy_asset_to_another_account_preserves_config(
    setup_api_test_data, setup_accounts, setup_markets, setup_generic_asset_types, db
):
    """
    Copy a richly configured asset from one account to another and verify everything
    is preserved correctly.

    Source asset layout (Prosumer account):

    House  (EMS)
    ├── flex_context:
    │     - consumption-price  → sensor on the public epex asset (no account)
    │     - site-power-capacity → sensor on the House itself (kW capacity)
    ├── EV charger 1  (child)
    │     - flex_model: { "power-capacity": "7.4 kW", "soc-unit": "kWh" }
    │     - sensors: power (kW), energy (kWh)
    └── EV charger 2  (child)
          - flex_model: { "power-capacity": "7.4 kW", "soc-unit": "kWh" }
          - sensors: power (kW), energy (kWh)

    Assertions after copying House to the Supplier account:
    1. The copy lands in the Supplier account with the expected name.
    2. The copy is a top-level asset (no parent).
    3. flex_context is preserved verbatim (sensor IDs are unchanged).
    4. copy_asset performs a deep subtree copy: child assets are duplicated.
    5. Sensors on copied child assets are duplicated.
    """
    prosumer_account = setup_accounts["Prosumer"]
    supplier_account = setup_accounts["Supplier"]

    # The epex_da sensor lives on the public "epex" asset (account_id=None).
    price_sensor = setup_markets["epex_da"]
    assert price_sensor.generic_asset.account_id is None, "epex must be a public asset"

    asset_type = setup_generic_asset_types["battery"]
    charger_type = setup_generic_asset_types["wind"]

    # Build the source house asset.
    # Use integer IDs (not ORM object references) to avoid SQLAlchemy cascade
    # issues with potentially-detached session objects from earlier tests.
    house = GenericAsset(
        name="Test house for rich copy",
        generic_asset_type_id=asset_type.id,
        account_id=prosumer_account.id,
    )
    db.session.add(house)
    db.session.flush()  # obtain house.id before adding sensors

    # A kW sensor on the house itself, referenced as the site-power-capacity.
    site_capacity_sensor = Sensor(
        name="site capacity",
        generic_asset=house,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(site_capacity_sensor)
    db.session.flush()

    house.flex_context = {
        "consumption-price": {"sensor": price_sensor.id},
        "site-power-capacity": {"sensor": site_capacity_sensor.id},
    }

    # Two child assets, each with two sensors and a two-setting flex_model.
    for i in range(1, 3):
        charger = GenericAsset(
            name=f"EV charger {i}",
            generic_asset_type_id=charger_type.id,
            account_id=prosumer_account.id,
            parent_asset_id=house.id,
            flex_model={"power-capacity": "7.4 kW", "soc-unit": "kWh"},
        )
        db.session.add(charger)
        db.session.flush()
        for j, unit in enumerate(["kW", "kWh"], start=1):
            db.session.add(
                Sensor(
                    name=f"charger {i} sensor {j}",
                    generic_asset=charger,
                    event_resolution=timedelta(minutes=15),
                    unit=unit,
                )
            )
    db.session.flush()

    original_flex_context = house.flex_context.copy()

    # --- Act ---
    house_copy = copy_asset(house, account=supplier_account).asset

    # 1. Correct account and name.
    assert house_copy.account_id == supplier_account.id
    assert house_copy.name == f"{house.name} (Copy)"

    # 2. Top-level in the target account (no parent given → parent_asset_id = None).
    assert house_copy.parent_asset_id is None

    # 4. Direct sensors on the copied asset are duplicated.
    copied_house_sensors = db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id == house_copy.id)
    ).all()
    assert len(copied_house_sensors) == 1
    copied_site_capacity_sensor = copied_house_sensors[0]
    assert copied_site_capacity_sensor.name == site_capacity_sensor.name
    assert copied_site_capacity_sensor.unit == site_capacity_sensor.unit
    assert (
        copied_site_capacity_sensor.event_resolution
        == site_capacity_sensor.event_resolution
    )

    # 3. flex_context: the internal sensor reference (site-power-capacity) is
    #    updated to the new copied sensor ID; the external reference
    #    (consumption-price on the public epex asset) is preserved as-is.
    assert (
        house_copy.flex_context["consumption-price"]
        == original_flex_context["consumption-price"]
    ), "External sensor reference must be unchanged"
    assert house_copy.flex_context["site-power-capacity"] == {
        "sensor": copied_site_capacity_sensor.id
    }, "Internal sensor reference must point to the new copied sensor"
    assert (
        house_copy.flex_context["site-power-capacity"]["sensor"]
        != site_capacity_sensor.id
    ), "Internal sensor reference must not point to the original sensor"

    # 5. Deep copy for hierarchy: original child assets are duplicated.
    children_of_copy = db.session.scalars(
        select(GenericAsset).filter_by(parent_asset_id=house_copy.id)
    ).all()
    assert len(children_of_copy) == 2
    assert sorted(child.name for child in children_of_copy) == [
        "EV charger 1",
        "EV charger 2",
    ]

    # 6. Sensors on copied child assets are also duplicated.
    copied_child_ids = [child.id for child in children_of_copy]
    copied_child_sensors = db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id.in_(copied_child_ids))
    ).all()
    assert len(copied_child_sensors) == 4


def test_copy_asset_replaces_sensor_refs_in_config(
    setup_api_test_data, setup_accounts, setup_markets, setup_generic_asset_types, db
):
    """
    When copying an asset, sensor references inside flex_context, flex_model and
    sensors_to_show must be updated to point to the newly copied sensors.

    Sensor references that belong to PUBLIC assets (account_id=None, e.g. a public
    price sensor) must be left unchanged.

    Sensor references that belong to PRIVATE assets not in the copied subtree must
    be removed from the config.

    Asset layout:

    Battery  (EMS, Prosumer account)
    ├── sensor_internal  – belongs to Battery, referenced in flex_context
    ├── flex_context:
    │     "consumption-capacity": {"sensor": <sensor_internal.id>}   ← internal (copied)
    │     "production-price":     {"sensor": <price_sensor.id>}      ← external public
    │     "private-external":     {"sensor": <private_ext_sensor.id>}← external private → removed
    ├── flex_model:
    │     "soc-min": "700.0 kWh"                                     ← no sensor
    │     "consumption-capacity": {"sensor": <sensor_internal.id>}   ← internal (copied)
    ├── sensors_to_show:
    │     [{"title": "Chart", "plots": [
    │         {"sensor": <sensor_internal.id>},                       ← internal (copied)
    │         {"sensors": [<sensor_internal.id>, <price_sensor.id>,   ← mixed: internal/public/private
    │                      <private_ext_sensor.id>]}
    │     ]}]

    After copying:
    - References to sensor_internal        → replaced with new copied sensor's ID
    - References to price_sensor (public)  → unchanged
    - References to private_ext_sensor     → removed entirely
    """
    prosumer_account = setup_accounts["Prosumer"]
    supplier_account = setup_accounts["Supplier"]
    price_sensor = setup_markets["epex_da"]
    assert price_sensor.generic_asset.account_id is None, "epex must be a public asset"

    asset_type = setup_generic_asset_types["battery"]

    # A private sensor on a different account's asset (Supplier), NOT in the copy subtree.
    # Use integer IDs (not ORM object references) to avoid SQLAlchemy cascade
    # issues with potentially-detached session objects from earlier tests.
    supplier_asset = GenericAsset(
        name="Supplier asset for private sensor ref test",
        generic_asset_type_id=asset_type.id,
        account_id=supplier_account.id,
    )
    db.session.add(supplier_asset)
    db.session.flush()
    private_ext_sensor = Sensor(
        name="private external sensor",
        generic_asset=supplier_asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(private_ext_sensor)
    db.session.flush()

    battery = GenericAsset(
        name="Battery for sensor ref test",
        generic_asset_type_id=asset_type.id,
        account_id=prosumer_account.id,
    )
    db.session.add(battery)
    db.session.flush()

    sensor_internal = Sensor(
        name="internal sensor",
        generic_asset=battery,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(sensor_internal)
    db.session.flush()

    battery.flex_context = {
        "consumption-capacity": {"sensor": sensor_internal.id},
        "production-price": {"sensor": price_sensor.id},
        "private-external": {"sensor": private_ext_sensor.id},
    }
    battery.flex_model = {
        "soc-min": "700.0 kWh",
        "consumption-capacity": {"sensor": sensor_internal.id},
    }
    battery.sensors_to_show = [
        {
            "title": "Chart",
            "plots": [
                {"sensor": sensor_internal.id},
                {
                    "sensors": [
                        sensor_internal.id,
                        price_sensor.id,
                        private_ext_sensor.id,
                    ]
                },
            ],
        }
    ]
    db.session.flush()

    # --- Act ---
    battery_copy = copy_asset(battery, account=prosumer_account).asset

    # Locate the new copied sensor.
    copied_sensors = db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id == battery_copy.id)
    ).all()
    assert len(copied_sensors) == 1
    new_sensor = copied_sensors[0]
    assert new_sensor.id != sensor_internal.id

    # flex_context: internal replaced, public external preserved, private external removed.
    assert battery_copy.flex_context["consumption-capacity"] == {
        "sensor": new_sensor.id
    }
    assert battery_copy.flex_context["production-price"] == {"sensor": price_sensor.id}
    assert "private-external" not in battery_copy.flex_context

    # flex_model: internal replaced, plain string preserved.
    assert battery_copy.flex_model["consumption-capacity"] == {"sensor": new_sensor.id}
    assert battery_copy.flex_model["soc-min"] == "700.0 kWh"

    # sensors_to_show: single-sensor plot with private external is removed from plots;
    # multi-sensor list has private external ID filtered out.
    chart = battery_copy.sensors_to_show[0]
    assert chart["plots"][0] == {"sensor": new_sensor.id}
    assert chart["plots"][1] == {"sensors": [new_sensor.id, price_sensor.id]}

    # Original asset config must not be mutated.
    assert battery.flex_context["consumption-capacity"] == {
        "sensor": sensor_internal.id
    }
    assert battery.flex_model["consumption-capacity"] == {"sensor": sensor_internal.id}


def test_copy_asset_drops_private_sensor_refs_in_every_shape(
    setup_api_test_data, setup_accounts, setup_markets, setup_generic_asset_types, db
):
    """References to private sensors outside the copy are dropped also when given as strings or under legacy keys."""
    prosumer_account = setup_accounts["Prosumer"]
    supplier_account = setup_accounts["Supplier"]
    price_sensor = setup_markets["epex_da"]
    asset_type = setup_generic_asset_types["battery"]
    supplier_asset = GenericAsset(
        name="Supplier asset for sensor ref shapes",
        generic_asset_type_id=asset_type.id,
        account_id=supplier_account.id,
    )
    battery = GenericAsset(
        name="Battery for sensor ref shapes",
        generic_asset_type_id=asset_type.id,
        account_id=prosumer_account.id,
    )
    db.session.add_all([supplier_asset, battery])
    db.session.flush()
    private_ext_sensor = Sensor(
        name="private external sensor",
        generic_asset=supplier_asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    sensor_internal = Sensor(
        name="internal sensor",
        generic_asset=battery,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add_all([private_ext_sensor, sensor_internal])
    db.session.flush()
    battery.flex_context = {
        "site-power-capacity": {"sensor": str(private_ext_sensor.id)},
        "consumption-price-sensor": private_ext_sensor.id,
        "production-price-sensor": str(price_sensor.id),
        "inflexible-device-sensors": [
            str(private_ext_sensor.id),
            str(sensor_internal.id),
        ],
        "site-consumption-capacity": {"sensor": str(sensor_internal.id)},
    }
    db.session.flush()

    battery_copy = copy_asset(battery, account=prosumer_account).asset
    new_sensor = db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id == battery_copy.id)
    ).one()

    assert battery_copy.flex_context == {
        "production-price-sensor": price_sensor.id,
        "inflexible-device-sensors": [new_sensor.id],
        "site-consumption-capacity": {"sensor": new_sensor.id},
    }


@pytest.mark.parametrize("groups_copied, groups_outside", [(1, 1), (0, 2)])
def test_copy_asset_drops_private_sensor_refs_in_lists(
    setup_api_test_data,
    setup_accounts,
    setup_generic_asset_types,
    db,
    groups_copied,
    groups_outside,
):
    """List entries that refer to private sensors outside the copy are dropped, such as when copying one device of a site whose phases are groups."""
    prosumer_account = setup_accounts["Prosumer"]
    asset_type = setup_generic_asset_types["battery"]
    name = f"for sensor refs in lists ({groups_copied} copied)"
    site, charger = (
        GenericAsset(
            name=f"{kind} {name}",
            generic_asset_type_id=asset_type.id,
            account_id=prosumer_account.id,
        )
        for kind in ("Site", "Charger")
    )
    charger.parent_asset = site
    db.session.add_all([site, charger])
    db.session.flush()
    groups = [
        Sensor(
            name=f"group {i}",
            generic_asset=charger if i < groups_copied else site,
            event_resolution=timedelta(minutes=15),
            unit="kW",
        )
        for i in range(groups_copied + groups_outside)
    ]
    db.session.add_all(groups)
    db.session.flush()
    charger.flex_model = {
        "power-capacity": "11 kW",
        "group": [{"sensor": group.id, "share": "1/2"} for group in groups],
    }
    charger.flex_context = {"inflexible-consumption": [{"sensor": groups[-1].id}]}
    db.session.flush()

    # Copied out of its site: within the site, the charger would keep its groups.
    charger_copy = copy_asset(charger, account=prosumer_account).asset

    new_groups = [
        {"sensor": sensor.id, "share": "1/2"} for sensor in charger_copy.sensors
    ]
    assert len(new_groups) == groups_copied
    # Without any group left, the field is removed, as an empty list is refused.
    assert charger_copy.flex_model == {
        "power-capacity": "11 kW",
        **({"group": new_groups} if new_groups else {}),
    }
    assert charger_copy.flex_context == {"inflexible-consumption": []}


@pytest.fixture
def site_with_groups_by_asset(
    setup_api_test_data, setup_accounts, setup_generic_asset_types, db, request
) -> GenericAsset:
    """A site with two feeders as groups (given by asset), a battery on one of them and a charger on both, and a commitment on a feeder."""
    account = setup_accounts["Prosumer"]
    asset_type = setup_generic_asset_types["battery"]

    def add_asset(name: str, parent: GenericAsset | None = None) -> GenericAsset:
        asset = GenericAsset(
            name=name,
            # Use ids: the shared account and type may be detached, and adding them can clash with assets in this session.
            generic_asset_type_id=asset_type.id,
            account_id=account.id,
            parent_asset=parent,
        )
        db.session.add(asset)
        db.session.flush()
        return asset

    site = add_asset(f"Site for {request.node.name}")
    feeders = [add_asset(f"feeder {i}", site) for i in (1, 2)]
    battery, charger = add_asset("battery", site), add_asset("charger", site)
    for device in (battery, charger):
        db.session.add(
            Sensor(
                name="power",
                generic_asset=device,
                event_resolution=timedelta(hours=1),
                unit="kW",
            )
        )
    for feeder in feeders:
        feeder.flex_model = {"power-capacity": "3 kW"}
    battery.flex_model = {
        "power-capacity": "10 kW",
        "group": {"asset": feeders[0].id},
    }
    charger.flex_model = {
        "power-capacity": "10 kW",
        "group": [{"asset": feeder.id, "share": "1/2"} for feeder in feeders],
    }
    site.flex_context = {
        "consumption-price": "100 EUR/MWh",
        "production-price": "100 EUR/MWh",
        "site-power-capacity": "100 kW",
        "commitments": [
            {
                "name": "feeder limit",
                "baseline": "2 kW",
                "up-price": "1 EUR/kW",
                "group": {"asset": feeders[0].id},
            }
        ],
    }
    db.session.flush()
    return site


def test_copy_site_with_groups_by_asset(site_with_groups_by_asset, db):
    """The devices and commitments of a copied site refer to the copied groups, so that the copy can be scheduled."""
    site = site_with_groups_by_asset
    feeder_ids = [a.id for a in site.child_assets if a.name.startswith("feeder")]

    site_copy = copy_asset(site).asset

    copies = {asset.name: asset for asset in site_copy.child_assets}
    new_feeder_ids = [copies["feeder 1"].id, copies["feeder 2"].id]
    assert not set(new_feeder_ids) & set(feeder_ids)
    assert copies["battery"].flex_model["group"] == {"asset": new_feeder_ids[0]}
    assert copies["charger"].flex_model["group"] == [
        {"asset": feeder_id, "share": "1/2"} for feeder_id in new_feeder_ids
    ]
    (commitment,) = site_copy.flex_context["commitments"]
    assert commitment["group"] == {"asset": new_feeder_ids[0]}

    # The original is left as it was.
    originals = {asset.name: asset for asset in site.child_assets}
    assert originals["battery"].flex_model["group"] == {"asset": feeder_ids[0]}

    # Schedule the copy, with needs that the 3 kW of each feeder only just allows.
    start = pd.Timestamp("2026-01-15T00:00+01:00")
    end = start + timedelta(hours=4)
    sensors = {name: copies[name].sensors[0] for name in ("battery", "charger")}
    needs = {"battery": "4 kWh", "charger": "16 kWh"}
    results = StorageScheduler(
        asset_or_sensor=site_copy,
        start=start,
        end=end,
        resolution=timedelta(hours=1),
        belief_time=start,
        flex_model=[
            {
                "sensor": sensors[name].id,
                "soc-at-start": "0 kWh",
                "soc-min": "0 kWh",
                "soc-max": "20 kWh",
                "soc-targets": [{"datetime": end.isoformat(), "value": need}],
                "production-capacity": "0 kW",
                "roundtrip-efficiency": "100%",
            }
            for name, need in needs.items()
        ],
        flex_context={},
        return_multiple=True,
    ).compute()
    schedules = {
        result["sensor"].id: result["data"]
        for result in results
        if result["name"] == "storage_schedule"
    }
    battery, charger = (schedules[sensors[name].id] for name in needs)
    assert battery.sum() == pytest.approx(4)
    assert charger.sum() == pytest.approx(16)
    assert (battery + charger / 2).max() <= 3 + 1e-6


@pytest.mark.parametrize("public_feeder", [False, True])
def test_copy_device_drops_private_groups_by_asset(
    site_with_groups_by_asset, db, public_feeder
):
    """A device copied out of its site leaves the groups on private assets, and keeps those on public ones."""
    site = site_with_groups_by_asset
    originals = {asset.name: asset for asset in site.child_assets}
    if public_feeder:
        originals["feeder 2"].account_id = None
    charger = originals["charger"]
    commitments = [
        {
            "name": name,
            "baseline": "2 kW",
            "up-price": "1 EUR/kW",
            "group": group,
        }
        for name, group in (
            ("by private sensor", {"sensor": originals["battery"].sensors[0].id}),
            ("by asset 1", {"asset": originals["feeder 1"].id}),
            ("by asset 2", {"asset": originals["feeder 2"].id}),
        )
    ]
    charger.flex_context = {"commitments": commitments}
    db.session.flush()

    charger_copy = copy_asset(charger, account=site.owner).asset
    battery_copy = copy_asset(originals["battery"], account=site.owner).asset

    assert battery_copy.flex_model == {"power-capacity": "10 kW"}
    if public_feeder:
        assert charger_copy.flex_model["group"] == [
            {"asset": originals["feeder 2"].id, "share": "1/2"}
        ]
    else:
        assert charger_copy.flex_model == {"power-capacity": "10 kW"}
    # A commitment on a dropped group is dropped, too: without its group, it would apply to every device.
    assert charger_copy.flex_context == {
        "commitments": commitments[2:] if public_feeder else []
    }


def _site_limits_shown(asset: GenericAsset) -> list[tuple[int, float]]:
    """The asset and value of each fixed limit in the graphs of the given asset."""
    return [
        (sensor.generic_asset.id, sensor.get_attribute("graph_value"))
        for entry in asset.validate_sensors_to_show()
        for plot in entry["plots"]
        for sensor in plot["sensors"]
        if sensor.id < 0
    ]


@pytest.mark.parametrize("to_account", [None, "Supplier"])
def test_copy_site_with_limits_in_graphs(
    site_with_groups_by_asset, setup_accounts, db, to_account
):
    """The graphs of a copied site show the limits of the copy, also in another account, and follow changes to them."""
    site = site_with_groups_by_asset
    battery = next(a for a in site.child_assets if a.name == "battery")
    site.sensors_to_show = [
        {
            "title": "Power",
            "plots": [
                {"sensor": battery.sensors[0].id},
                {"asset": site.id, "flex-context": "site-power-capacity"},
                {"asset": battery.id, "flex-model": "power-capacity"},
            ],
        }
    ]
    db.session.flush()
    original_graphs = deepcopy(site.sensors_to_show)

    account = setup_accounts[to_account] if to_account else None
    site_copy = copy_asset(site, account=account).asset

    battery_copy = next(a for a in site_copy.child_assets if a.name == "battery")
    assert site_copy.sensors_to_show == [
        {
            "title": "Power",
            "plots": [
                {"sensor": battery_copy.sensors[0].id},
                {"asset": site_copy.id, "flex-context": "site-power-capacity"},
                {"asset": battery_copy.id, "flex-model": "power-capacity"},
            ],
        }
    ]
    assert site.sensors_to_show == original_graphs
    assert _site_limits_shown(site_copy) == [(site_copy.id, 100), (battery_copy.id, 10)]

    site_copy.flex_context["site-power-capacity"] = "50 kW"
    db.session.flush()
    assert _site_limits_shown(site_copy) == [(site_copy.id, 50), (battery_copy.id, 10)]
    assert _site_limits_shown(site) == [(site.id, 100), (battery.id, 10)]


@pytest.mark.parametrize(
    "to_account, public_site, kept",
    [
        (None, False, True),  # within its site
        ("Prosumer", False, False),  # to the top level of the same account
        ("Supplier", False, False),
        ("Supplier", True, True),
    ],
)
def test_copy_device_with_site_limit_in_graph(
    site_with_groups_by_asset, setup_accounts, db, to_account, public_site, kept
):
    """The graph of a copied device keeps the limit of its site, if the copy is part of that site or the site is public."""
    site = site_with_groups_by_asset
    battery = next(a for a in site.child_assets if a.name == "battery")
    if public_site:
        site.account_id = None
    site_limit = {"asset": site.id, "flex-context": "site-power-capacity"}
    battery.sensors_to_show = [
        {
            "title": "Power",
            "plots": [
                site_limit,
                {"asset": battery.id, "flex-model": "power-capacity"},
            ],
        }
    ]
    db.session.flush()

    account = setup_accounts[to_account] if to_account else None
    battery_copy = copy_asset(battery, account=account).asset

    own_limit = {"asset": battery_copy.id, "flex-model": "power-capacity"}
    assert battery_copy.sensors_to_show == [
        {"title": "Power", "plots": [site_limit, own_limit] if kept else [own_limit]}
    ]


@pytest.mark.parametrize("by_sensor", [False, True])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_in_site_keeps_groups(
    client, site_with_groups_by_asset, requesting_user, db, by_sensor
):
    """A device copied within its site stays in its groups, so that their limits hold for the copy, too."""
    site = site_with_groups_by_asset
    originals = {asset.name: asset for asset in site.child_assets}
    battery, feeder = originals["battery"], originals["feeder 1"]
    if by_sensor:
        feeder_power = Sensor(
            name="power",
            generic_asset=feeder,
            event_resolution=timedelta(hours=1),
            unit="kW",
        )
        db.session.add(feeder_power)
        db.session.flush()
        group = {"sensor": feeder_power.id}
    else:
        group = {"asset": feeder.id}
    # Only the group is kept: other references to the original's sensors are still dropped.
    battery.flex_model = {
        "power-capacity": "10 kW",
        "group": group,
        "consumption": {"sensor": battery.sensors[0].id},
        "soc-minima": {"sensor": originals["charger"].sensors[0].id},
    }
    db.session.flush()

    for query, parent in (({}, site), ({"parent": feeder.id}, feeder)):
        response = client.post(url_for("AssetAPI:copy_assets", id=battery.id, **query))
        assert response.status_code == 201, response.json
        battery_copy = db.session.get(GenericAsset, response.json["asset"])
        assert battery_copy.parent_asset_id == parent.id
        assert battery_copy.flex_model == {
            "power-capacity": "10 kW",
            "group": group,
            "consumption": {"sensor": battery_copy.sensors[0].id},
        }


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_checks_copied_output_sensors(
    client, setup_api_test_data, setup_accounts, setup_markets, requesting_user, db
):
    """A copied flex-context may only record on a sensor outside the copy if the copying user may record data on it.

    Here an admin let the asset record on a public sensor, which an account-admin may not do (E2).
    """
    prosumer_account = setup_accounts["Prosumer"]
    public_sensor = setup_markets["epex_da"]
    source_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    own_sensor = Sensor(
        name="copied output",
        generic_asset=source_asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(own_sensor)
    db.session.flush()
    number_of_assets = len(db.session.scalars(select(GenericAsset.id)).all())

    source_asset.flex_context = {"aggregate-power": {"sensor": public_sensor.id}}
    db.session.flush()
    response = client.post(url_for("AssetAPI:copy_assets", id=source_asset.id))
    assert response.status_code == 403, response.json
    assert len(db.session.scalars(select(GenericAsset.id)).all()) == number_of_assets

    # Recording on a sensor that is copied along is fine.
    source_asset.flex_context = {"aggregate-power": {"sensor": own_sensor.id}}
    db.session.flush()
    response = client.post(url_for("AssetAPI:copy_assets", id=source_asset.id))
    assert response.status_code == 201, response.json
    copied_asset = db.session.get(GenericAsset, response.json["asset"])
    copied_output = db.session.scalars(
        select(Sensor).filter_by(generic_asset_id=copied_asset.id, name="copied output")
    ).one()
    assert copied_asset.flex_context == {
        "aggregate-power": {"sensor": copied_output.id}
    }


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_copies_direct_sensors(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """Copying an asset through the API should also duplicate its direct sensors."""
    prosumer_account = setup_accounts["Prosumer"]
    source_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert source_asset is not None

    source_sensor = Sensor(
        name="copy-api-source-sensor",
        generic_asset=source_asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    db.session.add(source_sensor)
    db.session.flush()

    response = client.post(url_for("AssetAPI:copy_assets", id=source_asset.id))
    assert response.status_code == 201

    copied_asset_id = response.json["asset"]
    copied_asset = db.session.get(GenericAsset, copied_asset_id)
    assert copied_asset is not None
    copied_sensor = db.session.scalars(
        select(Sensor).filter(
            Sensor.generic_asset_id == copied_asset_id,
            Sensor.name == source_sensor.name,
        )
    ).first()

    assert copied_sensor is not None
    assert copied_sensor.unit == source_sensor.unit
    assert copied_sensor.event_resolution == source_sensor.event_resolution

    check_audit_log_event(
        db=db,
        event=(
            f"Copied asset '{source_asset.name}': {source_asset.id} "
            f"to '{copied_asset.name}': {copied_asset.id}"
        ),
        user=requesting_user,
        asset=copied_asset,
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_copy_asset_api_refuses_a_target_account_the_user_cannot_edit(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """A member may copy under their own parent asset, but not into another account by naming it next to that parent."""
    prosumer_account = setup_accounts["Prosumer"]
    supplier_account = setup_accounts["Supplier"]
    source_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    own_parent = GenericAsset(
        name="copy-target-own-parent",
        generic_asset_type_id=source_asset.generic_asset_type_id,
        account_id=prosumer_account.id,
    )
    db.session.add(own_parent)
    db.session.flush()
    assets_in_supplier_account = db.session.scalars(
        select(GenericAsset.id).filter_by(account_id=supplier_account.id)
    ).all()

    response = client.post(
        url_for(
            "AssetAPI:copy_assets",
            id=source_asset.id,
            account=supplier_account.id,
            parent=own_parent.id,
        )
    )
    assert response.status_code == 403, response.json
    assert (
        db.session.scalars(
            select(GenericAsset.id).filter_by(account_id=supplier_account.id)
        ).all()
        == assets_in_supplier_account
    )

    # Naming the parent's own account is still fine.
    response = client.post(
        url_for(
            "AssetAPI:copy_assets",
            id=source_asset.id,
            account=prosumer_account.id,
            parent=own_parent.id,
        )
    )
    assert response.status_code == 201, response.json
    copied_asset = db.session.get(GenericAsset, response.json["asset"])
    assert copied_asset.account_id == prosumer_account.id
    assert copied_asset.parent_asset_id == own_parent.id


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_copy_asset_api_checks_the_source_account_for_a_sibling_copy(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """Without account or parent, the copy lands in the source's account, which may differ from its parent's.

    Here a public asset sits under the member's own asset: copying it would create a public asset,
    which only admins may do, so the parent's permission is not enough.
    """
    prosumer_account = setup_accounts["Prosumer"]
    own_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    own_parent = GenericAsset(
        name="sibling-copy-own-parent",
        generic_asset_type_id=own_asset.generic_asset_type_id,
        account_id=prosumer_account.id,
    )
    db.session.add(own_parent)
    db.session.flush()
    public_child = GenericAsset(
        name="sibling-copy-public-child",
        generic_asset_type_id=own_asset.generic_asset_type_id,
        account_id=None,
        parent_asset_id=own_parent.id,
    )
    own_child = GenericAsset(
        name="sibling-copy-own-child",
        generic_asset_type_id=own_asset.generic_asset_type_id,
        account_id=prosumer_account.id,
        parent_asset_id=own_parent.id,
    )
    db.session.add_all([public_child, own_child])
    db.session.flush()
    public_assets = db.session.scalars(
        select(GenericAsset.id).filter(GenericAsset.account_id.is_(None))
    ).all()

    response = client.post(url_for("AssetAPI:copy_assets", id=public_child.id))
    assert response.status_code == 403, response.json
    assert (
        db.session.scalars(
            select(GenericAsset.id).filter(GenericAsset.account_id.is_(None))
        ).all()
        == public_assets
    )

    # A sibling copy within the parent's own account is still fine.
    response = client.post(url_for("AssetAPI:copy_assets", id=own_child.id))
    assert response.status_code == 201, response.json
    copied_asset = db.session.get(GenericAsset, response.json["asset"])
    assert copied_asset.account_id == prosumer_account.id
    assert copied_asset.parent_asset_id == own_parent.id


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_rejects_copy_to_self(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """Copying an asset into itself should be rejected with 422."""
    prosumer_account = setup_accounts["Prosumer"]
    source_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert source_asset is not None

    response = client.post(
        url_for("AssetAPI:copy_assets", id=source_asset.id, parent=source_asset.id)
    )

    assert response.status_code == 422
    assert (
        "cannot copy an asset to itself or any of its descendants"
        in response.json["message"]["json"]
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_rejects_copy_to_descendant(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """Copying an asset into one of its descendants should be rejected with 422."""
    prosumer_account = setup_accounts["Prosumer"]
    source_asset = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert source_asset is not None

    child_asset = GenericAsset(
        name="copy-descendant-target",
        generic_asset_type_id=source_asset.generic_asset_type_id,
        account_id=source_asset.account_id,
        parent_asset_id=source_asset.id,
    )
    db.session.add(child_asset)
    db.session.flush()

    response = client.post(
        url_for("AssetAPI:copy_assets", id=source_asset.id, parent=child_asset.id)
    )

    assert response.status_code == 422
    assert (
        "cannot copy an asset to itself or any of its descendants"
        in response.json["message"]["json"]
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_regular_user_cannot_create_public_asset(
    client, setup_api_test_data, setup_accounts, setup_markets, requesting_user
):
    """A plain account member must not be able to create a public asset (account_id=None).

    Only site admins may create assets without an owning account. Omitting account_id
    from the request body must be treated the same as sending account_id=null.
    """
    epex_asset = setup_markets["epex_da"].generic_asset
    assert epex_asset.account_id is None, "epex must be a public asset"

    post_data = {
        "name": "Unauthorized public asset",
        "latitude": 10.0,
        "longitude": 20.0,
        "generic_asset_type_id": epex_asset.generic_asset_type_id,
        # account_id deliberately omitted → public asset
    }
    response = client.post(url_for("AssetAPI:post"), json=post_data)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 403


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_regular_user_cannot_create_child_of_public_asset(
    client, setup_api_test_data, setup_accounts, setup_markets, requesting_user
):
    """A plain account member must not be able to create a child asset under a public
    (account-less) parent: the parent and child have different owners,
    and only admins may add assets under a public asset.
    """
    epex_asset = setup_markets["epex_da"].generic_asset
    assert epex_asset.account_id is None, "epex must be a public asset"

    prosumer_account = setup_accounts["Prosumer"]
    post_data = {
        "name": "Unauthorized child of public asset",
        "latitude": 10.0,
        "longitude": 20.0,
        "generic_asset_type_id": epex_asset.generic_asset_type_id,
        "account_id": prosumer_account.id,
        "parent_asset_id": epex_asset.id,
    }
    response = client.post(url_for("AssetAPI:post"), json=post_data)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 422
    assert (
        "belongs to another organisation"
        in response.json["message"]["json"]["parent_asset_id"][0]
    )


@pytest.mark.parametrize("with_parent", [False, True])
@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_create_client_asset(
    client, setup_api_test_data, setup_accounts, requesting_user, db, with_parent
):
    """A consultant can create both top-level and child assets for a client."""
    account = setup_accounts["ConsultancyClient"]
    parent = db.session.scalars(
        select(GenericAsset).filter_by(account_id=account.id)
    ).first()
    assert parent is not None
    post_data = get_asset_post_data()
    post_data.update(
        name="Consultant-created asset",
        account_id=account.id,
        parent_asset_id=parent.id if with_parent else None,
    )
    response = client.post(url_for("AssetAPI:post"), json=post_data)
    assert response.status_code == 201
    assert response.json["account_id"] == account.id
    assert response.json["parent_asset_id"] == post_data["parent_asset_id"]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_regular_user_can_create_child_asset(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """A plain (non-admin) account member can create a child asset under a parent
    asset that belongs to their own account.

    ``GenericAsset.create-children`` is open to every member of the owning
    account, so the check succeeds for any Prosumer account member.
    """
    prosumer_account = setup_accounts["Prosumer"]
    parent = db.session.scalars(
        select(GenericAsset).filter_by(
            account_id=prosumer_account.id,
            name="Test grid connected battery storage",
        )
    ).first()
    assert parent is not None, "Battery asset must exist in the Prosumer account"

    post_data = {
        "name": "Test child battery (auth-fix test 1)",
        "latitude": 30.1,
        "longitude": 100.42,
        "generic_asset_type_id": parent.generic_asset_type_id,
        "account_id": prosumer_account.id,
        "parent_asset_id": parent.id,
    }
    response = client.post(url_for("AssetAPI:post"), json=post_data)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 201


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_account_admin_cannot_create_child_under_cross_account_parent(
    client, setup_api_test_data, setup_accounts, requesting_user, db
):
    """An account-admin of the Prosumer account must not be able to create a child
    asset whose *parent* belongs to the Supplier account.

    A parent may be in another account only if the user may add assets under it,
    which the account-admin of another account may not, so the request is rejected.
    """
    turbine = db.session.scalars(
        select(GenericAsset).filter_by(name="Test wind turbine")
    ).first()
    assert turbine is not None, "Wind turbine asset must exist in the Supplier account"

    prosumer_account = setup_accounts["Prosumer"]

    # account_id is set to the user's own account – the schema requires non-site-admins
    # to only create assets for their own account, so this is the only valid value.
    # The parent belongs to a different account.
    post_data = {
        "name": "Cross-account child (auth-fix test 2)",
        "latitude": 30.1,
        "longitude": 100.42,
        "generic_asset_type_id": turbine.generic_asset_type_id,
        "account_id": prosumer_account.id,
        "parent_asset_id": turbine.id,
    }
    response = client.post(url_for("AssetAPI:post"), json=post_data)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 422
    assert (
        "belongs to another organisation"
        in response.json["message"]["json"]["parent_asset_id"][0]
    )


@pytest.fixture
def annotated_asset(db, setup_api_test_data, requesting_user):
    """A fresh asset with two sensors and annotations (an alert band, an instant label, and an account-wide label)."""
    import pandas as pd

    from flexmeasures.data.models.annotations import Annotation
    from flexmeasures.data.models.data_sources import DataSource
    from uuid import uuid4

    from flexmeasures.data.models.generic_assets import GenericAssetType

    asset_type = db.session.scalars(select(GenericAssetType).limit(1)).first()
    asset = GenericAsset(
        name=f"annotated asset {uuid4().hex[:8]}",
        generic_asset_type=asset_type,
        owner=requesting_user.account,
    )
    db.session.add(asset)
    sensor_1 = Sensor(
        name="power",
        generic_asset=asset,
        unit="MW",
        event_resolution=timedelta(minutes=15),
    )
    sensor_2 = Sensor(
        name="price",
        generic_asset=asset,
        unit="EUR/MWh",
        event_resolution=timedelta(hours=1),
    )
    db.session.add_all([sensor_1, sensor_2])
    db.session.flush()
    asset.sensors_to_show = [sensor_1.id, sensor_2.id]
    source = db.session.scalars(select(DataSource).limit(1)).first()
    asset.annotations.append(
        Annotation(
            content="Projected breach of site capacity",
            start=pd.Timestamp("2025-05-02 00:00+02"),
            end=pd.Timestamp("2025-05-02 06:00+02"),
            source=source,
            type="alert",
        )
    )
    asset.annotations.append(
        Annotation(
            content="DSO request received",
            start=pd.Timestamp("2025-05-03 12:00+02"),
            end=pd.Timestamp("2025-05-03 12:00+02"),
            source=source,
            type="label",
        )
    )
    asset.owner.annotations.append(
        Annotation(
            content="Account-wide notice",
            start=pd.Timestamp("2025-05-04 00:00+02"),
            end=pd.Timestamp("2025-05-05 00:00+02"),
            source=source,
            type="label",
        )
    )
    db.session.flush()
    return asset


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_asset_chart_annotations(client, annotated_asset, requesting_user):
    """Asset and account annotations are returned by GET /assets/<id>/chart_annotations."""
    response = client.get(
        url_for("AssetAPI:get_chart_annotations", id=annotated_asset.id),
        query_string={
            "event_starts_after": "2025-05-01T00:00:00+02:00",
            "event_ends_before": "2025-05-06T00:00:00+02:00",
        },
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    records = json.loads(response.get_data(as_text=True))
    contents = [content for record in records for content in record["content"]]
    assert "Projected breach of site capacity" in contents
    assert "DSO request received" in contents
    assert "Account-wide notice" in contents
    for record in records:
        for key in ("start", "end", "content", "source", "type"):
            assert key in record


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
@pytest.mark.parametrize("prior_query_key", ["prior", "beliefs_before"])
def test_get_asset_chart_annotations_belief_time(
    client, db, annotated_asset, requesting_user, prior_query_key
):
    """GET /assets/<id>/chart_annotations excludes annotations recorded after the given prior cutoff.

    An annotation without a belief_time is still returned. Parametrized over both
    the canonical `prior` query key and its legacy `beliefs_before` alias, which
    must keep working for older clients.
    """
    import pandas as pd

    from flexmeasures.data.models.annotations import Annotation
    from flexmeasures.data.models.data_sources import DataSource

    late_content = f"Breach alert recorded after the fact ({prior_query_key})"
    source = db.session.scalars(select(DataSource).limit(1)).first()
    annotated_asset.annotations.append(
        Annotation(
            content=late_content,
            start=pd.Timestamp("2025-05-02 12:00+02"),
            end=pd.Timestamp("2025-05-02 18:00+02"),
            source=source,
            type="alert",
            belief_time=pd.Timestamp("2025-05-10 00:00+02"),
        )
    )
    db.session.flush()

    response = client.get(
        url_for("AssetAPI:get_chart_annotations", id=annotated_asset.id),
        query_string={
            "event_starts_after": "2025-05-01T00:00:00+02:00",
            "event_ends_before": "2025-05-06T00:00:00+02:00",
            prior_query_key: "2025-05-03T00:00:00+02:00",
        },
    )
    assert response.status_code == 200
    records = json.loads(response.get_data(as_text=True))
    contents = [content for record in records for content in record["content"]]
    # Recorded after the prior cutoff, so excluded.
    assert late_content not in contents
    # No belief_time, so still included regardless of the prior cutoff.
    assert "Projected breach of site capacity" in contents


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_asset_chart_with_annotation_layers(
    client, annotated_asset, requesting_user
):
    """Chart specs for an asset include annotation layers in every subchart when requested."""
    response = client.get(
        url_for("AssetAPI:get_chart", id=annotated_asset.id),
        query_string={
            "include_asset_annotations": "true",
            "dataset_name": f"asset_{annotated_asset.id}",
        },
    )
    assert response.status_code == 200
    chart_specs = json.loads(response.get_data(as_text=True))
    annotations_dataset_name = f"asset_{annotated_asset.id}_annotations"
    subcharts = chart_specs["vconcat"]
    assert len(subcharts) > 0
    for row_index, subchart in enumerate(subcharts):
        annotation_layers = [
            layer
            for layer in subchart["layer"]
            if layer.get("data", {}).get("name") == annotations_dataset_name
        ]
        # band, rule, invisible hit area for pointing at the rule, marker and text layers
        assert [layer["name"] for layer in annotation_layers] == [
            f"annotation_band_{row_index}",
            f"annotation_rule_{row_index}",
            f"annotation_rule_hit_{row_index}",
            f"annotation_marker_{row_index}",
            f"annotation_text_{row_index}",
        ]
    # hover params are unique per subchart, so that hovering one subchart
    # does not darken the annotation bands in the other subcharts
    all_param_names = [
        param["name"]
        for subchart in subcharts
        for layer in subchart["layer"]
        for param in layer.get("params", [])
        if param["name"].startswith("annotation_")
    ]
    assert len(all_param_names) == len(set(all_param_names))


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_asset_chart_annotations_start_and_duration(
    client, db, annotated_asset, requesting_user
):
    """GET /assets/<id>/chart_annotations derives `end` from `start` + `duration` when `end` isn't given."""
    response = client.get(
        url_for("AssetAPI:get_chart_annotations", id=annotated_asset.id),
        query_string={
            "start": "2025-05-01T00:00:00+02:00",
            "duration": "P5D",
        },
    )
    assert response.status_code == 200
    records = json.loads(response.get_data(as_text=True))
    assert isinstance(records, list)


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_asset_chart_session_vars_with_canonical_params(
    client, db, annotated_asset, requesting_user
):
    """Regression test: GET /assets/<id>/chart persists the selected time range as
    session variables (for a consistent UX across UI page loads) even when the
    client uses the canonical `start`/`end` query params rather than the legacy
    `event_starts_after`/`event_ends_before` spelling.

    Session values must stay raw strings (not deserialized datetimes): downstream
    template rendering only normalizes URL encoding for `str` values.
    """
    with client.session_transaction() as sess:
        sess.pop("event_starts_after", None)
        sess.pop("event_ends_before", None)
    response = client.get(
        url_for("AssetAPI:get_chart", id=annotated_asset.id),
        query_string={
            "start": "2025-05-01T00:00:00+02:00",
            "end": "2025-05-02T00:00:00+02:00",
        },
    )
    assert response.status_code == 200
    with client.session_transaction() as sess:
        assert sess.get("event_starts_after") == "2025-05-01T00:00:00+02:00"
        assert sess.get("event_ends_before") == "2025-05-02T00:00:00+02:00"


def _asset_with_daily_kpi(
    db, requesting_user, setup_sources, days: int
) -> tuple[GenericAsset, datetime]:
    """Build an asset whose KPI sums a distinct value per day.

    The values differ per day, so that a window covering the wrong days totals differently,
    rather than merely covering the same number of days.
    """
    window_start = datetime(2022, 1, 1, tzinfo=utc)
    asset_type = (
        db.session.query(GenericAssetType).filter_by(name="battery").one_or_none()
    )
    if asset_type is None:
        asset_type = GenericAssetType(name="battery")
        db.session.add(asset_type)
        db.session.flush()
    asset = GenericAsset(
        name=f"kpi window asset ({days} days)",
        generic_asset_type=asset_type,
        account_id=requesting_user.account_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name=f"kpi window sensor ({days} days)",
        generic_asset=asset,
        event_resolution="P1D",
        unit="MWh",
    )
    db.session.add(sensor)
    db.session.flush()
    source = list(setup_sources.values())[0]
    db.session.bulk_insert_mappings(
        TimedBelief,
        [
            dict(
                event_start=window_start + timedelta(days=day),
                belief_horizon=timedelta(0),
                event_value=float(day + 1),
                sensor_id=sensor.id,
                source_id=source.id,
                cumulative_probability=0.5,
            )
            for day in range(days)
        ],
    )
    asset.sensors_to_show_as_kpis = [
        {"title": "Total", "sensor": sensor.id, "function": "sum"}
    ]
    db.session.flush()
    return asset, window_start


def _kpi_total(client, asset: GenericAsset, start: str, end: str) -> float:
    """Ask the KPI endpoint for one window and return its single value."""
    response = client.get(
        url_for("AssetAPI:get_kpis", id=asset.id),
        query_string={"start": start, "end": end},
    )
    assert response.status_code == 200, response.json
    kpis = response.json["data"]
    assert len(kpis) == 1, f"expected exactly one KPI, got {kpis}"
    return kpis[0]["downsample_value"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_window_end_is_exclusive(
    db, client, setup_api_test_data, setup_sources, requesting_user
):
    """The KPI window ends before `end`, as the chart's own window does.

    The asset page derives the KPI window from the chart's,
    so the two have to agree on whether the end is part of the window.
    """
    asset, window_start = _asset_with_daily_kpi(
        db, requesting_user, setup_sources, days=5
    )

    # Days one to five carry the values 1 to 5, so the first three total six.
    # Treating the end as inclusive would add the fourth day and total ten.
    total = _kpi_total(
        client,
        asset,
        window_start.isoformat(),
        (window_start + timedelta(days=3)).isoformat(),
    )
    assert total == pytest.approx(
        6.0
    ), "the window must end before its end date, not on it"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_window_honours_the_offset_it_is_given(
    db, client, setup_api_test_data, setup_sources, requesting_user
):
    """A window written with a UTC offset names the instants that offset implies.

    The asset page sends its window as local clock times carrying an offset,
    so the endpoint has to read the offset rather than the clock time alone.
    """
    asset, _ = _asset_with_daily_kpi(db, requesting_user, setup_sources, days=6)

    # Midnight UTC on the first, written as one o'clock in +01:00.
    # These are the first three days, worth 1 + 2 + 3.
    total = _kpi_total(
        client, asset, "2022-01-01T01:00:00+01:00", "2022-01-04T01:00:00+01:00"
    )
    assert total == pytest.approx(
        6.0
    ), "the offset must be read, not just the clock time"

    # The same clock times read as UTC name instants an hour later,
    # which drops the first day and picks up the fourth: 2 + 3 + 4.
    shifted = _kpi_total(
        client, asset, "2022-01-01T01:00:00+00:00", "2022-01-04T01:00:00+00:00"
    )
    assert shifted == pytest.approx(
        9.0
    ), "an hour later is a different set of days, so the two windows must not agree"
    assert total != shifted, "the assertion above only means something if these differ"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_counts_an_event_once_when_two_sources_report_it(
    db, client, setup_api_test_data, setup_sources, requesting_user
):
    """Two sources reporting one event are two claims about it, not two contributions to it.

    Summing them produced a number no source ever reported, and that no point on the chart showed.
    The KPI now reduces one value per event, and these two sources are of the same version,
    so the one that believed the event more recently is the one it counts.
    """
    asset_type = (
        db.session.query(GenericAssetType).filter_by(name="battery").one_or_none()
    )
    asset = GenericAsset(
        name="kpi with two sources on one event",
        generic_asset_type=asset_type,
        account_id=requesting_user.account_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="kpi with two sources sensor",
        generic_asset=asset,
        event_resolution="P1D",
        unit="EUR",
    )
    db.session.add(sensor)
    db.session.flush()

    sources = list(setup_sources.values())
    reported, corrected = sources[0], sources[-1]
    assert reported.id != corrected.id, "this test needs two distinct sources"

    window_start = datetime(2030, 3, 15, tzinfo=utc)
    db.session.bulk_insert_mappings(
        TimedBelief,
        [
            # One event, claimed by two sources, the second more recently than the first.
            dict(
                event_start=window_start,
                belief_horizon=timedelta(days=2),
                event_value=100.0,
                sensor_id=sensor.id,
                source_id=reported.id,
                cumulative_probability=0.5,
            ),
            dict(
                event_start=window_start,
                belief_horizon=timedelta(days=1),
                event_value=80.0,
                sensor_id=sensor.id,
                source_id=corrected.id,
                cumulative_probability=0.5,
            ),
        ],
    )
    asset.sensors_to_show_as_kpis = [
        {"title": "Daily costs", "sensor": sensor.id, "function": "sum"}
    ]
    db.session.flush()

    total = _kpi_total(
        client,
        asset,
        window_start.isoformat(),
        (window_start + timedelta(days=1)).isoformat(),
    )
    assert total == pytest.approx(
        80.0
    ), "the more recent belief about the event, rather than 180.0, which neither source reported"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_prefers_the_latest_source_version_over_the_most_recent_belief(
    db, client, setup_api_test_data, requesting_user
):
    """A newer version of a source wins the event, even when an older version believed it more recently.

    Version comes first because it says which code produced the value,
    where the belief time only says when it was said.
    """
    from flexmeasures.data.models.data_sources import DataSource

    asset_type = (
        db.session.query(GenericAssetType).filter_by(name="battery").one_or_none()
    )
    asset = GenericAsset(
        name="kpi with two source versions",
        generic_asset_type=asset_type,
        account_id=requesting_user.account_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="kpi with two source versions sensor",
        generic_asset=asset,
        event_resolution="P1D",
        unit="EUR",
    )
    db.session.add(sensor)
    # Two versions of one reporter, which is what a release upgrade leaves behind.
    older_version = DataSource(
        name="Reporter", type="reporter", model="Rep", version="1"
    )
    newer_version = DataSource(
        name="Reporter", type="reporter", model="Rep", version="2"
    )
    db.session.add_all([older_version, newer_version])
    db.session.flush()

    window_start = datetime(2030, 4, 15, tzinfo=utc)
    db.session.bulk_insert_mappings(
        TimedBelief,
        [
            # The newer version spoke first, and the older version spoke later.
            dict(
                event_start=window_start,
                belief_horizon=timedelta(days=2),
                event_value=42.0,
                sensor_id=sensor.id,
                source_id=newer_version.id,
                cumulative_probability=0.5,
            ),
            dict(
                event_start=window_start,
                belief_horizon=timedelta(days=1),
                event_value=99.0,
                sensor_id=sensor.id,
                source_id=older_version.id,
                cumulative_probability=0.5,
            ),
        ],
    )
    asset.sensors_to_show_as_kpis = [
        {"title": "Daily costs", "sensor": sensor.id, "function": "sum"}
    ]
    db.session.flush()

    total = _kpi_total(
        client,
        asset,
        window_start.isoformat(),
        (window_start + timedelta(days=1)).isoformat(),
    )
    assert total == pytest.approx(
        42.0
    ), "the newer version's value, despite the older belief time"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_reports_what_the_chart_draws(
    db, client, setup_api_test_data, setup_sources, requesting_user
):
    """A KPI is read beside the chart, so it must describe the same beliefs.

    Two ways that used to diverge: several sources reporting one sensor were counted separately,
    and a revised belief was counted on top of the belief it revised.
    """
    asset_type = (
        db.session.query(GenericAssetType).filter_by(name="battery").one_or_none()
    )
    asset = GenericAsset(
        name="kpi agrees with chart",
        generic_asset_type=asset_type,
        account_id=requesting_user.account_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="kpi agrees with chart sensor",
        generic_asset=asset,
        event_resolution="P1D",
        unit="EUR",
    )
    db.session.add(sensor)
    db.session.flush()

    sources = list(setup_sources.values())
    scheduled, uploaded = sources[0], sources[-1]
    assert scheduled.id != uploaded.id, "this test needs two distinct sources"

    window_start = datetime(2030, 1, 15, tzinfo=utc)
    db.session.bulk_insert_mappings(
        TimedBelief,
        [
            # One day per source, as when a single point is uploaded beside computed data.
            dict(
                event_start=window_start,
                belief_horizon=timedelta(0),
                event_value=122.0,
                sensor_id=sensor.id,
                source_id=scheduled.id,
                cumulative_probability=0.5,
            ),
            dict(
                event_start=window_start + timedelta(days=1),
                belief_horizon=timedelta(0),
                event_value=100.0,
                sensor_id=sensor.id,
                source_id=uploaded.id,
                cumulative_probability=0.5,
            ),
            # A third day believed twice, the later belief revising the earlier one.
            dict(
                event_start=window_start + timedelta(days=2),
                belief_horizon=timedelta(days=2),
                event_value=50.0,
                sensor_id=sensor.id,
                source_id=scheduled.id,
                cumulative_probability=0.5,
            ),
            dict(
                event_start=window_start + timedelta(days=2),
                belief_horizon=timedelta(days=1),
                event_value=7.0,
                sensor_id=sensor.id,
                source_id=scheduled.id,
                cumulative_probability=0.5,
            ),
        ],
    )
    asset.sensors_to_show_as_kpis = [
        {"title": "Daily costs", "sensor": sensor.id, "function": "sum"}
    ]
    db.session.flush()

    window_end = window_start + timedelta(days=3)
    total = _kpi_total(client, asset, window_start.isoformat(), window_end.isoformat())

    drawn = sensor.search_beliefs(
        event_starts_after=window_start,
        event_ends_before=window_end,
        most_recent_beliefs_only=True,
    )
    starts = drawn.index.get_level_values("event_start")
    within = drawn[(starts >= window_start) & (starts < window_end)]
    assert total == pytest.approx(
        float(within["event_value"].sum())
    ), "the KPI must total the values the chart draws, for the events this window owns"
    assert total == pytest.approx(
        229.0
    ), "122 from one source, 100 from another, and 7 revising 50, is 229"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_kpi_counts_each_event_under_one_day_only(
    db, client, setup_api_test_data, setup_sources, requesting_user
):
    """A day's KPI covers the events that day owns, not those merely overlapping it.

    A daily sensor on the UTC grid, read from a timezone an hour ahead, has every event
    straddling the boundary between two local days.
    Counting an event under both would total it twice across neighbouring selections.
    """
    asset_type = (
        db.session.query(GenericAssetType).filter_by(name="battery").one_or_none()
    )
    asset = GenericAsset(
        name="kpi owns its events",
        generic_asset_type=asset_type,
        account_id=requesting_user.account_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="kpi owns its events sensor",
        generic_asset=asset,
        event_resolution="P1D",
        unit="EUR",
        timezone="UTC",
    )
    db.session.add(sensor)
    db.session.flush()
    source = list(setup_sources.values())[0]

    first = datetime(2030, 1, 15, tzinfo=utc)
    db.session.bulk_insert_mappings(
        TimedBelief,
        [
            dict(
                event_start=first + timedelta(days=offset),
                belief_horizon=timedelta(0),
                event_value=value,
                sensor_id=sensor.id,
                source_id=source.id,
                cumulative_probability=0.5,
            )
            for offset, value in ((0, 122.0), (1, 100.0))
        ],
    )
    asset.sensors_to_show_as_kpis = [
        {"title": "Daily costs", "sensor": sensor.id, "function": "sum"}
    ]
    db.session.flush()

    # Local days in +01:00, so each runs from 23:00 UTC to 23:00 UTC and straddles both events.
    def local_day(day: int) -> str:
        return f"2030-01-{day:02d}T00:00:00+01:00"

    totals = {
        day: _kpi_total(client, asset, local_day(day), local_day(day + 1))
        for day in (15, 16, 17)
    }
    assert totals[15] == pytest.approx(122.0), "the 15th owns only its own event"
    assert totals[16] == pytest.approx(100.0), "the 16th must not also count the 15th"
    assert totals[17] == pytest.approx(0.0), "the 17th owns nothing"
    assert sum(totals.values()) == pytest.approx(
        222.0
    ), "each event counts once across neighbouring days, not twice"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_jobs_of_child_assets(
    client, app, add_asset_with_children, clean_redis, requesting_user
):
    """A parent asset lists the jobs of its children, unless the caller opts out."""
    parent = add_asset_with_children["parent"]
    child = add_asset_with_children["child_1"]
    child_job = app.queues["scheduling"].enqueue(sum, [1, 2])
    app.job_map.add(
        child.id,
        child_job.id,
        queue="scheduling",
        asset_or_sensor_type="asset",
    )

    response = client.get(url_for("AssetAPI:get_jobs", id=parent.id))
    assert response.status_code == 200
    assert child_job.id in [job["job_id"] for job in response.json["jobs"]]
    assert f"asset: {child.name} (Id: {child.id})" in [
        job["entity"] for job in response.json["jobs"]
    ], "the job is reported against the child asset it was triggered on"
    reported_job = [
        job for job in response.json["jobs"] if job["job_id"] == child_job.id
    ][0]
    assert (reported_job["asset_id"], reported_job["asset_name"]) == (
        child.id,
        child.name,
    ), "the job names the asset it happened on, rather than the asset that was asked about"

    response = client.get(
        url_for("AssetAPI:get_jobs", id=parent.id),
        query_string={"include-child-assets": "false"},
    )
    assert response.status_code == 200
    assert child_job.id not in [job["job_id"] for job in response.json["jobs"]]

    app.queues["scheduling"].empty()


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_jobs_pagination(
    client, app, add_asset_with_children, clean_redis, requesting_user
):
    """Paged jobs are newest first, while requests without a page stay compatible."""
    parent = add_asset_with_children["parent"]
    child = add_asset_with_children["child_1"]
    jobs = [app.queues["scheduling"].enqueue(sum, [n]) for n in range(4)]
    for job in jobs:
        app.job_map.add(
            child.id, job.id, queue="scheduling", asset_or_sensor_type="asset"
        )

    url = url_for("AssetAPI:get_jobs", id=parent.id)
    legacy = client.get(url)
    assert legacy.status_code == 200
    assert set(legacy.json) == {"jobs", "redis-connection-err", "status"}
    assert {job["job_id"] for job in legacy.json["jobs"]} == {job.id for job in jobs}

    first = client.get(url, query_string={"page": 1, "per-page": 2})
    second = client.get(url, query_string={"page": 2, "per-page": 2})
    empty = client.get(url, query_string={"page": 3, "per-page": 2})
    for response in (first, second, empty):
        assert response.status_code == 200
        assert response.json["num-records"] == 4
        assert response.json["filtered-records"] == 4
    assert [job["job_id"] for job in first.json["jobs"]] == [
        job.id for job in reversed(jobs[2:])
    ]
    assert [job["job_id"] for job in second.json["jobs"]] == [
        job.id for job in reversed(jobs[:2])
    ]
    assert empty.json["jobs"] == []

    excluded = client.get(
        url, query_string={"page": 1, "include-child-assets": "false"}
    )
    assert excluded.json["num-records"] == 0
    assert excluded.json["jobs"] == []
    assert client.get(url, query_string={"page": 0}).status_code == 422

    app.queues["scheduling"].empty()


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_jobs_pagination_sorts_across_pages(
    client, app, add_asset_with_children, clean_redis, requesting_user
):
    """Queue and time ordering apply to all jobs before selecting a page."""
    # Use a new cache key without reattaching module-scoped ORM objects.
    existing_asset = add_asset_with_children["child_1"]
    asset = GenericAsset(
        name="job sorting asset",
        account_id=existing_asset.account_id,
        generic_asset_type_id=existing_asset.generic_asset_type_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="job sorting sensor",
        generic_asset_id=asset.id,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add(sensor)
    db.session.flush()
    jobs_by_queue = {}
    for queue in ("scheduling", "forecasting"):
        jobs_by_queue[queue] = [
            app.queues[queue].enqueue(sum, [number]) for number in range(2)
        ]
        for job in jobs_by_queue[queue]:
            app.job_map.add(sensor.id, job.id, queue, "sensor")

    url = url_for("AssetAPI:get_jobs", id=asset.id)
    ascending_queues = client.get(
        url,
        query_string={
            "page": 1,
            "per-page": 2,
            "sort-by": "queue",
            "sort-dir": "asc",
        },
    )
    descending_queues = client.get(
        url,
        query_string={
            "page": 1,
            "per-page": 2,
            "sort-by": "queue",
            "sort-dir": "desc",
        },
    )
    oldest_jobs = client.get(
        url,
        query_string={
            "page": 1,
            "per-page": 2,
            "sort-by": "enqueued_at",
            "sort-dir": "asc",
        },
    )

    assert [job["queue"] for job in ascending_queues.json["jobs"]] == [
        "forecasting",
        "forecasting",
    ]
    assert [job["queue"] for job in descending_queues.json["jobs"]] == [
        "scheduling",
        "scheduling",
    ]
    assert [job["job_id"] for job in oldest_jobs.json["jobs"]] == [
        job.id for job in jobs_by_queue["scheduling"]
    ]
    assert (
        client.get(url, query_string={"page": 1, "sort-by": "status"}).status_code
        == 422
    )

    app.queues["scheduling"].empty()
    app.queues["forecasting"].empty()


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_jobs_filtered_by_queue(
    client, app, add_asset_with_children, clean_redis, requesting_user
):
    """Passing a queue lists only that queue's jobs, while num-records still counts all jobs."""
    existing_asset = add_asset_with_children["child_1"]
    asset = GenericAsset(
        name="job filtering asset",
        account_id=existing_asset.account_id,
        generic_asset_type_id=existing_asset.generic_asset_type_id,
    )
    db.session.add(asset)
    db.session.flush()
    sensor = Sensor(
        name="job filtering sensor",
        generic_asset_id=asset.id,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add(sensor)
    db.session.flush()
    forecast_jobs = [app.queues["forecasting"].enqueue(sum, [n]) for n in range(3)]
    for job in forecast_jobs:
        app.job_map.add(sensor.id, job.id, "forecasting", "sensor")
    sensor_schedule_job = app.queues["scheduling"].enqueue(sum, [10])
    app.job_map.add(sensor.id, sensor_schedule_job.id, "scheduling", "sensor")
    # A schedule indexed under the asset itself, rather than under one of its sensors.
    asset_schedule_job = app.queues["scheduling"].enqueue(sum, [11])
    app.job_map.add(asset.id, asset_schedule_job.id, "scheduling", "asset")

    url = url_for("AssetAPI:get_jobs", id=asset.id)

    forecasts = client.get(url, query_string={"queue": "forecasting"})
    assert forecasts.status_code == 200
    assert {job["job_id"] for job in forecasts.json["jobs"]} == {
        job.id for job in forecast_jobs
    }, "without a page, only the forecasts are listed"

    first = client.get(
        url, query_string={"queue": "forecasting", "page": 1, "per-page": 2}
    )
    second = client.get(
        url, query_string={"queue": "forecasting", "page": 2, "per-page": 2}
    )
    for response in (first, second):
        assert response.status_code == 200
        assert response.json["num-records"] == 5, "all jobs of the asset"
        assert response.json["filtered-records"] == 3, "only its forecasts"
    assert [job["job_id"] for job in first.json["jobs"] + second.json["jobs"]] == [
        job.id for job in reversed(forecast_jobs)
    ], "the forecasts are paged newest first, without the schedules in between"

    schedules = client.get(url, query_string={"queue": "scheduling", "page": 1})
    assert {job["job_id"] for job in schedules.json["jobs"]} == {
        sensor_schedule_job.id,
        asset_schedule_job.id,
    }
    assert schedules.json["filtered-records"] == 2

    reports = client.get(url, query_string={"queue": "reporting", "page": 1})
    assert reports.json["jobs"] == []
    assert reports.json["num-records"] == 5
    assert reports.json["filtered-records"] == 0

    assert client.get(url, query_string={"queue": "unknown"}).status_code == 422

    app.queues["scheduling"].empty()
    app.queues["forecasting"].empty()


@pytest.mark.parametrize("attributes", [[1, 2], 5, "[1, 2]", '"text"'])
@pytest.mark.parametrize("method", ["post", "patch"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_asset_attributes_must_be_a_json_object(
    client, setup_api_test_data, requesting_user, db, method, attributes
):
    """Attributes that are not a JSON object are refused with a 422 that says so, rather than a 500."""
    if method == "post":
        post_data = get_asset_post_data()
        post_data["name"] = "Asset with list attributes"
        post_data["attributes"] = attributes
        response = client.post(url_for("AssetAPI:post"), json=post_data)
    else:
        asset = db.session.execute(
            select(GenericAsset).order_by(GenericAsset.id).limit(1)
        ).scalar_one()
        response = client.patch(
            url_for("AssetAPI:patch", id=asset.id), json={"attributes": attributes}
        )
    print(f"Response: {response.json}")
    assert response.status_code == 422
    assert "Must be a JSON object" in response.json["message"]["json"]["attributes"][0]


@pytest.mark.parametrize("body", [[1, 2], "text", 5])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_an_asset_with_a_body_that_is_not_an_object(
    client, setup_api_test_data, requesting_user, db, body
):
    """A PATCH body that is valid JSON, but not a JSON object, is refused with a 422 rather than a 500."""
    asset = db.session.execute(
        select(GenericAsset).order_by(GenericAsset.id).limit(1)
    ).scalar_one()
    response = client.patch(url_for("AssetAPI:patch", id=asset.id), json=body)
    print(f"Response: {response.json}")
    assert response.status_code == 422
    assert "JSON object" in str(response.json["message"])
