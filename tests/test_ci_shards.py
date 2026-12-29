"""The CI shards run every test file exactly once (scripts/ci_shard.py)."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ci_shard", ROOT / "scripts/ci_shard.py")
ci_shard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_shard)

ALL_FILES = sorted(p.name for p in (ROOT / "tests").glob("test_*.py"))


def files_run(args: list[str]) -> set[str]:
    """The test files that pytest runs for ``args``.

    Only whole files, or only whole-file ignores: any other argument can change the
    selection in a way that this would not see.
    """
    for prefix in ("tests/", "--ignore=tests/"):
        names = {a.removeprefix(prefix) for a in args if a.startswith(prefix)}
        if len(names) == len(args) and names <= set(ALL_FILES):
            break
    else:
        raise ValueError(f"not only files or only ignores: {args}")
    if not args or prefix.startswith("--"):
        return set(ALL_FILES) - names
    return names


def selected(shard: int) -> set[str]:
    return files_run(ci_shard.pytest_args(shard))


@pytest.mark.parametrize(
    "args",
    [
        ["--ignore-glob=tests/test_cli.py"],
        ["--ignore=tests/test_cli.py", "--ignore-glob=tests/test_cli.py"],
        ["--deselect=tests/test_cli.py"],
        ["tests/test_cli.py", "--ignore=tests/test_config.py"],
        ["tests/test_cli.py", "-kfoo"],
        ["tests/test_cli.py::test_x"],
        ["tests/test_cli.py", "tests/test_cli.py"],
        ["tests/test_no_such_file.py"],
        ["test_cli.py"],
    ],
)
def test_an_argument_that_is_not_a_whole_file_is_refused(args):
    with pytest.raises(ValueError):
        files_run(args)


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


def ci_yml() -> str:
    return (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_the_ci_matrix_has_every_shard():
    matrix = re.search(r"^\s+shard: \[([0-9, ]+)\]$", ci_yml(), re.MULTILINE)
    assert matrix, "ci.yml has no shard matrix"
    assert [int(n) for n in matrix[1].split(",")] == list(range(1, ci_shard.COUNT + 1))


# The last case is a shard that the selector refuses.
@pytest.mark.parametrize("shard", range(1, ci_shard.COUNT + 2))
def test_the_ci_tests_step_runs_the_shard(shard, tmp_path):
    """Runs the step's own script as GitHub does (``bash -e``), with a stub ``uv``."""
    steps = re.findall(
        r"^ +- name: Tests\n +run: (?:\|\n((?: {10}.*\n)+)|(.+\n))",
        ci_yml(),
        re.MULTILINE,
    )
    assert len(steps) == 1, "ci.yml has not exactly one Tests step"
    block, line = steps[0]
    script = tmp_path / "step.sh"
    script.write_text(
        (textwrap.dedent(block) or line).replace("${{ matrix.shard }}", str(shard))
    )
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$UV_CALLS"\n')
    uv.chmod(0o755)
    calls = tmp_path / "calls"

    run = subprocess.run(
        ["bash", "-e", str(script)],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        capture_output=True,
        text=True,
    )

    if shard > ci_shard.COUNT:
        assert run.returncode != 0
        assert not calls.exists(), "pytest ran although the selector failed"
    else:
        assert run.returncode == 0, run.stderr
        assert calls.read_text().splitlines() == [
            "run",
            "pytest",
            "-q",
            "--durations=25",
            *ci_shard.pytest_args(shard),
        ]
