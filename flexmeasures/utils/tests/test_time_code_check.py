"""ci/check_time_code.py finds code that depends on the timezone of the server's operating system, and rounding that fails when the clocks change."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "ci" / "check_time_code.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("check_time_code", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "code, called",
    [
        # The timezone of the server's operating system
        ("datetime.now()", "now"),
        ("dt.datetime.now(tz=None)", "now"),
        ("date.today()", "today"),
        ("pd.Timestamp.now().tz_localize('UTC')", "now"),
        ("datetime.fromtimestamp(seconds)", "fromtimestamp"),
        ("naturaltime(user.last_login_at)", "naturaltime"),
        ("naive_utc_from(dt).astimezone(local_tz)", "astimezone"),
        ("dt.replace(tzinfo=None).timestamp()", "timestamp"),
        ("server_now().astimezone()", "astimezone"),
        # Rounding with pandas
        ("start.floor(resolution)", "floor"),
        ("start.ceil('15min')", "ceil"),
        ("pd.Timestamp(start).round(frequency)", "round"),
        ("start.round(pd.Timedelta(minutes=15))", "round"),
        ("df['event_start'].dt.floor(freq='h')", "floor"),
        ("start.tz_convert('UTC').tz_convert(sensor.timezone).floor('h')", "floor"),
        ("start.tz_convert(sensor.timezone).floor('h')", "floor"),
    ],
)
def test_flags(script, code, called):
    (problem,) = script.check(f"value = 1\nother = {code}\n", "module.py")
    assert problem.startswith(f"module.py:2: `{called}` ")


@pytest.mark.parametrize(
    "code",
    [
        "datetime.now(timezone.utc)",
        "datetime.now(tz=get_timezone())",
        "server_now()",
        "func.now()",
        "pd.Timestamp.now('UTC')",
        "datetime.fromtimestamp(seconds, tz=dt.tzinfo)",
        "naturaltime(user.last_login_at, when=now)",
        "naive_utc_from(dt).replace(tzinfo=timezone.utc).astimezone(local_tz)",
        "server_now().astimezone(local_tz)",
        "event_start.timestamp()",
        # Rounding in UTC, without a timezone, or a duration
        "floor_to_resolution(start, resolution)",
        "start.tz_convert('UTC').floor('h')",
        "df['event_start'].dt.tz_convert(timezone.utc).dt.floor('h')",
        "pd.Timestamp.now('UTC').floor('h')",
        "start.tz_localize(None).floor(freq)",
        "pd.Timedelta(duration).ceil('h')",
        # Rounding numbers
        "series.round(3)",
        "series.round(self.round_to_decimals)",
        "round(value, 2)",
        "np.floor(steps)",
        "np.ceil(duration / resolution)",
    ],
)
def test_lets_pass(script, code):
    assert script.check(f"value = {code}\n", "module.py") == []


@pytest.mark.parametrize(
    "code, allowed",
    [
        ("day = date.today()  # time-code-ok: names a file", True),
        ("# time-code-ok: names a file\nday = date.today()", True),
        ("# time-code-ok: names a file,\n# in this folder\nday = date.today()", True),
        ("day = (\n    date\n    .today()  # time-code-ok: names a file\n)", True),
        # Without a reason, or with a comment on another line
        ("day = date.today()  # time-code-ok:", False),
        ("day = date.today()  # time-code-ok", False),
        ("a = 1  # time-code-ok: names a file\nday = date.today()", False),
        ("# time-code-ok: names a file\na = 1\nday = date.today()", False),
    ],
)
def test_comment_with_a_reason(script, code, allowed):
    assert (script.check(code, "module.py") == []) is allowed


def test_exit_status_and_output(script, tmp_path, capsys):
    good, bad = tmp_path / "good.py", tmp_path / "bad.py"
    good.write_text("now = server_now()\n")
    bad.write_text("now = datetime.now()\nstart = (\n    now\n    .floor('h')\n)\n")
    assert script.main([str(good)]) == 0
    assert capsys.readouterr().err == ""
    assert script.main([str(good), str(bad)]) == 1
    errors = capsys.readouterr().err
    assert f"{bad}:1: `now` " in errors
    assert f"{bad}:4: `floor` " in errors
    assert "# time-code-ok: <reason>" in errors
