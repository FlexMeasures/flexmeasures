"""Tests for flexmeasures/ui/static/js/listing-table.js, which the listings of organisations, assets and users share."""


def test_listing_api_url_asks_for_the_page_dataTables_wants(assert_js):
    assert_js("""
        import { listingApiUrl } from "/js/listing-table.js";
        const request = {
            start: 20, length: 10,
            search: {value: "R&D #1"},
            order: [{column: 1, dir: "desc"}],
            columns: [{name: "id"}, {name: "username"}],
        };
        const url = new URL(listingApiUrl("/api/v3_0/users", request, {include_inactive: false, depth: null}), "http://x");
        eq("the endpoint", url.pathname, "/api/v3_0/users");
        eq("the third page", url.searchParams.get("page"), "3");
        eq("of ten records", url.searchParams.get("per-page"), "10");
        eq("the search terms survive the URL", url.searchParams.get("filter"), "R&D #1");
        eq("sorted by the API field the column names", url.searchParams.get("sort-by"), "username");
        eq("in the requested direction", url.searchParams.get("sort-dir"), "desc");
        eq("further parameters are passed", url.searchParams.get("include_inactive"), "false");
        eq("parameters without a value are left out", url.searchParams.has("depth"), false);
        """)


def test_listing_api_url_leaves_out_what_is_not_asked_for(assert_js):
    assert_js("""
        import { listingApiUrl } from "/js/listing-table.js";
        const url = new URL(listingApiUrl("/api/v3_0/accounts", {
            start: 0, length: 25, search: {value: ""},
            order: [{column: 0, dir: "asc"}],
            columns: [{name: ""}],
        }), "http://x");
        eq("the first page", url.searchParams.get("page"), "1");
        eq("no empty search", url.searchParams.has("filter"), false);
        eq("no sorting by a column that names no API field", url.searchParams.has("sort-by"), false);
        """)


def test_role_labels_are_plain_words(assert_js):
    """Internal role names are not shown to users."""
    assert_js("""
        import { roleLabel } from "/js/listing-table.js";
        eq("organisation admin", roleLabel("account-admin"), "Organisation admin");
        eq("member", roleLabel("account-member"), "Member");
        eq("admin", roleLabel("admin"), "Admin");
        eq("a role we have no label for is spelled out", roleLabel("account-auditor"), "Organisation auditor");
        eq("with separators read as spaces", roleLabel("site_planner"), "Site planner");
        """)


def test_initials(assert_js):
    assert_js("""
        import { initials } from "/js/listing-table.js";
        eq("first and last name", initials("Ada Lovelace"), "AL");
        eq("first and last of several names", initials("Bram de Vries"), "BV");
        eq("one name", initials("seita"), "S");
        eq("letters outside ASCII", initials("Esra Yılmaz"), "EY");
        eq("words without letters or digits are skipped", initials("Harbour & Sons"), "HS");
        eq("no name", initials(""), "?");
        """)


def test_avatars_keep_their_colour_and_escape_names(assert_js):
    assert_js("""
        import { avatarHtml, avatarHue } from "/js/listing-table.js";
        eq("the same ID gets the same hue", avatarHue(7), avatarHue(7));
        check("neighbouring IDs get different hues", Math.abs(avatarHue(7) - avatarHue(8)) > 30);
        check("hues lie on the colour wheel", [1, 2, 99, 12345].every((id) => avatarHue(id) >= 0 && avatarHue(id) < 360));
        const html = avatarHtml("<img src=x>", 1);
        check("a name cannot inject markup", !html.includes("<img"), html);
        """)


def test_badges_and_organisations_escape_names(assert_js):
    assert_js("""
        import { badgesHtml, organisationHtml } from "/js/listing-table.js";
        check("badges escape their labels", !badgesHtml(["<b>x</b>"]).includes("<b>"));
        check("no labels show a dash", badgesHtml([]).includes("—"));
        // Built from parts, as the test runs inline in a script element, which a literal closing tag would end.
        const tag = "scr" + "ipt";
        const link = organisationHtml({id: 3, name: `<${tag}>x</${tag}>`});
        check("organisation links escape names", !link.includes(`<${tag}>`), link);
        check("organisation links lead to the organisation", link.includes('href="/accounts/3"'), link);
        check("a record without organisation is public", organisationHtml(null).includes("Public"));
        """)


def test_api_times_without_offset_are_utc(assert_js):
    """Regression test: login times were read as local time, so a login a minute ago showed as an hour ago in Amsterdam."""
    assert_js(
        """
        import { parseApiTime } from "/js/listing-table.js";
        eq("a time without offset is UTC", parseApiTime("2026-12-15T09:37:57.187507").toISOString(), "2026-12-15T09:37:57.187Z");
        eq("a time with an offset keeps it", parseApiTime("2026-12-15T10:37:57+01:00").toISOString(), "2026-12-15T09:37:57.000Z");
        eq("a time in Zulu keeps it", parseApiTime("2026-12-15T09:37:57Z").toISOString(), "2026-12-15T09:37:57.000Z");
        eq("no time", parseApiTime(null), null);
        eq("no valid time", parseApiTime("soon"), null);
        """,
        # Away from UTC, as a time read as local would equal UTC there.
        timezone="Europe/Amsterdam",
    )


def test_count_text(assert_js):
    assert_js("""
        import { countText } from "/js/listing-table.js";
        const noun = {one: "user", many: "users"};
        eq("all records", countText(5, 5, noun), "5 users");
        eq("one record", countText(1, 1, noun), "1 user");
        eq("no records", countText(0, 0, noun), "0 users");
        eq("while a search narrows them down", countText(2, 5, noun), "2 of 5 users");
        """)
