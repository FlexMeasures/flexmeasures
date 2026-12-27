#!/usr/bin/env python
"""Check for time code that works on a developer's machine and in CI, but fails elsewhere or when the clocks change.

Tests rarely catch either of these, as CI and our Docker image run in UTC, and the clocks change only twice a year:

1. Code that depends on the timezone of the server's operating system:
   `datetime.now()`, `date.today()` or `datetime.fromtimestamp(...)` without a timezone,
   humanize's `naturaltime(...)` without `when=`,
   and `astimezone(...)` or `timestamp()` on a datetime without a timezone, such as one from `naive_utc_from`.
2. Rounding a time with pandas' own `floor`, `ceil` or `round`.
   In a region's timezone, pandas raises an error for times in the hour that occurs twice, when the clocks go back.
   Use `floor_to_resolution` or `ceil_to_resolution` (see flexmeasures/utils/time_utils.py), or round in UTC.

The script reads the code with `ast`, so it needs no app and no installed packages, but it cannot tell which timezone a variable has.
Where a line is fine as it is, say why in a comment on that line, or right above it:

    floored = index.floor("h")  # time-code-ok: this index has no timezone

Usage: python ci/check_time_code.py FILE [FILE ...]
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ALLOWED = re.compile(r"#\s*time-code-ok:\s*\S")
CONVERSIONS = ("astimezone", "tz_convert", "tz_localize")

NOW = "uses the timezone of the server's operating system; pass a timezone, or use `server_now()`"
FROM_TIMESTAMP = "converts to the timezone of the server's operating system; pass a timezone with `tz=`"
NATURALTIME = (
    "takes a datetime without a timezone to be in the timezone of the server's operating system;"
    " pass the time to compare with, such as `when=naive_utc_from(server_now())`"
)
NAIVE = (
    "takes a datetime without a timezone to be in the timezone of the server's operating system;"
    " first say which timezone it is in, such as with `.replace(tzinfo=timezone.utc)`"
)
TO_SYSTEM = (
    "converts to the timezone of the server's operating system; pass a timezone"
)
ROUNDING = (
    "fails on times in the hour that occurs twice, when the clocks go back;"
    " use `floor_to_resolution` or `ceil_to_resolution` from flexmeasures.utils.time_utils, or round in UTC"
)


def name_of(node: ast.AST) -> str:
    """The last part of a dotted name, or of the name of what is called: `Timestamp` for both `pd.Timestamp` and `pd.Timestamp(start)`."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def arguments(call: ast.Call) -> list[ast.expr]:
    return call.args + [keyword.value for keyword in call.keywords]


def is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def is_utc(node: ast.expr) -> bool:
    """Whether this names UTC, such as `"UTC"`, `timezone.utc`, `pytz.UTC` or `ZoneInfo("UTC")`."""
    if isinstance(node, ast.Call) and node.args:
        node = node.args[0]
    name = node.value if isinstance(node, ast.Constant) else name_of(node)
    return str(name).upper() == "UTC"


def is_naive(node: ast.expr) -> bool:
    """Whether this is clearly a datetime without a timezone."""
    if not isinstance(node, ast.Call):
        return False
    if name_of(node) == "replace":
        return any(k.arg == "tzinfo" and is_none(k.value) for k in node.keywords)
    return name_of(node) in ("naive_utc_from", "utcnow", "utcfromtimestamp")


def is_safe_to_round(node: ast.expr) -> bool:
    """Whether this is clearly a time in UTC, a time without a timezone, or a duration.

    Follows a chain such as `df["event_start"].dt.tz_convert("UTC").dt` back to the last call that sets the timezone.
    """
    while True:
        if isinstance(node, ast.Call):
            if name_of(node) in ("Timedelta", "to_timedelta"):
                return True
            if any(is_utc(argument) for argument in arguments(node)):
                return True
            if name_of(node) in CONVERSIONS:
                return any(is_none(argument) for argument in arguments(node))
            node = node.func
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        else:
            return False


def is_duration(node: ast.expr) -> bool:
    """Whether this looks like something to round a time to, rather than a number of decimals."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    return bool(re.search("timedelta|resolution|freq|duration", name_of(node).lower()))


def find_problem(call: ast.Call) -> str | None:
    """Describe what is wrong with a call, if anything."""
    name, given = name_of(call), arguments(call)
    if name == "naturaltime":
        if len(call.args) < 5 and not any(k.arg == "when" for k in call.keywords):
            return NATURALTIME
        return None
    if not isinstance(call.func, ast.Attribute):
        return None

    value = call.func.value
    if name_of(value) in ("datetime", "date", "dt", "Timestamp"):
        if name in ("now", "today") and all(is_none(argument) for argument in given):
            return NOW
        if name == "fromtimestamp" and name_of(value) != "Timestamp":
            if all(is_none(argument) for argument in given[1:]):
                return FROM_TIMESTAMP
    if name == "astimezone" and all(is_none(argument) for argument in given):
        return TO_SYSTEM
    if name in ("astimezone", "timestamp") and is_naive(value):
        return NAIVE
    if (
        name in ("floor", "ceil", "round")
        and given
        and (name != "round" or is_duration(given[0]))
        and name_of(value) not in ("np", "numpy", "math")
        and not is_safe_to_round(value)
    ):
        return ROUNDING
    return None


def is_allowed(call: ast.Call, lines: list[str]) -> bool:
    """Whether a comment on the lines of the call, or in the comment right above it, gives a reason."""
    first = call.lineno - 1
    while first > 0 and lines[first - 1].lstrip().startswith("#"):
        first -= 1
    return any(ALLOWED.search(line) for line in lines[first : call.end_lineno])


def check(source: str, path: str) -> list[str]:
    """Return a description of each problem in the code, or an empty list if there is none."""
    lines = source.splitlines()
    problems = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.Call) and (problem := find_problem(node)):
            if not is_allowed(node, lines):
                # In a chain of calls over several lines, name the line of this one
                line = node.func.end_lineno or node.lineno
                problems.append((line, f"{path}:{line}: `{name_of(node)}` {problem}."))
    return [problem for _, problem in sorted(problems)]


def main(paths: list[str]) -> int:
    problems = [
        problem
        for path in paths
        for problem in check(Path(path).read_text(encoding="utf-8"), path)
    ]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "If a line is fine as it is, say why in a comment: `# time-code-ok: <reason>`. See ci/check_time_code.py.",
            file=sys.stderr,
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
