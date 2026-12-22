#!/usr/bin/env python
"""Check that the Alembic migrations form one graph with a single head.

Two branches that each add a migration on top of the same head leave two heads once they are merged,
and `flexmeasures db upgrade` then refuses to run ("Multiple head revisions are present").
This script reads the migration files with `ast`, so it needs no database, no app and no installed packages,
and fails when:

- the graph has more than one head (merge them with `flexmeasures db merge`),
- two files declare the same revision,
- a `down_revision` names a revision that does not exist,
- a filename does not start with its own revision id.

Usage: python ci/check_migration_graph.py [DIRECTORY ...]
(default: flexmeasures/data/migrations/versions)
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import NamedTuple

DEFAULT_DIRECTORIES = [
    Path(__file__).resolve().parents[1]
    / "flexmeasures"
    / "data"
    / "migrations"
    / "versions"
]


class Migration(NamedTuple):
    path: Path
    revision: str
    down_revisions: tuple[str, ...]


def read_assignments(path: Path) -> dict[str, object]:
    """Return the module-level `revision` and `down_revision`, whether assigned plainly or with a type annotation."""
    values: dict[str, object] = {}
    for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
            values[target.id] = ast.literal_eval(value)
    return values


def read_migrations(directories: list[Path]) -> tuple[list[Migration], list[str]]:
    """Read every migration file in the directories, and list the files whose revision cannot be read."""
    migrations, problems = [], []
    for directory in directories:
        for path in sorted(directory.glob("*.py")):
            if path.name == "__init__.py":
                continue
            values = read_assignments(path)
            revision = values.get("revision")
            if not isinstance(revision, str):
                problems.append(f"{path}: no `revision = '<id>'` assignment found.")
                continue
            down_revision = values.get("down_revision")
            if down_revision is None:
                down_revisions: tuple[str, ...] = ()
            elif isinstance(down_revision, str):
                down_revisions = (down_revision,)
            else:
                down_revisions = tuple(down_revision)
            migrations.append(Migration(path, revision, down_revisions))
    return migrations, problems


def check(directories: list[Path]) -> list[str]:
    """Return a description of each problem in the migration graph, or an empty list if there is none."""
    migrations, problems = read_migrations(directories)

    by_revision: dict[str, Migration] = {}
    for migration in migrations:
        if migration.revision in by_revision:
            problems.append(
                f"Revision {migration.revision} is declared twice: in {by_revision[migration.revision].path} and in {migration.path}."
                " Give one of them a new revision id (and update the down_revision of any migration that follows it)."
            )
        else:
            by_revision[migration.revision] = migration
        if not migration.path.name.startswith(migration.revision):
            problems.append(
                f"{migration.path}: the filename does not start with its revision id {migration.revision}."
            )

    for migration in migrations:
        for down_revision in migration.down_revisions:
            if down_revision not in by_revision:
                problems.append(
                    f"{migration.path}: down_revision {down_revision} does not exist."
                )

    referenced = {
        down_revision
        for migration in migrations
        for down_revision in migration.down_revisions
    }
    heads = sorted(revision for revision in by_revision if revision not in referenced)
    if len(heads) > 1:
        listing = "\n".join(
            f"  {head} ({by_revision[head].path.name})" for head in heads
        )
        problems.append(
            f"The migrations have {len(heads)} heads, so `flexmeasures db upgrade` will refuse to run:\n{listing}\n"
            "This happens when two branches each add a migration on top of the same revision.\n"
            f"Add a merge migration: flexmeasures db merge -m \"Merge migration heads\" {' '.join(heads)}"
        )
    return problems


def main(argv: list[str]) -> int:
    directories = [Path(arg) for arg in argv] or DEFAULT_DIRECTORIES
    problems = check(directories)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
