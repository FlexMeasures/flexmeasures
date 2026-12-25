"""Tests for flexmeasures/ui/static/js/flex-group-utils.js, used by the flex-model editor for the `group` field."""


def test_reading_memberships(assert_js):
    assert_js("""
        import { groupMemberships, namesGroupAsset } from "/js/flex-group-utils.js";
        const one = {asset: 7};
        const several = [{asset: 7, share: "1/3"}, {sensor: 8, share: "1/3"}];
        eq("one group", groupMemberships(one), [one]);
        eq("several groups", groupMemberships(several), several);
        eq("an unset field", [null, undefined, "Not Set", []].map(groupMemberships), [[], [], [], []]);
        eq("one group is named", namesGroupAsset(one, 7), true);
        eq("one of several is named", namesGroupAsset(several, "7"), true);
        eq("a sensor is no asset", namesGroupAsset(several, 8), false);
        eq("an unset field names none", namesGroupAsset("Not Set", 7), false);
        """)


def test_joining_and_leaving_groups(assert_js):
    """One group is stored as a plain reference, as before groups could be listed, and more as a list."""
    assert_js("""
        import { joinGroup, leaveGroup } from "/js/flex-group-utils.js";
        const one = joinGroup("Not Set", "asset", 7);
        eq("the first group is not wrapped in a list", one, {asset: 7});
        const two = joinGroup(one, "sensor", 8);
        eq("a second group makes a list", two, [{asset: 7}, {sensor: 8}]);
        eq("without changing the value it was given", one, {asset: 7});
        eq("a group is not joined twice", joinGroup(two, "asset", 7), two);
        eq("an asset and a sensor with the same ID are two groups", joinGroup(one, "sensor", 7), [{asset: 7}, {sensor: 7}]);
        eq("leaving all but one unwraps it", leaveGroup(two, 0), {sensor: 8});
        eq("leaving the last one unsets the field", leaveGroup(one, 0), null);
        const deleted = [{asset: 7}, {sensor: null, share: "1/3"}];
        eq("a picked sensor replaces a deleted one, and keeps its share",
           joinGroup(deleted, "sensor", 9), [{asset: 7}, {sensor: 9, share: "1/3"}]);
        eq("an asset does not", joinGroup({sensor: null}, "asset", 9), [{sensor: null}, {asset: 9}]);
        """)


def test_setting_shares(assert_js):
    assert_js("""
        import { setGroupShare } from "/js/flex-group-utils.js";
        eq("a share on the only group", setGroupShare({asset: 7}, 0, " 50% "), {asset: 7, share: "50%"});
        const two = [{asset: 7, share: "1/3"}, {asset: 8}];
        eq("a share on one of several", setGroupShare(two, 1, "1/3"), [{asset: 7, share: "1/3"}, {asset: 8, share: "1/3"}]);
        eq("without a share, the device counts in full", setGroupShare(two, 0, ""), [{asset: 7}, {asset: 8}]);
        eq("the value given is left alone", two, [{asset: 7, share: "1/3"}, {asset: 8}]);
        """)
