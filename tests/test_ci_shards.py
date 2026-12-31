"""The CI shards run every test file exactly once (scripts/ci_shard.py)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml  # a dependency of pipecat-ai

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ci_shard", ROOT / "scripts/ci_shard.py")
ci_shard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_shard)

# All that pytest collects by default, in subfolders too, as paths below tests/.
ALL_FILES = sorted(
    {
        path.relative_to(ROOT / "tests").as_posix()
        for pattern in ("test_*.py", "*_test.py")
        for path in (ROOT / "tests").rglob(pattern)
    }
)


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


def ci_workflow() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))


def test_ci_runs_every_shard_and_a_failure_counts():
    """The workflow and the tests job are compared whole, so whatever skips a shard, hides
    its failure or changes what pytest collects (``if``, ``exclude``, an exported
    ``PYTEST_ADDOPTS``) fails here without being named."""
    workflow = ci_workflow()
    job = workflow.pop("jobs")["tests"]
    # YAML reads the key `on` as true.
    assert workflow == {
        "name": "CI",
        True: {"push": {"branches": ["main"]}, "pull_request": None},
    }

    for step in job["steps"]:
        if "uses" in step:
            step["uses"] = step["uses"].partition("@")[0]
    uv_version = (ROOT / "native/uv-pin.txt").read_text("utf-8").split()[0]
    assert job == {
        "name": "tests (shard ${{ matrix.shard }})",
        "runs-on": "ubuntu-latest",
        "strategy": {
            "fail-fast": False,
            "matrix": {"shard": list(range(1, ci_shard.COUNT + 1))},
        },
        "env": {"ONOATS_REQUIRE_PORTAUDIO": "1"},
        "steps": [
            {"uses": "actions/checkout"},
            {
                "name": "Install system deps (PortAudio for pyaudio)",
                "run": "sudo apt-get update && sudo apt-get install -y portaudio19-dev",
            },
            {
                "name": "Install uv",
                "uses": "astral-sh/setup-uv",
                "with": {"version": uv_version, "python-version": "3.12"},
            },
            {
                "name": "Sync dependencies",
                "run": "uv sync --dev --extra portaudio",
            },
            {
                "name": "Tests",
                "run": "shard_args=$(python3 scripts/ci_shard.py ${{ matrix.shard }})\n"
                "uv run pytest -q -n 4 --dist worksteal --durations=25 "
                "$shard_args\n",
            },
        ],
    }


# The range goes one past the last shard, to a number that the selector refuses.
@pytest.mark.parametrize("pytest_status", [0, 1, 5])
@pytest.mark.parametrize("shard", range(1, ci_shard.COUNT + 2))
def test_the_ci_tests_step_runs_the_shard(shard, pytest_status, tmp_path):
    """Runs the step's own script as GitHub does (``bash -e``), with a stub ``uv``."""
    script = tmp_path / "step.sh"
    run_text = ci_workflow()["jobs"]["tests"]["steps"][-1]["run"]
    script.write_text(run_text.replace("${{ matrix.shard }}", str(shard)))
    uv = tmp_path / "uv"
    uv.write_text(
        f'#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$UV_CALLS"\nexit {pytest_status}\n'
    )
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
        assert run.returncode == pytest_status, run.stderr
        assert calls.read_text().splitlines() == [
            "run",
            "pytest",
            "-q",
            *("-n", "4", "--dist", "worksteal"),
            "--durations=25",
            *ci_shard.pytest_args(shard),
        ]
