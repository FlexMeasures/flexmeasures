"""Tests for flexmeasures/ui/static/js/listings.js, the user and asset listings shared by several pages."""


def test_user_rows_escape_names_and_say_whether_users_are_active(assert_js):
    assert_js("""
        import { userRow } from "/js/listings.js";
        const row = userRow({
            id: 4, username: "<b>Ada</b>", email: "ada@example.org", account: {id: 2, name: "Org"},
            flexmeasures_roles: ["account-admin"], last_login_at: null, last_seen_at: null,
            timezone: "Europe/Amsterdam", active: false,
        });
        check("names are escaped", !row.user.includes("<b>"), row.user);
        check("roles are in plain words", row.roles.includes("Organisation admin"), row.roles);
        check("users who never logged in say so", row.lastLogin.includes("Never"), row.lastLogin);
        check("inactive users say so", row.active.includes("Inactive"), row.active);
        eq("a row leads to the user", row.url, "/users/4");
        """)


def test_listings_leave_out_the_organisation_on_its_own_page(assert_js):
    assert_js("""
        import { userColumns, assetColumns } from "/js/listings.js";
        const titles = (columns) => columns.map((column) => column.title);
        check("the user listing shows the organisation", titles(userColumns()).includes("Organisation"));
        check("an organisation's own user listing does not", !titles(userColumns({showOrganisation: false})).includes("Organisation"));
        check("an organisation's own asset listing does not", !titles(assetColumns({showOrganisation: false})).includes("Organisation"));
        eq("each listing starts with the ID", [userColumns()[0].name, assetColumns()[0].name], ["id", "id"]);
        """)


def test_asset_rows_show_type_icons_and_escape_names(assert_js):
    assert_js("""
        import { assetRow, locationHtml } from "/js/listings.js";
        const asset = {id: 8, name: "<i>PV</i>", generic_asset_type: {name: "solar"}, owner: null, latitude: 51.95, longitude: 4.15, sensors: [1, 2]};
        const row = assetRow(asset, {solar: "/icons/sun.svg"});
        check("names are escaped", !row.name.includes("<i>PV"), row.name);
        check("the type's icon is shown", row.name.includes('src="/icons/sun.svg"'), row.name);
        check("a type without an icon gets the fallback", assetRow(asset).name.includes("question-circle.svg"));
        check("an asset without organisation is public", row.owner.includes("Public"));
        eq("sensors are counted", row.num_sensors, 2);
        check("coordinates are rounded", locationHtml(51.95, 4.15).includes("51.9500, 4.1500"));
        check("no location shows a dash", locationHtml(null, 4).includes("—"));
        """)
