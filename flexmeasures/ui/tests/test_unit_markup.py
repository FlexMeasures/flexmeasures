"""Check how the UI shows the unit of a sensor."""

from pathlib import Path

from flask import get_template_attribute

FLEXMEASURES = Path(__file__).resolve().parents[2]
EXPLANATION = (
    "A sensor recording numbers rather than physical or economical quantities."
)


def test_a_dimensionless_unit_is_explained_in_one_place_per_language():
    """Our templates share the macro `unit_html`, and our scripts share `unitHtml`, and both say the same."""
    markup = f'<span title="{EXPLANATION}">dimensionless</span>'
    found = {
        str(path.relative_to(FLEXMEASURES)): path.read_text().count(EXPLANATION)
        for pattern in ("*.html", "*.js", "*.py")
        for path in FLEXMEASURES.rglob(pattern)
        if "tests" not in path.parts and EXPLANATION in path.read_text()
    }
    assert found == {"ui/templates/_macros.html": 1, "ui/static/js/ui-utils.js": 1}
    for path in found:
        assert markup in (FLEXMEASURES / path).read_text()


def test_unit_macro(app):
    """An empty unit is explained, and any other unit is shown as text."""
    with app.test_request_context():
        unit_html = get_template_attribute("_macros.html", "unit_html")
        assert EXPLANATION in unit_html("")
        assert unit_html("EUR/MWh") == "EUR/MWh"
        assert unit_html("<b>kW</b>") == "&lt;b&gt;kW&lt;/b&gt;"
