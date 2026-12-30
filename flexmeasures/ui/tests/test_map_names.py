"""Tests for the dashboard's groups of assets, for names of asset types and organisations that are free text.

The dashboard names its groups after asset types and organisations,
and used to fail for names from which it could not make a group name or a JavaScript variable name.
The tests place a located asset under such names, and check which group on the map each asset is in,
and which organisation's page the tile of a group links to.
What a browser makes of the map scripts for such names is tested in js/test_map_icons.py.

The dashboard also used to let one group take the place of another, or show two groups under one name,
for asset types and custom groups of asset types whose groups would show under the same name.
The tests place a located asset under such names, too, and check the groups on the map and their tiles.
"""

from __future__ import annotations

import json
import re

import pytest
from flask import url_for
from flask_security import login_user, logout_user
from markupsafe import escape
from sqlalchemy import null, select

from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.user import Account
from flexmeasures.data.queries import generic_assets as asset_queries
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

TYPE_TILE = re.compile(
    r'<span class="fm-count">(\d+)</span>\s*<span class="fm-label">([^<]*)</span>'
)
# What a browser collapses into one space.
COLLAPSIBLE_WHITESPACE = re.compile(r"[ \t\n\r]+")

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


def get_or_add_asset_type(name: str) -> GenericAssetType:
    """The asset type with this name, added if there is none yet."""
    asset_type = db.session.scalars(
        select(GenericAssetType).filter_by(name=name)
    ).one_or_none()
    if asset_type is None:
        asset_type = GenericAssetType(name=name)
        db.session.add(asset_type)
    return asset_type


def groups_by_asset_type(page: str) -> list[tuple[str, list[int]]]:
    """The groups by asset type on the dashboard map, as (label, asset IDs) pairs, after checking that the tiles show the same groups, and that no two groups show alike.

    A browser collapses spaces, tabs and line breaks in a label, and shows none at its start or end.
    """
    groups = [
        (label, sorted(asset_ids)) for label, asset_ids in map_groups(page, "type")
    ]
    start = page.index('data-grouping="type"')
    tiles = TYPE_TILE.findall(page[start : page.index("</ul>", start)])
    assert [(label, int(count)) for count, label in tiles] == [
        (label, len(asset_ids)) for label, asset_ids in groups
    ]
    labels_as_shown = [
        COLLAPSIBLE_WHITESPACE.sub(" ", label).strip(" ") for label, _ in groups
    ]
    assert len(set(labels_as_shown)) == len(labels_as_shown), labels_as_shown
    return groups


def groups_by_asset_type_of_each_asset(
    page: str, assets: list[GenericAsset]
) -> list[list[tuple[str, list[int]]]]:
    """For each of these assets, the groups by asset type that it is in."""
    groups = groups_by_asset_type(page)
    return [[group for group in groups if asset.id in group[1]] for asset in assets]


@pytest.mark.parametrize(
    "type_names, expected_label",
    [
        pytest.param(
            ["storage unit", "storage units"],
            "Storage units",
            id="plural-of-the-other",
        ),
        pytest.param(
            ["storage units", "storage unit"],
            "Storage units",
            id="singular-of-the-other",
        ),
        pytest.param(
            ["Storage unit", "storage units"],
            "Storage units",
            id="differ-in-case-of-first-letter",
        ),
        # The dotless i has the same capital as the i.
        pytest.param(
            ["ınverter", "inverter"],
            "Inverters",
            id="same-capital-of-first-letter",
        ),
        pytest.param(
            [
                "heat pump",
                "heat  pump",
                "heat\tpump",
                "heat\npump",
                "heat\rpump",
                " Heat pump",
            ],
            "Heat pumps",
            id="differ-in-whitespace",
        ),
    ],
)
def test_dashboard_lets_asset_types_share_a_group_that_would_show_alike(
    app,
    monkeypatch,
    client,
    setup_accounts,
    as_prosumer_user1,
    type_names,
    expected_label,
):
    """Asset types whose groups would show under the same name share one group.

    One group used to take the place of the other, or to show next to it under the same name.
    """
    monkeypatch.setitem(app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {})
    assets = add_asset_types_with_located_assets(type_names, setup_accounts["Prosumer"])

    shared_group = (expected_label, [asset.id for asset in assets])
    assert groups_by_asset_type_of_each_asset(dashboard(client), assets) == [
        [shared_group] for _ in assets
    ]


@pytest.mark.parametrize(
    "type_names, expected_labels",
    [
        pytest.param(
            ["PV panel", "pv panel"],
            ["PV panels", "Pv panels"],
            id="differ-in-case-further-on",
        ),
        # A browser does not collapse non-breaking spaces.
        pytest.param(
            ["heat pump", "heat\u00a0\u00a0pump"],
            ["Heat pumps", "Heat\u00a0\u00a0pumps"],
            id="differ-in-non-breaking-spaces",
        ),
        # Nor a form feed.
        pytest.param(
            ["heat pump", "heat\x0cpump"],
            ["Heat pumps", "Heat\x0cpumps"],
            id="differ-in-a-form-feed",
        ),
        # The space gets the capital, and a browser leaves the space out.
        pytest.param(
            ["heat pump", " heat pump"],
            ["Heat pumps", " heat pumps"],
            id="differ-in-case-behind-a-space",
        ),
    ],
)
def test_dashboard_keeps_asset_types_apart_that_show_under_different_names(
    app,
    monkeypatch,
    client,
    setup_accounts,
    as_prosumer_user1,
    type_names,
    expected_labels,
):
    """Asset types whose groups show under different names keep a group each, as before."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {})
    assets = add_asset_types_with_located_assets(type_names, setup_accounts["Prosumer"])

    assert groups_by_asset_type_of_each_asset(dashboard(client), assets) == [
        [(label, [asset.id])]
        for label, asset in zip(expected_labels, assets, strict=True)
    ]


@pytest.mark.parametrize(
    "custom_groups, type_names, expected_groups",
    [
        # pluralize("renewable") is "renewables", the name of the custom group.
        pytest.param(
            {"renewables": ["solar", "wind"]},
            ["renewable"],
            [("Renewables (asset type {0})", [0])],
            id="plural-is-custom-group",
        ),
        pytest.param(
            {"Renewables": ["solar", "wind"]},
            ["renewable"],
            [("Renewables (asset type {0})", [0])],
            id="plural-shows-as-custom-group",
        ),
        pytest.param(
            {"heat  pumps": ["solar"]},
            ["heat pump"],
            [("Heat pumps (asset type {0})", [0])],
            id="plural-shows-as-custom-group-but-for-whitespace",
        ),
        # "evse" is its own plural, and shows as "Evse", which is not how the custom group shows.
        pytest.param(
            {"EVSE": ["solar"]},
            ["EVSE", "evse"],
            [("EVSE (asset type {0})", [0]), ("Evse", [1])],
            id="name-is-custom-group",
        ),
        # These share a group, also where a custom group shows under its name.
        pytest.param(
            {"renewables": ["solar"]},
            ["renewable", "renewables"],
            [("Renewables (asset types {0}, {1})", [0, 1])],
            id="asset-types-that-share-a-group",
        ),
        pytest.param(
            {"renewables": ["solar"], "Renewables (asset type {0})": ["wind"]},
            ["renewables"],
            [("Renewables (asset type {0}) (2)", [0])],
            id="name-with-ID-shows-as-custom-group",
        ),
        pytest.param(
            {"heat pumps": ["solar"], "Heat pumps (asset type {0})": ["wind"]},
            ["heat  pump"],
            [("Heat  pumps (asset type {0}) (2)", [0])],
            id="name-with-ID-shows-as-custom-group-but-for-whitespace",
        ),
        pytest.param(
            {"Asset type {0}": ["solar"]},
            [""],
            [("Asset type {0} (2)", [0])],
            id="no-name-and-name-with-ID-shows-as-custom-group",
        ),
        pytest.param(
            {"asset type {0}": ["solar"], "Asset type {0} (2)": ["wind"]},
            [""],
            [("Asset type {0} (3)", [0])],
            id="no-name-and-numbered-name-shows-as-custom-group",
        ),
    ],
)
def test_dashboard_tells_asset_types_from_a_custom_group_that_would_show_alike(
    app,
    monkeypatch,
    client,
    setup_accounts,
    as_prosumer_user1,
    custom_groups,
    type_names,
    expected_groups,
):
    """Asset types whose group would show under the name of a custom group get their IDs in the name of their group, and the custom group keeps its assets.

    One group used to take the place of the other, or to show next to it under the same name.
    The expected groups are given as a label and the asset types of the group, by their place among the names.
    """
    owner = setup_accounts["Prosumer"]
    assets = add_asset_types_with_located_assets(type_names, owner)
    type_ids = [asset.generic_asset_type_id for asset in assets]
    custom_groups = {
        group_name.format(*type_ids): names_of_asset_types
        for group_name, names_of_asset_types in custom_groups.items()
    }
    monkeypatch.setitem(app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", custom_groups)
    assets_of_custom_groups = {
        group_name: [
            add_located_asset(f"asset of {name}", get_or_add_asset_type(name), owner)
            for name in names_of_asset_types
        ]
        for group_name, names_of_asset_types in custom_groups.items()
    }
    db.session.commit()

    page = dashboard(client)
    expected_groups = [
        (label.format(*type_ids), [assets[place].id for place in places])
        for label, places in expected_groups
    ]
    assert groups_by_asset_type_of_each_asset(page, assets) == [
        [group for group in expected_groups if asset.id in group[1]] for asset in assets
    ]
    for group_name, assets_of_group in assets_of_custom_groups.items():
        custom_group = (capitalize(group_name), [asset.id for asset in assets_of_group])
        assert groups_by_asset_type_of_each_asset(page, assets_of_group) == [
            [custom_group] for _ in assets_of_group
        ]


@pytest.mark.parametrize(
    "custom_groups",
    [
        pytest.param(
            {"Renewables": ["tidal turbine"], "renewables": ["solar"]},
            id="the-second-shows",
        ),
        pytest.param(
            {"renewables": ["solar"], "Renewables": ["tidal turbine"]},
            id="the-first-shows",
        ),
    ],
)
def test_dashboard_tells_an_asset_type_from_any_custom_group_that_would_show_alike(
    app, monkeypatch, client, setup_accounts, as_prosumer_user1, custom_groups
):
    """Custom groups may show alike themselves: an asset type gets its ID in the name of its group if any of them shows, here the one with a solar asset."""
    owner = setup_accounts["Prosumer"]
    monkeypatch.setitem(app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", custom_groups)
    solar_asset = add_located_asset(
        "solar asset", get_or_add_asset_type("solar"), owner
    )
    (asset,) = add_asset_types_with_located_assets(["renewable"], owner)

    assert groups_by_asset_type_of_each_asset(
        dashboard(client), [asset, solar_asset]
    ) == [
        [(f"Renewables (asset type {asset.generic_asset_type_id})", [asset.id])],
        [("Renewables", [solar_asset.id])],
    ]


@pytest.mark.parametrize(
    "asset_type_of_custom_group_exists",
    [
        pytest.param(False, id="its-asset-type-does-not-exist"),
        # As on a server that keeps a default custom group, and has no assets of its asset types.
        pytest.param(True, id="its-asset-type-has-no-assets"),
    ],
)
def test_dashboard_leaves_the_name_of_a_custom_group_that_does_not_show(
    app,
    monkeypatch,
    client,
    setup_accounts,
    as_prosumer_user1,
    asset_type_of_custom_group_exists,
):
    """A custom group without assets does not show, so an asset type keeps the name of its group, as before."""
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {"renewables": ["tidal turbine"]}
    )
    if asset_type_of_custom_group_exists:
        get_or_add_asset_type("tidal turbine")
    (asset,) = add_asset_types_with_located_assets(
        ["renewable"], setup_accounts["Prosumer"]
    )

    assert groups_by_asset_type_of_each_asset(dashboard(client), [asset]) == [
        [("Renewables", [asset.id])]
    ]


def test_dashboard_leaves_a_name_with_an_id_next_to_a_custom_group_that_does_not_show(
    app, monkeypatch, client, setup_accounts, as_prosumer_user1
):
    """A custom group without assets has the name that the group of an asset type without a name gets, which then needs no number."""
    (asset,) = add_asset_types_with_located_assets([""], setup_accounts["Prosumer"])
    name = f"asset type {asset.generic_asset_type_id}"
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {name: ["tidal turbine"]}
    )

    assert groups_by_asset_type_of_each_asset(dashboard(client), [asset]) == [
        [(f"Asset type {asset.generic_asset_type_id}", [asset.id])]
    ]


@pytest.mark.parametrize("user", ["as_prosumer_user1", "as_admin"])
def test_dashboard_lets_asset_types_share_a_group_whatever_the_user_can_see(
    request, app, monkeypatch, client, setup_accounts, user
):
    """Asset types share a group, with the IDs of them all in its name, also for a user who can see the assets of only one of them.

    So which asset types a group stands for does not depend on the user, who finds in it the assets that they can see.
    """
    request.getfixturevalue(user)
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {"renewables": ["tidal turbine"]}
    )
    asset_of_custom_group = add_located_asset(
        "asset of the custom group",
        get_or_add_asset_type("tidal turbine"),
        setup_accounts["Prosumer"],
    )
    (asset,) = add_asset_types_with_located_assets(
        ["renewable"], setup_accounts["Prosumer"]
    )
    (asset_of_another_organisation,) = add_asset_types_with_located_assets(
        ["renewables"], setup_accounts["Supplier"]
    )
    ids_in_sight = [asset.id]
    if user == "as_admin":
        ids_in_sight.append(asset_of_another_organisation.id)
    shared_group = (
        f"Renewables (asset types {asset.generic_asset_type_id}, {asset_of_another_organisation.generic_asset_type_id})",
        ids_in_sight,
    )

    page = dashboard(client)
    assert groups_by_asset_type_of_each_asset(
        page, [asset, asset_of_another_organisation, asset_of_custom_group]
    ) == [
        [shared_group],
        [shared_group] if user == "as_admin" else [],
        [("Renewables", [asset_of_custom_group.id])],
    ]
    markers = ids_of_assets_with_a_marker(page)
    assert markers.issuperset([*ids_in_sight, asset_of_custom_group.id])
    assert (asset_of_another_organisation.id in markers) == (user == "as_admin")


def test_name_with_ids_stays_apart_from_the_other_groups_by_asset_type(monkeypatch):
    """A name that is made with IDs gets a number if another group by asset type shows under it.

    No names of asset types lead there today: pluralising leaves no name that ends as a name made with IDs does.
    So that telling the groups apart does not rest on that, the test pluralises by leaving each name as it is.
    """
    monkeypatch.setattr(asset_queries, "pluralize", lambda name: name)

    assert asset_queries._group_asset_types(
        {1: "renewables", 2: "renewables (asset type 1)"}, {"Renewables"}.__contains__
    ) == {"renewables (asset type 1) (2)": [1], "renewables (asset type 1)": [2]}


@pytest.mark.parametrize(
    "user, expected_label",
    [
        ("as_prosumer_user1", "Renewables"),
        ("as_admin", "Renewables (asset type {0})"),
    ],
)
def test_dashboard_names_groups_by_asset_type_by_what_the_user_can_see(
    request, app, monkeypatch, client, setup_accounts, user, expected_label
):
    """A custom group shows to a user who can see assets of it, and only for such a user does an asset type get another name for its group.

    So the name of a group tells a user nothing of assets that they cannot see.
    """
    request.getfixturevalue(user)
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ASSET_TYPE_GROUPS", {"renewables": ["tidal turbine"]}
    )
    asset_of_custom_group = add_located_asset(
        "asset of another organisation",
        get_or_add_asset_type("tidal turbine"),
        setup_accounts["Supplier"],
    )
    (asset,) = add_asset_types_with_located_assets(
        ["renewable"], setup_accounts["Prosumer"]
    )

    assert groups_by_asset_type_of_each_asset(
        dashboard(client), [asset, asset_of_custom_group]
    ) == [
        [(expected_label.format(asset.generic_asset_type_id), [asset.id])],
        [("Renewables", [asset_of_custom_group.id])] if user == "as_admin" else [],
    ]
