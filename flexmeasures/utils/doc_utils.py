import re
from urllib.parse import quote_plus

DOCS_SEARCH_PATH = "/ui/static/documentation/html/search.html?q="


def rst_to_openapi(text: str) -> str:
    """
    Convert a string with RST markup to Markdown, for OpenAPI descriptions.

    OpenAPI descriptions are rendered as Markdown by SwaggerUI, and converted
    from Markdown to RST by sphinxcontrib-openapi (via sphinx-mdinclude) when
    building the docs. They must therefore not contain HTML: since mistune 3.4,
    sphinx-mdinclude mangles inline HTML into RST with unbalanced backquotes,
    which fails the docs build. Single backquotes already are Markdown code
    spans and pass through untouched.

    - Replaces ``:ref:`to some section``` with a Markdown link to the docs search
    - Replaces ``:ref:`section A <anchor>``` with a Markdown link labelled "section A"
    - Removes any RST footnote references like ``[#]_`` or ``[1]_`` or ``[label]_``
    - Converts external hyperlinks like ```text <url>`_`` to Markdown links:

      >>> rst_to_openapi("see `the S2 standard <https://docs.s2standard.org>`_ for details")
      'see [the S2 standard](https://docs.s2standard.org) for details'

    - Replaces ``:abbr:`X (Y)``` with "X (Y)", keeping the expansion visible
    - Converts ``:math:`base^{exp}``` to "base^(exp)" plain text
    - Converts inline code, in double backquotes, to single-backquote code spans
    - Leaves ``**bold**`` and ``*italic*`` untouched, as they already are Markdown
    - Converts ``:ref:`strings <with cross-references>``` to just strings
    """

    # Replace cross-references with a Markdown link to the docs search
    def ref_repl(match):
        content = match.group(1)

        m = re.match(r"(.*?)\s*<([^>]+)>", content)
        if m:
            title = m.group(1).strip()
            search_term = title
            link_text = title
        else:
            title = content.strip()
            search_term = title
            link_text = "the docs"
        url = DOCS_SEARCH_PATH + quote_plus(search_term)
        return f"[{link_text}]({url})"

    text = re.sub(r":ref:`([^`]+)`", ref_repl, text)

    # Remove footnote references
    text = re.sub(r"\s*\[[^\]]+?\]_", "", text)

    # Convert external hyperlinks `text <url>`_ to Markdown links
    text = re.sub(
        r"(?<!`)`([^`<]+?)\s*<(https?://[^>\s\\\"']+)>`__?",
        r"[\1](\2)",
        text,
    )

    # Handle abbreviations: Markdown has no abbr, so keep the expansion visible
    text = re.sub(r":abbr:`([^`]+)`", r"\1", text)

    # Handle math superscript: Markdown has no sup, so write powers as base^(exp)
    def math_repl(match):
        expr = match.group(1)

        # Pattern: base^{exp}, where base may include parentheses
        power_pattern = r"([A-Za-z0-9().+\-*/\s]+?)\s*\^\s*\{([^}]+)\}"

        return re.sub(power_pattern, r"\1^(\2)", expr)

    text = re.sub(r":math:`([^`]+)`", math_repl, text)

    # Handle code snippets: double backquotes become Markdown code spans
    text = re.sub(r"``(.*?)``", r"`\1`", text)

    # Boldface and italics already are Markdown, so leave **bold** and *italic* as they are.

    # Handle cross-references
    def ref_repl(match):
        content = match.group(1)
        # Case: "text <label>"
        if "<" in content and content.endswith(">"):
            visible, _label = content.rsplit("<", 1)
            return visible.strip()
        # Case: "label"
        return content.strip()

    text = re.sub(r":ref:`([^`]+)`", ref_repl, text)

    return text
