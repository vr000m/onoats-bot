"""The CI shards run every test file exactly once (scripts/ci_shard.py)."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ci_shard", ROOT / "scripts/ci_shard.py")
ci_shard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_shard)

ALL_FILES = sorted(p.name for p in (ROOT / "tests").glob("test_*.py"))


def selected(shard: int) -> set[str]:
    """The test files that pytest would run for ``shard``."""
    args = ci_shard.pytest_args(shard)
    ignored = {a.removeprefix("--ignore=tests/") for a in args if a.startswith("--")}
    named = {a.removeprefix("tests/") for a in args if not a.startswith("--")}
    return named or set(ALL_FILES) - ignored


def test_every_listed_file_exists_and_is_listed_once():
    names = ci_shard.listed()
    assert len(names) == len(set(names))
    assert set(names) <= set(ALL_FILES)


@pytest.mark.parametrize("name", ALL_FILES)
def test_each_test_file_runs_in_exactly_one_shard(name):
    runs = [n for n in range(1, ci_shard.COUNT + 1) if name in selected(n)]
    assert len(runs) == 1, f"{name} runs in shards {runs}"


def test_the_release_script_tests_share_a_shard():
    files = ("test_release_upload_script.py", "test_release_install_script.py")
    shards = {n for n in range(1, ci_shard.COUNT + 1) if set(files) <= selected(n)}
    assert len(shards) == 1


def test_a_shard_outside_the_range_is_refused():
    for shard in (0, ci_shard.COUNT + 1):
        with pytest.raises(ValueError):
            ci_shard.pytest_args(shard)
    run = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_shard.py"), "x"],
        capture_output=True,
        text=True,
    )
    assert (run.returncode, run.stdout) == (2, "")


def test_ci_runs_each_shard_through_the_script():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    matrix = re.search(r"^\s+shard: \[([0-9, ]+)\]$", ci, re.MULTILINE)
    assert matrix, "ci.yml has no shard matrix"
    assert [int(n) for n in matrix[1].split(",")] == list(range(1, ci_shard.COUNT + 1))
    assert "scripts/ci_shard.py ${{ matrix.shard }}" in ci
