"""Check that the latest release of each supported release line still works when installed afresh from PyPI.

A new release of one of our dependencies can break releases of FlexMeasures that are already on PyPI, without any change on our side.
Run weekly by .github/workflows/released-lines.yml, as its three jobs:

    python ci/check_released_lines.py list                    # what to check, as a matrix for GitHub Actions (needs `packaging`)
    python ci/check_released_lines.py check VERSION RESULTS   # install VERSION into a fresh environment, and create the app
    python ci/check_released_lines.py report RESULTS          # open, update or close an issue for each release line (needs `gh`)

The first two also work locally, e.g. `python ci/check_released_lines.py check 1.2.1 /tmp/results` (the environment takes about 1.5 GB, and is deleted afterwards).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from datetime import date
from pathlib import Path

# We release patches for this line and every newer one. Raise it when we stop supporting a line.
OLDEST_SUPPORTED_LINE = (1, 0)

PYPI_URL = "https://pypi.org/pypi/flexmeasures/json"
CHECK_INSTALLED_APP = Path(__file__).resolve().parent / "check_installed_app.py"
STEPS = {
    "install": "Installing it",
    "app": "Creating the app",
    "production": "Creating the app in production, with Sentry",
}
LABELS = ["bug", "installation"]
LOG_LINES = 30


# --- list ---


def oldest_and_newest_python(requires_python: str) -> list[str]:
    from packaging.specifiers import SpecifierSet

    # The patch version is high, so that a bound like >=3.11.2 allows 3.11.
    supported = SpecifierSet(requires_python)
    minors = [minor for minor in range(100) if f"3.{minor}.99" in supported]
    if not minors or minors[-1] == 99:
        raise ValueError(
            f"Cannot tell the oldest and newest Python from '{requires_python}'"
        )
    return [f"3.{minor}" for minor in sorted({minors[0], minors[-1]})]


def list_checks(releases: dict[str, list[dict]]) -> list[dict[str, str]]:
    """The latest release of each supported line, on the oldest and the newest Python it supports.

    :param releases: the files of each version, as PyPI lists them. Pre-releases and yanked releases are left out, as pip leaves them out.
    """
    from packaging.version import Version

    latest: dict[tuple[int, int], Version] = {}
    for release, files in releases.items():
        version = Version(release)
        line = (version.major, version.minor)
        if (
            line >= OLDEST_SUPPORTED_LINE
            and not version.is_prerelease
            and any(not file["yanked"] for file in files)
        ):
            latest[line] = max(version, latest.get(line, version))
    return [
        {"line": f"{major}.{minor}.x", "version": str(version), "python": python}
        for (major, minor), version in sorted(latest.items())
        for python in oldest_and_newest_python(
            releases[str(version)][0]["requires_python"]
        )
    ]


# --- check ---


def run_step(command: list[str], log: Path) -> bool:
    """Run the command, showing its output and keeping it in the log file."""
    print(f"$ {' '.join(command)}", flush=True)
    with (
        log.open("w") as log_file,
        subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        ) as process,
    ):
        for line in process.stdout or []:
            print(line, end="", flush=True)
            log_file.write(line)
    return process.returncode == 0


def check(version: str, results: Path) -> bool:
    """Install the version from PyPI without our lockfile, and create the app, on the Python that runs this script.

    Leaves in the results directory: failed.json (the steps that failed), a log per step, and packages.txt (what pip installed).
    """
    results.mkdir(parents=True, exist_ok=True)
    failed = []
    with tempfile.TemporaryDirectory() as venv:
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        python = f"{venv}/bin/python"
        pip = [python, "-m", "pip", "--disable-pip-version-check"]
        if run_step(
            [*pip, "install", "--no-cache-dir", f"flexmeasures=={version}"],
            results / "install.log",
        ):
            packages = subprocess.run([*pip, "freeze"], stdout=subprocess.PIPE)
            (results / "packages.txt").write_bytes(packages.stdout)
            # Create the app in both ways, also if the first fails, as the causes can differ.
            for step, options in (("app", []), ("production", ["--production"])):
                command = [python, str(CHECK_INSTALLED_APP), *options, version]
                if not run_step(command, results / f"{step}.log"):
                    failed.append(step)
        else:
            failed.append("install")
    (results / "failed.json").write_text(json.dumps(failed))
    return not failed


# --- report ---


def gh(*args: str, stdin: str | None = None) -> bytes:
    return subprocess.run(
        ["gh", *args],
        input=stdin.encode() if stdin is not None else None,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout


def artifact_name(check: dict[str, str], outcome: str) -> str:
    """As the workflow names what it uploads."""
    return f"{check['line']}-py{check['python']}-{outcome}"


def packages_when_last_passed(
    repo: str, check: dict[str, str]
) -> tuple[str, str] | None:
    """The day on which this check last passed on main, and the packages it had then, as far back as GitHub keeps them."""
    name = artifact_name(check, "passed")
    artifacts = json.loads(
        gh("api", f"repos/{repo}/actions/artifacts?name={name}&per_page=100")
    )["artifacts"]
    # Pull requests, also those from forks, can upload artifacts under the same name.
    usable = [
        artifact
        for artifact in artifacts
        if not artifact["expired"]
        and artifact["workflow_run"]["head_branch"] == "main"
        and artifact["workflow_run"]["head_repository_id"]
        == artifact["workflow_run"]["repository_id"]
    ]
    if not usable:
        return None
    last = max(usable, key=lambda artifact: artifact["created_at"])
    archive = gh("api", f"repos/{repo}/actions/artifacts/{last['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        return last["created_at"][:10], files.read("packages.txt").decode()


def changed_packages(before: str, after: str) -> list[tuple[str, str, str]]:
    """(package, version before, version after) of each package that differs between two outputs of `pip freeze`."""

    def versions(freeze: str) -> dict[str, str]:
        pairs = (line.split("==", 1) for line in freeze.splitlines() if "==" in line)
        # A package can change how it spells its name, such as from Flask_Mail to flask-mail.
        return {re.sub(r"[-_.]+", "-", name).lower(): v for name, v in pairs}

    old, new = versions(before), versions(after)
    return [
        (name, old.get(name, "not installed"), new.get(name, "not installed"))
        for name in sorted({*old, *new})
        if old.get(name) != new.get(name)
    ]


def describe_failure(repo: str, check: dict[str, str], result: Path) -> list[str]:
    """The part of the issue about one Python version."""
    lines = [f"### Python {check['python']}", ""]
    for step in json.loads((result / "failed.json").read_text()):
        log = (result / f"{step}.log").read_text().rstrip().splitlines()
        lines += [f"{STEPS[step]} failed:", "", "~~~~", *log[-LOG_LINES:], "~~~~", ""]
    packages = result / "packages.txt"
    if not packages.exists():
        return lines
    last_passed = packages_when_last_passed(repo, check)
    if last_passed is None:
        return [*lines, "There is no earlier run that passed to compare with.", ""]
    day, before = last_passed
    changes = changed_packages(before, packages.read_text())
    if not changes:
        return [*lines, f"No package changed since this last passed, on {day}.", ""]
    return [
        *lines,
        f"Packages that changed since this last passed, on {day}:",
        "",
        "| Package | Then | Now |",
        "|---|---|---|",
        *(f"| {name} | {old} | {new} |" for name, old, new in changes),
        "",
    ]


def report(checks: list[dict[str, str]], results: Path, repo: str, run: str) -> None:
    """Have one open issue for each release line that fails, and none for a line that passes."""
    issues = json.loads(
        gh(
            *("issue", "list", "-R", repo, "--state", "open", "--limit", "100"),
            *("--author", "app/github-actions", "--json", "number,title"),
        )
    )
    numbers = {issue["title"]: str(issue["number"]) for issue in issues}
    for line in dict.fromkeys(check["line"] for check in checks):
        of_line = [check for check in checks if check["line"] == line]
        version = of_line[0]["version"]
        failures = [
            (check, results / artifact_name(check, "failed"))
            for check in of_line
            if (results / artifact_name(check, "failed") / "failed.json").exists()
        ]
        passed = all(
            (results / artifact_name(check, "passed")).exists() for check in of_line
        )
        title = f"A fresh pip install of FlexMeasures {line} does not work"
        number = numbers.get(title)
        if failures:
            pythons = " and ".join(check["python"] for check, _ in failures)
            body = [
                f"`pip install flexmeasures=={version}` (the latest {line} release) no longer gives a FlexMeasures that starts, on Python {pythons}. "
                f"This was last checked on {date.today()}, in [this run]({run}).",
                "",
                f"The {line} line needs a patch release: see `documentation/dev/release_process.rst`. "
                "This issue is updated weekly, and closed once the line passes again.",
                "",
            ]
            for check, result in failures:
                body += describe_failure(repo, check, result)
            text = "\n".join(body)
            if number:
                gh("issue", "edit", number, "-R", repo, "--body-file", "-", stdin=text)
                print(f"{line}: fails, updated issue {number}")
            else:
                labels = [arg for label in LABELS for arg in ("--label", label)]
                command = ["issue", "create", "-R", repo, "--title", title, *labels]
                url = gh(*command, "--body-file", "-", stdin=text).decode().strip()
                print(f"{line}: fails, opened {url}")
        elif not passed:
            # Such as a runner that was lost: that says nothing about the release.
            print(f"{line}: not all checks finished, so leaving any issue as it is")
        elif number:
            comment = (
                f"A fresh install of {version} works again: see [this run]({run})."
            )
            gh("issue", "close", number, "-R", repo, "--comment", comment)
            print(f"{line}: passes, closed issue {number}")
        else:
            print(f"{line}: passes")


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    check_parser = commands.add_parser("check")
    check_parser.add_argument("version")
    check_parser.add_argument("results", type=Path)
    commands.add_parser("report").add_argument("results", type=Path)
    args = parser.parse_args()

    if args.command == "list":
        with urllib.request.urlopen(PYPI_URL, timeout=60) as response:
            print(json.dumps(list_checks(json.load(response)["releases"])))
    elif args.command == "check":
        return 0 if check(args.version, args.results) else 1
    else:
        report(
            json.loads(os.environ["CHECKS"]),
            args.results,
            repo=os.environ["GITHUB_REPOSITORY"],
            run=os.environ["RUN_URL"],
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
