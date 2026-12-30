"""Find what our templates and scripts put into HTML without escaping it, for test_html_escaping.py."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

UI = Path(__file__).resolve().parents[1]

# Places that render a string as HTML; the first group is empty, as what they render starts right after the match.
SINK = re.compile(
    r"\.(?:innerHTML|outerHTML)\s*\+?=(?!=)"
    r"|\.insertAdjacentHTML\(\s*[^,()]+,"
    r"|\.html\((?!\s*\))"
    r"|\.(?:append|prepend|before|after)\((?=\s*[`\"']\s*<)"
    r"|\.(?:bindPopup|bindTooltip|setPopupContent|setTooltipContent)\("
    r"|\bdocument\.write(?:ln)?\("
)
TOAST = re.compile(r"\bshowToast\(")
HTML_OPTION = re.compile(r"\bhtml\s*:\s*true\b")
TAG = re.compile(r"<\/?[a-zA-Z][^<]*")
JINJA = re.compile(r"\{#.*?#\}|\{%.*?%\}|\{\{.*?\}\}", re.DOTALL)
COMMENT = re.compile(r"<!--.*?-->|/\*.*?\*/|(?<![:\"'`\\\w/])//[^\n]*", re.DOTALL)

# A column of a DataTables table, which renders the cells in it as HTML, unless the column says how to render them.
COLUMN = re.compile(r"\{\s*data:\s*[\"'](\w+)[\"'][^{}]*\}")

# Calls that make any value safe to put in HTML, that can only give a number,
# or that build HTML themselves (by our convention, their name ends in Html), in which case what they put into it is checked there.
SAFE_CALL = re.compile(
    r"(?:escapeHtml|esc|Number|parseInt|encodeURIComponent|[a-z]\w*Html)\("
)
SAFE_VALUE = re.compile(r"(?:[\d\s.]+|null|undefined|true|false)$")


def blank(match: re.Match) -> str:
    """Replace a match by spaces, keeping its line breaks, or by zeros if it is a value that Jinja fills in (and escapes)."""
    filler = "0" if match.group().startswith("{{") else " "
    return re.sub(r"[^\n]", filler, match.group())


def only_scripts(text: str) -> str:
    """Blank out what is outside the script elements of a template, as Jinja escapes what it fills in there."""
    result, end = "", 0
    for script in re.finditer(r"<script[^>]*>(.*?)</script>", text, re.DOTALL):
        result += re.sub(r"[^\n]", " ", text[end : script.start(1)]) + script.group(1)
        end = script.end(1)
    return result + re.sub(r"[^\n]", " ", text[end:])


def scripts() -> Iterator[tuple[str, str]]:
    """Give the path and the text of each of our own templates and scripts, with Jinja and comments blanked out."""
    for folder, pattern in (("templates", "*.html"), ("static/js", "*.js")):
        for path in sorted((UI / folder).rglob(pattern)):
            text = JINJA.sub(blank, path.read_text())
            if path.suffix == ".html":
                text = only_scripts(text)
            yield str(path.relative_to(UI)), COMMENT.sub(blank, text)


def skip_string(text: str, start: int) -> int:
    """Give the position after the string or template literal that starts here."""
    quote, i = text[start], start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == quote:
            return i + 1
        elif quote == "`" and text.startswith("${", i):
            i = skip_expression(text, i + 2, "}") + 1
        elif quote != "`" and text[i] == "\n":
            return i  # an apostrophe in plain text, rather than a string
        else:
            i += 1
    return i


def skip_expression(text: str, start: int, stops: str) -> int:
    """Give the position of the first of the given characters that is not inside brackets, a string or a comment."""
    depth, i = 0, start
    while i < len(text):
        char = text[i]
        if depth == 0 and char in stops:
            return i
        if char in "`'\"":
            i = skip_string(text, i)
            continue
        if text.startswith("//", i):
            i = text.find("\n", i) if "\n" in text[i:] else len(text)
            continue
        if text.startswith("/*", i):
            i = text.find("*/", i) + 2
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth < 0:
                return i
        i += 1
    return i


def split_top_level(expression: str, separators: str) -> list[str]:
    """Split an expression on any of the given characters, where they are not inside brackets or a string."""
    parts, start = [], 0
    while True:
        end = skip_expression(expression, start, separators)
        parts.append(expression[start:end])
        if end >= len(expression):
            return parts
        start = end + 1


def interpolations(literal: str) -> list[tuple[int, str]]:
    """Give the position and the text of each expression in a template literal."""
    found, i = [], 1
    while i < len(literal) - 1:
        if literal[i] == "\\":
            i += 2
        elif literal.startswith("${", i):
            end = skip_expression(literal, i + 2, "}")
            found.append((i + 2, literal[i + 2 : end]))
            i = end + 1
        else:
            i += 1
    return found


def template_literals(text: str, offset: int = 0) -> Iterator[tuple[int, str]]:
    """Give the position and the text of each template literal, including those inside another one."""
    i = 0
    while i < len(text):
        if text[i] == "`":
            end = skip_string(text, i)
            yield offset + i, text[i:end]
            for position, expression in interpolations(text[i:end]):
                yield from template_literals(expression, offset + i + position)
            i = end
        elif text[i] in "'\"":
            i = skip_string(text, i)
        else:
            i += 1


def unescaped(expression: str) -> list[str]:
    """Give the parts of an expression that would be put into HTML as they are.

    Strings, numbers and calls that escape are fine, and a choice between two values is as safe as both of them.
    """
    expression = " ".join(expression.split()).strip()
    while (
        expression.startswith("(")
        and skip_expression(expression, 1, ")") == len(expression) - 1
    ):
        expression = expression[1:-1].strip()
    if not expression or SAFE_VALUE.match(expression):
        return []
    condition = split_top_level(
        expression.replace("?.", "\0.").replace("??", "\1\1"), "?"
    )
    if len(condition) > 1:
        rest = "?".join(condition[1:])
        depth, i = 0, 0
        while i < len(rest):
            i = skip_expression(rest, i, "?:")
            if i >= len(rest):
                break
            depth += 1 if rest[i] == "?" else -1
            if depth < 0:
                break
            i += 1
        back = lambda s: s.replace("\0.", "?.").replace("\1\1", "??")  # noqa: E731
        return unescaped(back(rest[:i])) + unescaped(back(rest[i + 1 :]))
    for operator in ("+", "||", "??"):
        parts = split_top_level(expression, operator[0])
        if len(parts) > 1:
            return [u for part in parts if part.strip() for u in unescaped(part)]
    if expression[0] in "'\"" and skip_string(expression, 0) == len(expression):
        return []
    if expression[0] == "`" and skip_string(expression, 0) == len(expression):
        return [u for _, part in interpolations(expression) for u in unescaped(part)]
    call = SAFE_CALL.match(expression)
    if call and skip_expression(expression, call.end(), ")") == len(expression) - 1:
        return []
    return [expression]


def unescaped_in_html(text: str) -> list[tuple[int, str]]:
    """Give the line and the expression of everything that goes into HTML unescaped.

    That covers what is rendered as HTML directly, toasts that are asked to render HTML, the cells of tables,
    and any string with a tag in it, wherever it is built.
    """
    found: set[tuple[int, str]] = set()

    def note(position: int, expression: str):
        line = text.count("\n", 0, position) + 1
        found.update((line, part) for part in unescaped(expression))

    for sink in SINK.finditer(text):
        stops = ";" if sink.group().endswith("=") else ","
        note(sink.start(), text[sink.end() : skip_expression(text, sink.end(), stops)])
    for toast in TOAST.finditer(text):
        arguments = text[toast.end() : skip_expression(text, toast.end(), ")")]
        if HTML_OPTION.search(arguments):
            note(toast.start(), split_top_level(arguments, ",")[0])
    columns = {c.group(1) for c in COLUMN.finditer(text) if "render" not in c.group()}
    if columns:
        # Rows are built as `this.name = ...;`, or as `name: ...,` on a line of its own.
        names = "|".join(sorted(columns))
        for cell in re.finditer(
            rf"\bthis\.(?:{names})\s*=(?!=)|^\s*(?:{names}):", text, re.MULTILINE
        ):
            stops = ";" if cell.group().endswith("=") else ","
            note(
                cell.end(),
                text[cell.end() : skip_expression(text, cell.end(), stops)],
            )
    for position, literal in template_literals(text):
        if TAG.search(re.sub(r"\$\{.*?\}", "", literal, flags=re.DOTALL)):
            note(position, literal)
    # A string with a tag in it, to which something is added: 'Hello <b>' + name
    for string in re.finditer(r"""(["'])(?:(?!\1)[^\\\n]|\\.)*\1\s*\+(?!=)""", text):
        if TAG.search(string.group()):
            end = skip_expression(text, string.end(), "+;,?:")
            note(string.start(), text[string.end() : end])
    return sorted(found)
