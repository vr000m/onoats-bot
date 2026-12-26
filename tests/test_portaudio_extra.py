"""PortAudio is an extra: a plain install needs none, the socket path never uses it.

Two separate proofs, because each alone is not enough. Blocking the ``pyaudio``
import in a clean interpreter proves the code path, and ``uv.lock`` proves the
install set: a base or ``onoats[macos]`` install never fetches PyAudio, so no
machine without PortAudio ever has to build it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from _uvlock import REPO_ROOT, closure, load_lock, project_seeds
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

# A meta-path hook, so it blocks the real PyAudio that this environment has too.
_BLOCK_PYAUDIO = """
import sys


class _NoPyAudio:
    def find_spec(self, name, path=None, target=None):
        if name == "pyaudio" or name.startswith("pyaudio."):
            raise ModuleNotFoundError("No module named 'pyaudio'", name="pyaudio")


sys.meta_path.insert(0, _NoPyAudio())
try:
    import pyaudio  # noqa: F401
except ImportError:
    pass
else:
    raise SystemExit("the PyAudio block does not work")
"""


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"STT_SERVICE", "AUDIO_SOURCE", "ONOATS_REQUIRE_PORTAUDIO"}
    }
    env.update(
        ONOATS_DATA_DIR=str(tmp_path / "data"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        HOME=str(tmp_path),
    )
    env.update(extra)
    return env


def _run_without_pyaudio(code: str, env: dict[str, str]):
    return subprocess.run(
        [sys.executable, "-c", _BLOCK_PYAUDIO + code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


# ---------------------------------------------------------------------------
# The code path: no PyAudio in the interpreter
# ---------------------------------------------------------------------------


def test_cli_dual_and_the_socket_build_import_without_pyaudio(tmp_path):
    code = f"""
import sys
from types import SimpleNamespace
import onoats.cli
import onoats.dual
from onoats.dual import _build_socket_transports

cfg = SimpleNamespace(
    mic_socket={str(tmp_path / "mic.sock")!r},
    system_socket={str(tmp_path / "system.sock")!r},
    capturer_nonce=None,
)
mic, system, mic_label, system_label = _build_socket_transports(cfg)
assert mic is not system
assert "pyaudio" not in sys.modules, "the socket path imported pyaudio"
"""
    result = _run_without_pyaudio(code, _env(tmp_path, AUDIO_SOURCE="socket"))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("argv", [["--help"], ["bot", "--help"]])
def test_help_works_without_pyaudio(tmp_path, argv):
    code = f"""
import sys
from onoats import cli

try:
    rc = cli.main({argv!r})
except SystemExit as exc:
    rc = exc.code or 0
assert rc == 0, rc
assert "pyaudio" not in sys.modules, "help imported pyaudio"
"""
    result = _run_without_pyaudio(code, _env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "usage" in result.stdout.lower()


# An entrypoint that reaches the PortAudio transport with no PyAudio: the error has
# to name the extra, whichever place in the entrypoint raises it.
_DUAL = """
import asyncio
from onoats import runtime, dual


async def checked(cfg, *, on_wait=None):
    return None


runtime.check_stt_at_start = checked
raise SystemExit(asyncio.run(dual.run_onoats_dual()) or 0)
"""
_SINGLE = """
import asyncio
from onoats import runtime
import onoats.__main__ as single


async def checked(cfg, *, on_wait=None):
    return None


runtime.check_stt_at_start = checked
raise SystemExit(asyncio.run(single.run_onoats()) or 0)
"""


@pytest.mark.parametrize(
    "script", [_DUAL, _SINGLE], ids=["onoats bot", "onoats bot-single"]
)
def test_the_portaudio_path_without_pyaudio_fails_loudly_and_names_the_extra(
    tmp_path, script
):
    result = _run_without_pyaudio(script, _env(tmp_path, AUDIO_SOURCE="portaudio"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "onoats[portaudio]" in result.stdout + result.stderr, result.stderr


# ---------------------------------------------------------------------------
# The install set: uv.lock
# ---------------------------------------------------------------------------


def _pyproject() -> dict:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def test_portaudio_is_an_extra_that_holds_only_pipecats_local_extra():
    project = _pyproject()["project"]
    (spec,) = project["optional-dependencies"]["portaudio"]
    requirement = Requirement(spec)
    assert canonicalize_name(requirement.name) == "pipecat-ai"
    assert requirement.extras == {"local"}
    base = next(
        Requirement(dep)
        for dep in project["dependencies"]
        if canonicalize_name(Requirement(dep).name) == "pipecat-ai"
    )
    # Same bound as the base, so the extra cannot pull another pipecat.
    assert requirement.specifier == base.specifier == ">=1.19.0,<2.0.0"
    assert "local" not in base.extras
    # Everything else the base had stays.
    assert base.extras == {
        "deepgram",
        "google",
        "runner",
        "silero",
        "soundfile",
        "webrtc",
        "whisper",
    }


def test_the_lock_knows_every_extra_of_pyproject():
    lock = load_lock()
    (project,) = lock["onoats"]
    declared = set(_pyproject()["project"]["optional-dependencies"])
    assert {"macos", "diarization", "portaudio"} <= declared
    assert set(project["metadata"]["provides-extras"]) == declared
    assert set(project["optional-dependencies"]) == declared


def test_the_walker_reaches_the_packages_it_is_meant_to_exclude():
    """A walk that stopped at the first level would pass the next tests for nothing."""
    lock = load_lock()
    names = closure(lock, project_seeds(lock))
    assert {"pipecat-ai", "aiohttp", "numpy", "websockets"} <= names
    assert "onnxruntime" in names  # two levels below pipecat-ai[silero]


def test_a_plain_install_never_fetches_pyaudio():
    lock = load_lock()
    assert "pyaudio" not in closure(lock, project_seeds(lock))


def test_the_macos_install_never_fetches_pyaudio():
    lock = load_lock()
    names = closure(lock, project_seeds(lock, extras=("macos",)))
    assert "mlx-whisper" in names
    assert "pyaudio" not in names


def test_the_diarization_install_never_fetches_pyaudio():
    lock = load_lock()
    names = closure(lock, project_seeds(lock, extras=("macos", "diarization")))
    assert "mlx-audio" in names
    assert "pyaudio" not in names


def test_the_portaudio_extra_fetches_pyaudio():
    lock = load_lock()
    assert "pyaudio" in closure(lock, project_seeds(lock, extras=("portaudio",)))
