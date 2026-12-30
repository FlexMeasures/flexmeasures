"""Run the map scripts of rendered pages in a browser, for names of asset types that are free text.

The dashboard and an asset's Context and Properties pages build their map script in the template, from the names of asset types,
so these scripts cannot be imported like the modules under static/js.
The tests render a page for such names with the test client, and run its map script in the browser,
with the map libraries that the page loads, and without a tile layer.
They then check that each marker is on a map that is ready, and what elements the browser made of its icon, which Leaflet sets as HTML.
"""

from __future__ import annotations

import json
import re

import pytest
from flask import url_for
from sqlalchemy import null

from flexmeasures.ui.tests.test_map_names import (
    ASSET_TYPE_NAMES,
    NAMES_WITH_SYNTAX,
    add_asset_types_with_located_assets,
)
from flexmeasures.ui.utils.view_utils import asset_icon_name

pytestmark = pytest.mark.usefixtures("undo_new_rows")

INLINE_SCRIPT = re.compile(
    r"<script\b[^>]*>(.*?)</script\b[^>]*>", re.DOTALL | re.IGNORECASE
)
# The Leaflet libraries and our map functions that a page loads from the server, as the harness serves them.
MAP_LIBRARY = re.compile(
    r'<script\b[^>]*\bsrc="[^"?]*/static(/vendor/leaflet[^"?]*|/js/map-init\.js)[^"]*"',
    re.IGNORECASE,
)

RUN_MAP_SCRIPT = """
const mapElement = document.createElement("div");
mapElement.id = "mapid";
mapElement.style.cssText = "width: 600px; height: 400px";
document.body.append(mapElement);
for (const src of %(libraries)s) {
    await new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = src;
        script.onload = resolve;
        script.onerror = () => reject(new Error(`could not load ${src}`));
        document.head.append(script);
    });
}
// No tiles, so that the tests need no tile server; a tile layer also tells how far the map zooms, which marker clusters need to know.
window.addTileLayer = (map) => map.setMaxZoom(18);
// Keep the maps and the markers that the map script makes, whether it calls these factories with "new" or without.
const keep = (make, made) => function (...args) {
    const layer = make(...args);
    made.push(layer);
    return layer;
};
const maps = [];
const markers = [];
L.map = keep(L.map, maps);
L.marker = keep(L.marker, markers);
// Run the map script as the page does: as a classic script, whose errors the harness reports.
const mapScript = document.createElement("script");
mapScript.textContent = %(map_script)s;
document.head.append(mapScript);
// A marker is on a map that is ready, and that holds it, or holds a cluster of markers with it.
const isOnMap = (marker) => maps.some((map) => {
    let found = false;
    map.whenReady(() => {
        found = map.hasLayer(marker);
        map.eachLayer((layer) => {
            found ||= Boolean(L.MarkerClusterGroup) && layer instanceof L.MarkerClusterGroup && layer.hasLayer(marker);
        });
    });
    return found;
});
const expected = %(expected)s;
// Without IDs to go by, every marker is expected.
const expectedIds = new Set(expected.map((icon) => icon.id));
const icons = markers
    .map((marker) => {
        // The icon that Leaflet put on the map, or, for a marker in a cluster, the icon that it would put there.
        const icon = marker.getElement() ?? marker.options.icon.createIcon();
        return {
            id: marker.options.id ?? null,
            onMap: isOnMap(marker),
            isMapIcon: icon.classList.contains("map-icon"),
            text: icon.textContent,
            children: [...icon.children].map((child) => [child.localName, child.getAttributeNames(), child.className, child.childElementCount]),
        };
    })
    .filter((icon) => expectedIds.has(null) || expectedIds.has(icon.id))
    .sort((one, other) => one.id - other.id);
eq("the icon of each marker, as the browser parsed it", icons, expected);
"""


def js(value) -> str:
    """A JavaScript literal for this value, which can sit in a script element."""
    return json.dumps(value).replace("<", "\\u003c")


def expected_icon(marker_id: int | None, asset_type_name: str | None) -> dict:
    """What a browser should make of a marker and its icon: on the map, a map icon with two elements right in it, the second with the icon class of the asset type, and nothing else."""
    return {
        "id": marker_id,
        "onMap": True,
        "isMapIcon": True,
        "text": "",
        "children": [
            ["i", ["class"], "icon-empty-marker center-icon supersize", 0],
            [
                "i",
                ["class"],
                f"overlay center-icon {asset_icon_name(asset_type_name)}",
                0,
            ],
        ],
    }


def run_map_script(page: str, map_libraries: list[str], expected: list[dict]) -> str:
    """The JavaScript that runs the map script of this page, and checks the expected markers and their icons, in the order of their IDs.

    The page should load these map libraries, in this order, and before its map script, which uses them as it runs.
    The browser loads them in this order, too, before it runs the map script, and loads no others.
    """
    assert 'id="mapid"' in page, "The page has no element for the map."
    map_scripts = [
        script
        for script in INLINE_SCRIPT.finditer(page)
        if "new L.DivIcon" in script[1]
    ]
    assert len(map_scripts) == 1, f"Found {len(map_scripts)} map scripts in the page."
    (map_script,) = map_scripts
    assert MAP_LIBRARY.findall(page[: map_script.start()]) == map_libraries
    assert not MAP_LIBRARY.findall(
        page[map_script.start() :]
    ), "The page loads a map library after its map script."
    return RUN_MAP_SCRIPT % {
        "libraries": js(map_libraries),
        "map_script": js(map_script[1]),
        "expected": js(sorted(expected, key=lambda icon: icon["id"] or 0)),
    }


@pytest.mark.parametrize(
    "type_names", [*ASSET_TYPE_NAMES, pytest.param(["", "  ", null()], id="no-name")]
)
def test_dashboard_markers_get_the_icon_of_their_asset_type(
    client, setup_accounts, as_prosumer_user1, assert_js, map_libraries, type_names
):
    """The map script of the dashboard runs in a browser, and puts each marker on the map with the icon of its own asset type."""
    assets = add_asset_types_with_located_assets(type_names, setup_accounts["Prosumer"])

    response = client.get(url_for("flexmeasures_ui.dashboard_view"))
    assert response.status_code == 200
    assert_js(
        run_map_script(
            response.data.decode(),
            map_libraries,
            [
                expected_icon(asset.id, asset.generic_asset_type.name)
                for asset in assets
            ],
        )
    )


@pytest.mark.parametrize("page", ["context", "properties"])
@pytest.mark.parametrize(
    "type_name", NAMES_WITH_SYNTAX.values(), ids=NAMES_WITH_SYNTAX.keys()
)
def test_asset_page_marker_gets_the_icon_of_its_asset_type(
    client, setup_accounts, as_prosumer_user1, assert_js, map_libraries, page, type_name
):
    """The map script of an asset's Context and Properties pages runs in a browser, and puts the marker on the map with the icon of the asset type."""
    (asset,) = add_asset_types_with_located_assets(
        [type_name], setup_accounts["Prosumer"]
    )

    response = client.get(url_for(f"AssetCrudUI:{page}", id=asset.id))
    assert response.status_code == 200
    # These pages load Leaflet and our map functions, without the plugins for marker clusters.
    assert_js(
        run_map_script(
            response.data.decode(), map_libraries[:2], [expected_icon(None, type_name)]
        )
    )
