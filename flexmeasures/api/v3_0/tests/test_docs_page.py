"""Tests for the page with the API documentation (Swagger UI)."""


def test_docs_page_follows_the_ui_theme(client):
    """The scripts that apply the user's theme are in the head, so before the page is painted, and in order."""
    response = client.get("/api/v3_0/docs/")
    assert response.status_code == 200
    head = response.text.split("</head>")[0]
    assert 0 < head.index("js/theme.js") < head.index("js/swagger-theme.js")


def test_docs_page_assets_are_left_alone(client):
    """Only the page itself gets the theme scripts, not the other files that Swagger UI serves."""
    for path in ("swagger-ui.css", "oauth2-redirect.html"):
        response = client.get(f"/api/v3_0/docs/{path}")
        assert response.status_code == 200
        assert b"swagger-theme.js" not in response.get_data()
