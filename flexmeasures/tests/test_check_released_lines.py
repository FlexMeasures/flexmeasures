"""ci/check_released_lines.py picks which releases to check, and keeps one issue for each release line that fails."""

from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "ci" / "check_released_lines.py"
CHECKS = [
    {"line": "1.0.x", "version": "1.0.5", "python": "3.10"},
    {"line": "1.0.x", "version": "1.0.5", "python": "3.12"},
]
TITLE = "A fresh pip install of FlexMeasures 1.0.x does not work"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("check_released_lines", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def release(requires_python: str, yanked: bool = False) -> list[dict]:
    return [{"requires_python": requires_python, "yanked": yanked}]


def test_latest_release_of_each_supported_line_is_checked(script):
    """Older lines, older releases, pre-releases and yanked releases are left out, and 1.0.10 is newer than 1.0.9."""
    releases = {
        "0.33.1": release(">=3.10,<3.13"),
        "1.0.9": release(">=3.10,<3.13"),
        "1.0.10": release(">=3.10,<3.13"),
        "1.2.1": release(">=3.11,<3.15"),
        "1.2.2": release(">=3.11,<3.15", yanked=True),
        "1.3.0rc1": release(">=3.11,<3.15"),
        "1.4.0": [],
    }
    assert script.list_checks(releases) == [
        {"line": "1.0.x", "version": "1.0.10", "python": "3.10"},
        {"line": "1.0.x", "version": "1.0.10", "python": "3.12"},
        {"line": "1.2.x", "version": "1.2.1", "python": "3.11"},
        {"line": "1.2.x", "version": "1.2.1", "python": "3.14"},
    ]


def test_newest_python_must_be_known(script):
    with pytest.raises(ValueError, match=">=3.11"):
        script.oldest_and_newest_python(">=3.11")


class FakeGitHub:
    """Stands in for the gh command: serves open issues and artifacts, and records what is done to issues."""

    def __init__(self, issues=(), artifacts=()):
        self.issues = list(issues)
        self.artifacts = {i: artifact for i, artifact in enumerate(artifacts)}
        self.done: list[tuple] = []

    def __call__(self, *args, stdin=None) -> bytes:
        if args[:2] == ("issue", "list"):
            return json.dumps(self.issues).encode()
        if args[0] == "issue":
            self.done.append((args, stdin))
            return b"https://github.com/some/repo/issues/7\n"
        assert args[0] == "api"
        if args[1].endswith("/zip"):
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as files:
                files.writestr(
                    "packages.txt",
                    self.artifacts[int(args[1].split("/")[-2])]["packages"],
                )
            return archive.getvalue()
        name = args[1].split("name=")[1].split("&")[0]
        found = [
            {"id": i, "expired": False, **artifact}
            for i, artifact in self.artifacts.items()
            if artifact["name"] == name
        ]
        return json.dumps({"artifacts": found}).encode()


def artifact(day: str, packages: str, branch="main", head_repository=1) -> dict:
    return {
        "name": "1.0.x-py3.12-passed",
        "created_at": f"{day}T05:33:00Z",
        "packages": packages,
        "workflow_run": {
            "head_branch": branch,
            "head_repository_id": head_repository,
            "repository_id": 1,
        },
    }


def write_result(results: Path, python: str, failed: list[str], packages: str = ""):
    outcome = "failed" if failed else "passed"
    directory = results / f"1.0.x-py{python}-{outcome}"
    directory.mkdir(parents=True)
    (directory / "failed.json").write_text(json.dumps(failed))
    (directory / "packages.txt").write_text(packages)
    for step in failed:
        (directory / f"{step}.log").write_text(
            "\n".join([f"line {i}" for i in range(50)] + ["ImportError: six"])
        )


def report(script, monkeypatch, results: Path, github: FakeGitHub) -> list[tuple]:
    monkeypatch.setattr(script, "gh", github)
    script.report(CHECKS, results, "some/repo", "https://run")
    return github.done


def test_failing_line_gets_an_issue_with_the_changed_packages(
    script, monkeypatch, tmp_path
):
    """The comparison is with the last run on main that passed, not with a pull request's."""
    write_result(tmp_path, "3.10", [])
    write_result(tmp_path, "3.12", ["app"], "dateutil==4.0.0\nflask==3.1\nnew==1\n")
    github = FakeGitHub(
        artifacts=[
            artifact("2026-12-07", "dateutil==2.8\nflask==3.1\n"),
            artifact("2026-12-14", "dateutil==2.9\nFlask==3.1\nsix==1.17\n"),
            artifact("2026-12-20", "dateutil==0\n", branch="some-pr"),
            artifact("2026-12-20", "dateutil==0\n", head_repository=2),
        ]
    )
    [(args, body)] = report(script, monkeypatch, tmp_path, github)
    assert args[:2] == ("issue", "create")
    assert args[args.index("--title") + 1] == TITLE
    assert "### Python 3.12" in body and "### Python 3.10" not in body
    assert "ImportError: six" in body and "line 0\n" not in body
    assert "last passed, on 2026-12-14" in body
    assert body.split("|---|---|---|\n")[1].splitlines() == [
        "| dateutil | 2.9 | 4.0.0 |",
        "| new | not installed | 1 |",
        "| six | 1.17 | not installed |",
    ]


def test_line_that_still_fails_has_its_issue_updated(script, monkeypatch, tmp_path):
    write_result(tmp_path, "3.10", ["install"])
    write_result(tmp_path, "3.12", ["app", "production"])
    github = FakeGitHub(issues=[{"number": 5, "title": TITLE}])
    [(args, body)] = report(script, monkeypatch, tmp_path, github)
    assert args[:3] == ("issue", "edit", "5")
    assert "on Python 3.10 and 3.12" in body


@pytest.mark.parametrize(
    "passed, expected",
    [
        (["3.10", "3.12"], ("issue", "close", "5")),
        # One check did not finish, so we do not know whether the line works
        (["3.10"], None),
    ],
)
def test_issue_is_closed_only_once_the_whole_line_passes(
    script, monkeypatch, tmp_path, passed, expected
):
    for python in passed:
        write_result(tmp_path, python, [])
    github = FakeGitHub(issues=[{"number": 5, "title": TITLE}])
    done = report(script, monkeypatch, tmp_path, github)
    assert [args[:3] for args, _ in done] == ([expected] if expected else [])


def test_passing_line_without_an_issue_is_left_alone(script, monkeypatch, tmp_path):
    for python in ("3.10", "3.12"):
        write_result(tmp_path, python, [])
    assert report(script, monkeypatch, tmp_path, FakeGitHub()) == []
