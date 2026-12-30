"""Tests for the tree layout in flexmeasures/ui/static/js/map-init.js.

Like flexmeasures.js, map-init.js is a classic script whose functions become globals.
Leaflet is only needed to turn the positions into points, so a stand-in suffices.
"""

LOAD_MAP_INIT = """
window.L = {point: (p) => p};
await new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "/js/map-init.js";
    script.onload = resolve;
    script.onerror = () => reject(new Error("could not load map-init.js"));
    document.head.append(script);
});
const marker = (id, parentId) => ({options: {id, parentId}});
"""


def test_a_tree_is_centered_on_the_cluster(assert_js):
    assert_js(LOAD_MAP_INIT + """
        const positions = computeCenteredTreeLayout(
            [marker(1, null), marker(2, 1), marker(3, 1)], {x: 100, y: 200});
        eq("the parent sits above its children, midway", positions[0], {x: 100, y: 150});
        eq("the children sit side by side, one level down", [positions[1], positions[2]], [{x: 75, y: 250}, {x: 125, y: 250}]);
        """)


def test_trees_sit_side_by_side(assert_js):
    assert_js(LOAD_MAP_INIT + """
        const positions = computeCenteredTreeLayout(
            [marker(1, null), marker(2, 1), marker(3, 1), marker(4, null), marker(5, 4), marker(6, 4)], {x: 0, y: 0});
        const xs = positions.map((p) => p.x);
        check("the second tree lies entirely to the right of the first",
              Math.max(...xs.slice(0, 3)) < Math.min(...xs.slice(3)), JSON.stringify(positions));
        eq("the forest is centered", Math.min(...xs) + Math.max(...xs), 0);
        eq("both trees keep their shape", [xs[2] - xs[1], xs[5] - xs[4]], [50, 50]);
        """)


def test_markers_whose_parent_has_no_marker_are_still_grouped(assert_js):
    """A parent without a location has no marker, but its children still form one family."""
    assert_js(LOAD_MAP_INIT + """
        const positions = computeCenteredTreeLayout([marker(2, 9), marker(3, 9)], {x: 0, y: 0});
        eq("siblings are placed side by side", positions, [{x: -25, y: 50}, {x: 25, y: 50}]);
        """)


def test_custom_spacing(assert_js):
    assert_js(LOAD_MAP_INIT + """
        const positions = computeCenteredTreeLayout(
            [marker(1, null), marker(2, 1), marker(3, 1)], {x: 0, y: 0}, 10, 20);
        eq("the spacing is honoured", positions, [{x: 0, y: -10}, {x: -5, y: 10}, {x: 5, y: 10}]);
        """)


LEAFLET_LAYERS_STAND_IN = """
    // A map that keeps track of its layers and handlers, and a control that keeps track of its overlays
    const layers = new Set(), handlers = new Set();
    // Panes that keep track of their copies, whose animations end when we say so
    const copies = new Set(), animations = [];
    const pane = () => ({
        cloneNode: () => { const copy = pane(); copy.remove = () => copies.delete(copy); return copy; },
        after: (copy) => copies.add(copy),
        animate: () => { const animation = {}; animations.push(animation); return animation; },
    });
    const panes = {markerPane: pane(), overlayPane: pane()};
    let reducedMotion = false;
    globalThis.matchMedia = () => ({matches: reducedMotion});
    const map = {
        hasLayer: (layer) => layers.has(layer),
        getPane: (name) => panes[name],
        on: (_, handler) => handlers.add(handler),
        off: (_, handler) => handlers.delete(handler),
    };
    L.layerGroup = () => ({addTo(m) { layers.add(this); return this; }, remove() { layers.delete(this); }});
    L.Control = {Layers: function () {}};
    L.Control.Layers.prototype.onRemove = () => {};
    L.control = {layers: () => ({
        overlays: {},
        addOverlay(layer, label) { this.overlays[label] = layer; },
        addTo() {},
        remove() { this.onRemove(map); },
    })};
    const pick = (control, label, on) => {
        layers[on ? "add" : "delete"](control.overlays[label]);
        handlers.forEach((handler) => handler());
    };
    let shown = [];
    const cluster = {clearLayers: () => { shown = []; }, addLayers: (markers) => shown.push(...markers)};
    const markers = new Map([[1, "site"], [2, "battery"]]);
"""


def test_picking_asset_groups_shows_the_assets_in_any_of_them(assert_js):
    assert_js(LOAD_MAP_INIT + LEAFLET_LAYERS_STAND_IN + """
        const control = showAssetGroups(map, cluster, markers, [
            {label: "Consultancy", assetIds: [1, 2, 3]}, {label: "Client", assetIds: [1]}]);
        eq("every asset with a location starts out shown, once", shown, ["site", "battery"]);
        pick(control, "Consultancy", false);
        eq("the client's asset stays, though the consultancy's group comes first", shown, ["site"]);
        pick(control, "Client", false);
        eq("nothing is shown without any group", shown, []);
        pick(control, "Consultancy", true);
        eq("picking a group shows its assets again", shown, ["site", "battery"]);
        """)


def test_the_page_learns_which_assets_are_shown(assert_js):
    assert_js(LOAD_MAP_INIT + LEAFLET_LAYERS_STAND_IN + """
        let ids;
        const control = showAssetGroups(map, cluster, markers, [
            {label: "Sites", assetIds: [1, 3]}, {label: "Batteries", assetIds: [2, 3]}], (assetIds) => { ids = [...assetIds]; });
        eq("each asset once, also without a location", ids, [1, 3, 2]);
        control.preview(1);
        eq("those of the previewed group", ids, [2, 3]);
        control.preview(null);
        pick(control, "Batteries", false);
        eq("those of the picked groups", ids, [1, 3]);
        """)


def test_another_grouping_replaces_the_asset_groups(assert_js):
    assert_js(LOAD_MAP_INIT + LEAFLET_LAYERS_STAND_IN + """
        showAssetGroups(map, cluster, markers, [{label: "Sites", assetIds: [1]}]).remove();
        eq("nothing of the first grouping is left on the map", [layers.size, handlers.size], [0, 0]);
        showAssetGroups(map, cluster, markers, [{label: "Client", assetIds: [2]}]);
        eq("only the new groups count", shown, ["battery"]);
        """)


def test_previewing_an_asset_group_leaves_the_picks_alone(assert_js):
    assert_js(LOAD_MAP_INIT + LEAFLET_LAYERS_STAND_IN + """
        const control = showAssetGroups(map, cluster, markers, [
            {label: "Sites", assetIds: [1]}, {label: "Batteries", assetIds: [2]}]);
        pick(control, "Batteries", false);
        control.preview(1);
        eq("only the previewed group is shown, though it is not picked", shown, ["battery"]);
        eq("copies of the old markers and lines fade out", copies.size, 2);
        animations.forEach((animation) => animation.onfinish?.());
        eq("the copies are gone after the fade", copies.size, 0);
        reducedMotion = true;
        control.preview(null);
        eq("the picked group is back", shown, ["site"]);
        eq("no fade for who prefers less motion", copies.size, 0);
        """)


def test_hovering_a_tile_previews_its_group_after_a_moment(assert_js):
    assert_js(LOAD_MAP_INIT + """
        // Timers which run when we say so
        let pending = null;
        globalThis.setTimeout = (callback) => { pending = callback; return 1; };
        globalThis.clearTimeout = () => { pending = null; };
        const wait = () => { pending?.(); pending = null; };
        const tile = (groupIndex) => ({
            dataset: {groupIndex}, handlers: {},
            addEventListener(type, handler) { this.handlers[type] = handler; },
        });
        const tiles = [tile("0"), tile("1")], previews = [];
        previewAssetGroupsOnHover(tiles, (i) => previews.push(i));
        tiles[0].handlers.pointerenter({pointerType: "mouse"});
        tiles[0].handlers.pointerleave();
        tiles[1].handlers.pointerenter({pointerType: "mouse"});
        wait();
        eq("a tile the mouse merely crossed is skipped", previews, [1]);
        tiles[1].handlers.pointerleave();
        wait();
        eq("leaving the tiles ends the preview", previews, [1, null]);
        tiles[0].handlers.pointerenter({pointerType: "touch"});
        wait();
        eq("a touch previews nothing", previews, [1, null]);
        """)
