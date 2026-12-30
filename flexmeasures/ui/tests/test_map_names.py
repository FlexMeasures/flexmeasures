"""Tests for the dashboard's groups of assets, for names of asset types and organisations that are free text.

The dashboard names its groups after asset types and organisations,
and used to fail for names from which it could not make a group name or a JavaScript variable name.
The tests place a located asset under such names, and check which group on the map each asset is in,
and which organisation's page the tile of a group links to.
What a browser makes of the map scripts for such names is tested in js/test_map_icons.py.
"""

from __future__ import annotations

import json
import re

import pytest
from flask import url_for
from flask_security import login_user, logout_user
from markupsafe import escape
from sqlalchemy import null

from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.user import Account
from flexmeasures.data.queries.generic_assets import get_asset_group_queries
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.utils.flexmeasures_inflection import capitalize, pluralize

pytestmark = pytest.mark.usefixtures("undo_new_rows")

JSON_STRING = r"\"(?:[^\"\\]|\\.)*\""
MAP_GROUP = re.compile(
    r"\{\s*label:\s*(" + JSON_STRING + r"),\s*assetIds:\s*\[([\d,\s]*)\]\s*\}"
)
TILE = re.compile(
    r'<a class="fm-label stretched-link" href="(?P<href>[^"]*)">(?P<linked>[^<]*)</a>'
    r'|<span class="fm-label">(?P<plain>[^<]*)</span>'
)

NAMES_WITH_SYNTAX = {
    "line-break": "electrolyser\nline break",
    "comment-end": "electrolyser */ end of comment",
    "quotes": "electrolyser \"double\" and 'single' quotes",
    "hex-escapes": r"electrolyser \x22\x3e\x3cb\x3e escapes",
    "markup": 'electrolyser "><b>markup</b> & </script>',
    "backslash": "electrolyser backslash\\",
}
ASSET_TYPE_NAMES = [
    pytest.param(["підстанція", "محطة كهرباء", "变电站"], id="non-Latin"),
    pytest.param(["1 Battery"], id="leading-digit"),
    pytest.param(["EV-Charger", "EV Charger"], id="differ-in-punctuation"),
    pytest.param(list(NAMES_WITH_SYNTAX.values()), id="JS-and-HTML-syntax"),
]


def dashboard(client, **arguments) -> str:
    """The dashboard as the logged-in user gets it, which should load.

    :param arguments: The query parameters of the request, if any.
    :returns:         The page.
    """
    response = client.get(url_for("flexmeasures_ui.dashboard_view", **arguments))
    assert response.status_code == 200
    return response.data.decode()


def map_groups(page: str, grouping: str) -> list[tuple[str, list[int]]]:
    """The groups of a grouping on the dashboard map, as (label, asset IDs) pairs.

    Leaflet sets a label as HTML, so the map script holds it HTML-escaped.
    """
    start = page.index(f"{json.dumps(grouping)}: [")
    groups = page[start : page.index("],\n", start)]
    return [
        (json.loads(label), [int(asset_id) for asset_id in asset_ids.split(",")])
        for label, asset_ids in MAP_GROUP.findall(groups)
    ]


def groups_of_each_asset(
    page: str, grouping: str, assets: list[GenericAsset]
) -> list[list[tuple[str, list[int]]]]:
    """For each of these assets, the groups of this grouping that it is in."""
    groups = map_groups(page, grouping)
    return [[group for group in groups if asset.id in group[1]] for asset in assets]


def links_of_organisation_tiles(page: str) -> dict[str, str | None]:
    """Where the tile of each group of organisations links to, by its label."""
    start = page.index('data-grouping="organisation"')
    tiles = page[start : page.index("</ul>", start)]
    return {
        tile["linked"] or tile["plain"]: tile["href"] for tile in TILE.finditer(tiles)
    }


def ids_of_assets_with_a_marker(page: str) -> set[int]:
    """The IDs of the assets that the dashboard map has a marker for."""
    return {int(id) for id in re.findall(r"\bmarkersByAssetId\.set\((\d+),", page)}


def ids_of_asset_types_with_an_icon(page: str) -> set[int]:
    """The IDs of the asset types that the dashboard map has an icon for."""
    return {int(id) for id in re.findall(r"\biconsByAssetTypeId\.set\((\d+),", page)}


def add_located_asset(
    name: str, asset_type: GenericAssetType, owner: Account | None
) -> GenericAsset:
    """Add an asset with a location, so that the map of the dashboard shows it, without committing it.

    :param owner: The organisation that owns the asset, or None for a public asset.
    """
    asset = GenericAsset(
        name=name,
        generic_asset_type=asset_type,
        owner=owner,
        latitude=10,
        longitude=100,
    )
    db.session.add(asset)
    return asset


def add_asset_types_with_located_assets(
    type_names: list, owner: Account
) -> list[GenericAsset]:
    """Add an asset type for each of these names, each with one located asset, and commit them.

    :param type_names: The names of the asset types, which may be an empty string or NULL.
    :param owner:      The organisation that owns the assets.
    :returns:          The assets, in the order of the names.
    """
    assets = []
    for type_name in type_names:
        asset_type = GenericAssetType(name=type_name)
        db.session.add(asset_type)
        assets.append(add_located_asset(f"asset {len(assets)}", asset_type, owner))
    db.session.commit()
    return assets


@pytest.mark.parametrize("type_names", ASSET_TYPE_NAMES)
def test_dashboard_groups_for_asset_type_names(
    client, setup_accounts, as_prosumer_user1, type_names
):
    """The dashboard loads, and each asset is in the group that is named after its own asset type, with no other asset."""
    assets = add_asset_types_with_located_assets(type_names, setup_accounts["Prosumer"])

    assert groups_of_each_asset(dashboard(client), "type", assets) == [
        [(str(escape(capitalize(pluralize(type_name)))), [asset.id])]
        for asset, type_name in zip(assets, type_names, strict=True)
    ]


def test_dashboard_groups_for_asset_types_without_a_name(
    client, setup_accounts, as_prosumer_user1
):
    """An asset type without a name gets a group that is named after its ID. The ORM stores no NULL for a name, but the column allows it."""
    assets = add_asset_types_with_located_assets(
        ["", "  ", null(), null()], setup_accounts["Prosumer"]
    )

    assert groups_of_each_asset(dashboard(client), "type", assets) == [
        [(f"Asset type {asset.generic_asset_type_id}", [asset.id])] for asset in assets
    ]


def test_dashboard_group_of_an_asset_type_without_a_name_replaces_no_custom_group(
    app,
    monkeypatch,
    client,
    setup_accounts,
    setup_generic_asset_types,
    as_prosumer_user1,
):
    """A custom group has the name that the group of an asset type without a name would get, so the latter gets a number."""
    (asset,) = add_asset_types_with_located_assets([""], setup_accounts["Prosumer"])
    solar = setup_generic_asset_types["solar"]
    solar_asset = add_located_asset("solar asset", solar, setup_accounts["Prosumer"])
    db.session.commit()
    name = f"asset type {asset.generic_asset_type_id}"
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {name: [solar.name]}
    )

    groups = groups_of_each_asset(dashboard(client), "type", [asset, solar_asset])
    assert groups == [
        [(f"Asset type {asset.generic_asset_type_id} (2)", [asset.id])],
        [(f"Asset type {asset.generic_asset_type_id}", [solar_asset.id])],
    ]


def test_dashboard_makes_icons_for_the_asset_types_on_the_map_only(
    client, setup_accounts, as_prosumer_user1
):
    """An asset type gets no icon if the map shows none of its assets: it has none, or they have no location, or the user cannot see them."""
    (located,) = add_asset_types_with_located_assets(
        ["підстанція"], setup_accounts["Prosumer"]
    )
    (out_of_sight,) = add_asset_types_with_located_assets(
        ["变电站"], setup_accounts["Supplier"]
    )
    without_location = GenericAsset(
        name="asset without a location",
        generic_asset_type=GenericAssetType(name="محطة كهرباء"),
        owner=setup_accounts["Prosumer"],
    )
    without_assets = GenericAssetType(name="1 Battery")
    db.session.add_all([without_location, without_assets])
    db.session.commit()

    page = dashboard(client)
    assert located.id in ids_of_assets_with_a_marker(page)
    asset_type_ids = ids_of_asset_types_with_an_icon(page)
    assert located.generic_asset_type_id in asset_type_ids
    assert not asset_type_ids.intersection(
        [
            out_of_sight.generic_asset_type_id,
            without_location.generic_asset_type_id,
            without_assets.id,
        ]
    )


def add_organisations_with_located_assets(
    names: list, consultancy: Account | None, asset_type: GenericAssetType
) -> tuple[list[Account], list[GenericAsset]]:
    """Add an organisation for each of these names, each with one located asset, and commit them.

    :param names:       The names of the organisations, which may be an empty string or NULL.
    :param consultancy: The organisation that the new ones are clients of, if any.
    :param asset_type:  The asset type of the assets.
    :returns:           The organisations and their assets, both in the order of the names.
    """
    organisations = [
        Account(
            name=name,
            consultancy_account_id=consultancy.id if consultancy else None,
        )
        for name in names
    ]
    db.session.add_all(organisations)
    assets = [
        add_located_asset(f"asset {number}", asset_type, organisation)
        for number, organisation in enumerate(organisations)
    ]
    db.session.commit()
    return organisations, assets


@pytest.mark.parametrize("consultancy", [None, "Consultancy"])
@pytest.mark.parametrize(
    "no_name", ["", "  ", null()], ids=["empty", "whitespace", "NULL"]
)
def test_dashboard_groups_for_an_organisation_without_a_name(
    request, client, setup_accounts, setup_generic_asset_types, consultancy, no_name
):
    """An organisation without a name gets a group that is named after its ID, and whose tile links to its page, for admins and for its consultants.

    The ORM stores no NULL for a new name, but the column allows it.
    """
    request.getfixturevalue("as_consultant" if consultancy else "as_admin")
    organisations, assets = add_organisations_with_located_assets(
        ["Київенерго", no_name],
        setup_accounts[consultancy] if consultancy else None,
        setup_generic_asset_types["solar"],
    )
    named, nameless = organisations

    page = dashboard(client, group_by_accounts=1)
    assert groups_of_each_asset(page, "organisation", assets) == [
        [("Київенерго", [assets[0].id])],
        [(f"Organisation {nameless.id}", [assets[1].id])],
    ]
    links = links_of_organisation_tiles(page)
    assert links["Київенерго"] == url_for("AccountCrudUI:get", account_id=named.id)
    assert links[f"Organisation {nameless.id}"] == url_for(
        "AccountCrudUI:get", account_id=nameless.id
    )


@pytest.mark.parametrize("consultancy", [None, "Consultancy"])
def test_dashboard_group_of_an_organisation_without_a_name_is_not_taken_for_another(
    request, client, setup_accounts, setup_generic_asset_types, consultancy
):
    """Another organisation has the name that the group of an organisation without a name would get, so the latter gets a number.

    Otherwise one group would replace the other, or a tile would link to the page of the other organisation.
    """
    request.getfixturevalue("as_consultant" if consultancy else "as_admin")
    consultancy_account = setup_accounts[consultancy] if consultancy else None
    solar = setup_generic_asset_types["solar"]
    (nameless,), (asset,) = add_organisations_with_located_assets(
        [""], consultancy_account, solar
    )
    (namesake,), (asset_of_namesake,) = add_organisations_with_located_assets(
        [f"Organisation {nameless.id}"], consultancy_account, solar
    )

    page = dashboard(client, group_by_accounts=1)
    assert groups_of_each_asset(page, "organisation", [asset, asset_of_namesake]) == [
        [(f"Organisation {nameless.id} (2)", [asset.id])],
        [(f"Organisation {nameless.id}", [asset_of_namesake.id])],
    ]
    links = links_of_organisation_tiles(page)
    assert links[f"Organisation {nameless.id} (2)"] == url_for(
        "AccountCrudUI:get", account_id=nameless.id
    )
    assert links[f"Organisation {nameless.id}"] == url_for(
        "AccountCrudUI:get", account_id=namesake.id
    )


def test_dashboard_group_of_an_organisation_without_a_name_ignores_organisations_out_of_sight(
    client, setup_accounts, setup_generic_asset_types, as_consultant
):
    """An organisation that a consultant cannot see has the name that the group of their client without a name gets.

    The group gets no number, which would tell the consultant of the other organisation, and its tile links to the client.
    The asset of the other organisation is in no group of either grouping, and has no marker.
    """
    solar = setup_generic_asset_types["solar"]
    (nameless,), (asset,) = add_organisations_with_located_assets(
        [""], setup_accounts["Consultancy"], solar
    )
    (namesake,), (asset_of_namesake,) = add_organisations_with_located_assets(
        [f"Organisation {nameless.id}"], None, solar
    )

    page = dashboard(client, group_by_accounts=1)
    assert groups_of_each_asset(page, "organisation", [asset, asset_of_namesake]) == [
        [(f"Organisation {nameless.id}", [asset.id])],
        [],
    ]
    assert links_of_organisation_tiles(page)[f"Organisation {nameless.id}"] == url_for(
        "AccountCrudUI:get", account_id=nameless.id
    )
    groups_by_type = groups_of_each_asset(page, "type", [asset, asset_of_namesake])
    assert [len(groups) for groups in groups_by_type] == [1, 0]
    assert asset.id in ids_of_assets_with_a_marker(page)
    assert asset_of_namesake.id not in ids_of_assets_with_a_marker(page)


@pytest.mark.parametrize(
    "email, consultancy, gets_organisations",
    [
        pytest.param("flexmeasures-admin@seita.nl", None, True, id="admin"),
        pytest.param("test_consultant@seita.nl", "Consultancy", True, id="consultant"),
        pytest.param("test_prosumer_user@seita.nl", None, False, id="other-user"),
    ],
)
def test_asset_group_queries_by_organisation(
    app,
    setup_accounts,
    setup_generic_asset_types,
    email,
    consultancy,
    gets_organisations,
):
    """The groups by organisation as get_asset_group_queries gives them, which the dashboard takes from get_account_group_queries itself.

    An admin and a consultant get a group for an organisation without a name, which is named after its ID and holds its assets.
    A user who is neither gets only the group of public assets.
    """
    (organisation,), (asset,) = add_organisations_with_located_assets(
        [""],
        setup_accounts[consultancy] if consultancy else None,
        setup_generic_asset_types["solar"],
    )

    with app.test_request_context():
        login_user(find_user_by_email(email))
        queries = get_asset_group_queries(group_by_type=False, group_by_account=True)
        groups = {
            group_name: sorted(asset.id for asset in db.session.scalars(query))
            for group_name, query in queries.items()
        }
        logout_user()

    assert "Public assets" in groups
    if gets_organisations:
        assert groups[f"Organisation {organisation.id}"] == [asset.id]
    else:
        assert list(groups) == ["Public assets"]


def test_dashboard_tile_of_public_assets_links_to_no_organisation(
    client, setup_accounts, setup_generic_asset_types, as_admin
):
    """The group of public assets stands for no organisation, so its tile links to none, not even to an organisation of that name."""
    solar = setup_generic_asset_types["solar"]
    add_organisations_with_located_assets(["Public assets"], None, solar)
    public_asset = add_located_asset("public asset", solar, None)
    db.session.commit()

    page = dashboard(client, group_by_accounts=1)
    (group_of_public_asset,) = groups_of_each_asset(
        page, "organisation", [public_asset]
    )
    assert [label for label, _ in group_of_public_asset] == ["Public assets"]
    assert links_of_organisation_tiles(page)["Public assets"] is None
