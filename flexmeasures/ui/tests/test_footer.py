import pytest
from flask import url_for


@pytest.mark.parametrize(
    "support_page, rel",
    [
        # a page on this site gets the referrer, so it can tell which page the user came from
        ("/support", "noopener"),
        # an external page does not
        ("https://support.example.com/flexmeasures", "noopener noreferrer"),
        # nor does a link that only looks like a path, but leads to another host
        ("//support.example.com", "noopener noreferrer"),
        ("/\\support.example.com", "noopener noreferrer"),
        # browsers drop tabs and newlines from a URL, so this is "//support.example.com"
        ("/\t/support.example.com", "noopener noreferrer"),
        ("/\n/support.example.com", "noopener noreferrer"),
    ],
)
def test_the_support_link_keeps_the_referrer_only_on_this_site(
    app, client, as_prosumer_user1, monkeypatch, support_page, rel
):
    monkeypatch.setitem(app.config, "FLEXMEASURES_SUPPORT_PAGE", support_page)
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_SIGNUP_PAGE", "https://signup.example.com"
    )

    page = client.get(url_for("flexmeasures_ui.dashboard_view"), follow_redirects=True)

    html = page.data.decode()
    support_link = html[html.index(f'href="{support_page}"') :].split(">", 1)[0]
    assert f'rel="{rel}"' in support_link
    # the other footer links are left as they are
    signup_link = html[html.index('href="https://signup.example.com"') :].split(">", 1)[
        0
    ]
    assert 'rel="noopener noreferrer"' in signup_link
