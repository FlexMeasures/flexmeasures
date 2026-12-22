"""ci/check_migration_graph.py finds two heads, duplicate and dangling revisions, and misnamed files among the Alembic migrations."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "ci" / "check_migration_graph.py"


@pytest.fixture
def check():
    spec = importlib.util.spec_from_file_location("check_migration_graph", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_migration(
    directory: Path,
    revision: str,
    down_revision: str | tuple[str, ...] | None,
    annotated: bool = False,
    filename: str | None = None,
):
    """Write a migration file with the header Alembic generates, or with the type-annotated header of newer Alembic templates."""
    annotation = ": str" if annotated else ""
    down_annotation = ": Union[str, Sequence[str], None]" if annotated else ""
    (directory / (filename or f"{revision}_some_change.py")).write_text(
        f'"""Some change\n\nRevision ID: {revision}\n"""\n'
        "from alembic import op\n\n"
        f"revision{annotation} = {revision!r}\n"
        f"down_revision{down_annotation} = {down_revision!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n\n\n"
        "def upgrade():\n    pass\n"
    )


def test_the_migrations_of_this_repository_have_one_head(check):
    assert check.check(check.DEFAULT_DIRECTORIES) == []


def test_a_linear_graph_with_a_merge_passes(check, tmp_path):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(tmp_path, "bbbb00000002", "aaaa00000001")
    write_migration(tmp_path, "cccc00000003", "aaaa00000001", annotated=True)
    write_migration(tmp_path, "dddd00000004", ("bbbb00000002", "cccc00000003"))
    assert check.check([tmp_path]) == []


def test_two_heads_fail_and_the_message_gives_the_merge_command(check, tmp_path):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(tmp_path, "bbbb00000002", "aaaa00000001")
    write_migration(tmp_path, "cccc00000003", "aaaa00000001")
    [problem] = check.check([tmp_path])
    assert "2 heads" in problem
    assert (
        'flexmeasures db merge -m "Merge migration heads" bbbb00000002 cccc00000003'
        in problem
    )


def test_annotated_assignments_are_read(check, tmp_path):
    """Annotated headers (`revision: str = ...`) take part in the graph, so their second head is found too."""
    write_migration(tmp_path, "aaaa00000001", None, annotated=True)
    write_migration(tmp_path, "bbbb00000002", "aaaa00000001", annotated=True)
    write_migration(tmp_path, "cccc00000003", "aaaa00000001", annotated=True)
    [problem] = check.check([tmp_path])
    assert "2 heads" in problem


def test_a_duplicate_revision_fails(check, tmp_path):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(tmp_path, "bbbb00000002", "aaaa00000001")
    write_migration(
        tmp_path,
        "bbbb00000002",
        "aaaa00000001",
        filename="bbbb00000002_another_change.py",
    )
    [problem] = check.check([tmp_path])
    assert "Revision bbbb00000002 is declared twice" in problem


def test_a_dangling_down_revision_fails(check, tmp_path):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(tmp_path, "bbbb00000002", "ffff00000009")
    problems = check.check([tmp_path])
    assert any(
        "down_revision ffff00000009 does not exist" in problem for problem in problems
    )


def test_a_filename_without_its_revision_fails(check, tmp_path):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(
        tmp_path, "bbbb00000002", "aaaa00000001", filename="cccc00000003_some_change.py"
    )
    [problem] = check.check([tmp_path])
    assert "does not start with its revision id bbbb00000002" in problem


def test_migrations_in_several_directories_form_one_graph(check, tmp_path):
    """The directories are read together, so a migration may follow one in another directory."""
    (tmp_path / "legacy").mkdir()
    (tmp_path / "current").mkdir()
    write_migration(tmp_path / "legacy", "aaaa00000001", None)
    write_migration(tmp_path / "current", "bbbb00000002", "aaaa00000001")
    assert check.check([tmp_path / "legacy", tmp_path / "current"]) == []


def test_main_exits_with_1_and_reports_on_stderr(check, tmp_path, capsys):
    write_migration(tmp_path, "aaaa00000001", None)
    write_migration(tmp_path, "bbbb00000002", "aaaa00000001")
    write_migration(tmp_path, "cccc00000003", "aaaa00000001")
    assert check.main([str(tmp_path)]) == 1
    assert "2 heads" in capsys.readouterr().err
