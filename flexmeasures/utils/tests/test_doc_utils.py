from flexmeasures.utils.doc_utils import DOCS_SEARCH_PATH, rst_to_openapi


def test_rst_to_openapi_preserves_cron_wildcards():
    assert rst_to_openapi("0 6 * * *") == "0 6 * * *"


def test_rst_to_openapi_preserves_italic_emphasis():
    """Italics already are Markdown, so they pass through untouched."""
    assert rst_to_openapi("Use *italic* text.") == "Use *italic* text."


def test_rst_to_openapi_preserves_bold():
    """Bold already is Markdown, so it passes through untouched."""
    assert rst_to_openapi("Use **bold** text.") == "Use **bold** text."


def test_rst_to_openapi_converts_code_to_markdown_code_span():
    assert (
        rst_to_openapi("Use ``flexmeasures add report``.")
        == "Use `flexmeasures add report`."
    )


def test_rst_to_openapi_converts_external_hyperlink_to_markdown_link():
    assert (
        rst_to_openapi(
            "see `the S2 standard <https://docs.s2standard.org>`_ for details"
        )
        == "see [the S2 standard](https://docs.s2standard.org) for details"
    )


def test_rst_to_openapi_converts_ref_to_markdown_link():
    assert (
        rst_to_openapi("see :ref:`some section` for details")
        == f"see [the docs]({DOCS_SEARCH_PATH}some+section) for details"
    )


def test_rst_to_openapi_converts_titled_ref_to_markdown_link():
    assert (
        rst_to_openapi("see :ref:`section A <anchor>` for details")
        == f"see [section A]({DOCS_SEARCH_PATH}section+A) for details"
    )


def test_rst_to_openapi_keeps_abbreviation_expansion_visible():
    assert (
        rst_to_openapi("For :abbr:`PV (photovoltaic solar panels)` curtailment")
        == "For PV (photovoltaic solar panels) curtailment"
    )


def test_rst_to_openapi_converts_math_power_to_plain_text():
    assert (
        rst_to_openapi("an efficiency of :math:`0.95^{1/24} = 0.997865`.")
        == "an efficiency of 0.95^(1/24) = 0.997865."
    )


def test_rst_to_openapi_removes_footnote_references():
    assert rst_to_openapi("set this to reference your sensor. [#minimum_overlap]_") == (
        "set this to reference your sensor."
    )


def test_rst_to_openapi_emits_no_html():
    """OpenAPI descriptions must be pure Markdown, without any HTML tags."""
    text = rst_to_openapi(
        "See :ref:`the docs <anchor>`, `the S2 standard <https://docs.s2standard.org>`_, "
        "``some command``, **bold**, *italic*, :abbr:`PV (photovoltaic)` and "
        ":math:`0.95^{1/24}`. [#note]_"
    )
    assert "<" not in text
    assert ">" not in text
