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


# --- the order: PyAudio is checked before the STT check, which can download ----

_NEVER = """
from onoats import runtime


async def never(cfg, *, on_wait=None):
    raise SystemExit("check_stt_at_start ran before the PortAudio check")


runtime.check_stt_at_start = never
"""
_DUAL_NEVER = (
    _NEVER
    + """
import asyncio
from onoats import dual

raise SystemExit(asyncio.run(dual.run_onoats_dual()) or 0)
"""
)
_SINGLE_NEVER = (
    _NEVER
    + """
import asyncio
import onoats.__main__ as single

raise SystemExit(asyncio.run(single.run_onoats()) or 0)
"""
)


@pytest.mark.parametrize(
    "script", [_DUAL_NEVER, _SINGLE_NEVER], ids=["onoats bot", "onoats bot-single"]
)
def test_pyaudio_is_checked_before_the_stt_check(tmp_path, script):
    """A bare install with the default Whisper must not download a model, then refuse."""
    result = _run_without_pyaudio(script, _env(tmp_path, AUDIO_SOURCE="portaudio"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "ran before the PortAudio check" not in result.stdout + result.stderr
    assert "onoats[portaudio]" in result.stdout + result.stderr


@pytest.mark.parametrize("entry", ["onoats.dual", "onoats.__main__"])
def test_a_missing_pyaudio_is_one_line_not_a_traceback_and_a_fixed_status_text(
    tmp_path, entry
):
    code = f"""
import sys
import {entry} as entry
from onoats import status
from pathlib import Path

rc = entry.main([])
record = status.read_status(Path({str(tmp_path / "data")!r}))
print("RC", rc)
print("STATUS", record.last_error if record else None)
"""
    result = _run_without_pyaudio(code, _env(tmp_path, AUDIO_SOURCE="portaudio"))
    assert "Traceback" not in result.stderr, result.stderr
    assert "RC 1" in result.stdout, result.stdout + result.stderr
    assert "onoats[portaudio]" in result.stderr
    assert "STATUS PyAudio is not available; install onoats[portaudio]" in result.stdout
    assert "RuntimeError" not in result.stdout


# --- init: no PyAudio is not a reason to write no config ----------------------

_FAKE_TTY = """
import sys


class _Tty:
    def isatty(self):
        return True

    def readline(self):
        return "\\n"  # every prompt takes its default

    def read(self, *a):
        return ""


sys.stdin = _Tty()
"""


def _init_code(argv: list[str], tmp_path: Path, *, tty: bool) -> str:
    return (
        (_FAKE_TTY if tty else "")
        + f"""
from onoats import init

rc = init.main({argv!r} + ["--no-preflight"])
print("RC", rc)
"""
    )


def test_scripted_init_without_pyaudio_keeps_the_names_and_writes_the_config(tmp_path):
    result = _run_without_pyaudio(
        _init_code(
            ["--mic", "Studio Mic", "--system", "Loopback"], tmp_path, tty=False
        ),
        _env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert "RC 0" in result.stdout
    assert (
        "Traceback" not in result.stderr and "ModuleNotFoundError" not in result.stderr
    )
    lines = [ln for ln in result.stdout.splitlines() if "onoats[portaudio]" in ln]
    assert len(lines) == 1, result.stdout
    config = (tmp_path / "config" / "onoats" / "config.toml").read_text()
    assert 'mic = "Studio Mic"' in config
    assert 'system = "Loopback"' in config


def test_interactive_init_without_pyaudio_skips_devices_and_writes_the_config(tmp_path):
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[devices]\nmic = "Saved Mic"\nsystem = "Saved Loopback"\n')
    result = _run_without_pyaudio(_init_code([], tmp_path, tty=True), _env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "RC 0" in result.stdout, result.stdout + result.stderr
    assert "guided setup" in result.stdout, "the interactive path did not run"
    assert (
        "Traceback" not in result.stderr and "ModuleNotFoundError" not in result.stderr
    )
    lines = [ln for ln in result.stdout.splitlines() if "onoats[portaudio]" in ln]
    assert len(lines) == 1, result.stdout
    text = config.read_text()
    assert 'mic = "Saved Mic"' in text
    assert 'system = "Saved Loopback"' in text


def test_guided_init_without_pyaudio_survives_two_equal_saved_names(tmp_path):
    """The picker can save the same name twice; without it nothing asks again, and
    neither name came from a flag."""
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[devices]\nmic = "Same"\nsystem = "Same"\n')
    result = _run_without_pyaudio(_init_code([], tmp_path, tty=True), _env(tmp_path))
    assert "RC 0" in result.stdout, result.stdout + result.stderr
    assert "--mic" not in result.stdout + result.stderr
    text = config.read_text()
    assert 'mic = "Same"' in text
    assert 'system = "Same"' not in text


def test_scripted_init_without_pyaudio_survives_two_equal_saved_names(tmp_path):
    """`--stt` must reach the config: no flag named a device."""
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[devices]\nmic = "Same"\nsystem = "Same"\n')
    result = _run_without_pyaudio(
        _init_code(["--stt", "websocket"], tmp_path, tty=False), _env(tmp_path)
    )
    assert "RC 0" in result.stdout, result.stdout + result.stderr
    assert "--mic" not in result.stdout + result.stderr
    text = config.read_text()
    assert 'service = "websocket"' in text and 'mic = "Same"' in text
    assert 'system = "Same"' not in text


def test_scripted_init_without_pyaudio_still_refuses_two_equal_names(tmp_path):
    argv = ["--mic", "Same", "--system", "Same"]
    result = _run_without_pyaudio(_init_code(argv, tmp_path, tty=False), _env(tmp_path))
    assert "RC 1" in result.stdout, result.stdout + result.stderr
    assert "same device" in result.stderr
    assert not (tmp_path / "config" / "onoats" / "config.toml").exists()


# --- the refusal: dedicated type, honest cause ---------------------------------


def _whisper_hints(monkeypatch) -> list[tuple[str, str]]:
    """Each Whisper hint, with what it must install from a checkout."""
    from onoats import runtime

    hints = []
    # (installed, mlx-whisper is needed, extras in the advice)
    for installed, apple, checkout in (
        ((), True, "'.[macos]'"),
        (("faster_whisper",), True, "'.[macos]'"),
        ((), False, "."),
        (("faster_whisper", "mlx_whisper"), True, "."),  # there, but broken
    ):
        with monkeypatch.context() as patch:
            for package in ("faster_whisper", "mlx_whisper"):
                module = object() if package in installed else None
                patch.setitem(sys.modules, package, module)
            patch.setitem(sys.modules, "pipecat.services.whisper.stt", None)
            patch.setattr(runtime.whisper_model, "mlx_required", lambda a=apple: a)
            hints.append((runtime._whisper_packages_missing(), checkout))
    return hints


def test_every_install_hint_says_to_name_the_other_extras(monkeypatch):
    """`uv sync` and `uv tool install` remove the extras they do not name. Followed as
    written, the PyAudio hint and the Whisper hint would undo each other for ever."""
    from onoats import runtime
    from onoats.config import audio_devices

    for hint, other in (
        (audio_devices.PORTAUDIO_MISSING_MESSAGE, "macos"),
        (audio_devices.PORTAUDIO_UNLOADABLE_MESSAGE, "macos"),
        (runtime._DIARIZATION_INSTALL_HINT, "portaudio"),
        *((hint, "portaudio") for hint, _checkout in _whisper_hints(monkeypatch)),
    ):
        assert "extra you already use" in " ".join(hint.split()), hint
        assert other in hint, hint


def test_every_install_hint_has_a_command_for_an_install_from_a_checkout(monkeypatch):
    """`make -C native` installs the checkout. The plain `uv tool install onoats[...]`
    replaces that with the PyPI release, so the CLI no longer matches the app."""
    from onoats import runtime
    from onoats.config import audio_devices

    for hint, checkout in (
        (audio_devices.PORTAUDIO_MISSING_MESSAGE, "'.[portaudio]'"),
        (audio_devices.PORTAUDIO_UNLOADABLE_MESSAGE, "'.[portaudio]'"),
        (runtime._DIARIZATION_INSTALL_HINT, "'.[macos,diarization]'"),
        *_whisper_hints(monkeypatch),
    ):
        assert "make -C native" in hint, hint
        assert f"--reinstall --editable {checkout}` there" in hint, hint
    assert "make -C native install-cli EXTRAS=" in runtime._DIARIZATION_INSTALL_HINT


@pytest.mark.parametrize(
    ("extras", "tool", "checkout", "sync"),
    [
        ((), "onoats", ".", "uv sync"),
        (("macos",), "'onoats[macos]'", "'.[macos]'", "uv sync --extra macos"),
        (
            ("macos", "diarization"),
            "'onoats[macos,diarization]'",
            "'.[macos,diarization]'",
            "uv sync --extra macos --extra diarization",
        ),
    ],
)
def test_the_install_advice_names_the_extras_in_all_three_commands(
    extras, tool, checkout, sync
):
    from onoats._install_advice import install_advice

    advice = install_advice(*extras)
    assert f"`uv tool install --reinstall {tool}`" in advice
    assert f"`uv tool install --reinstall --editable {checkout}`" in advice
    assert f"`{sync}`" in advice


def test_the_refusal_is_a_dedicated_type_that_names_the_extra():
    code = """
from onoats.config.audio_devices import PortAudioMissingError, require_portaudio

try:
    require_portaudio()
except PortAudioMissingError as exc:
    assert "onoats[portaudio]" in str(exc)
    assert "not installed" in str(exc)
    assert "onoats[portaudio]" in PortAudioMissingError.STATUS_TEXT
else:
    raise SystemExit("no error")
"""
    result = _run_without_pyaudio(code, _env(Path("/nonexistent-onoats-test")))
    assert result.returncode == 0, result.stderr


def test_a_pyaudio_that_cannot_load_is_not_reported_as_missing(tmp_path):
    """An ImportError that is not "no module pyaudio" is the system library's."""
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "pyaudio.py").write_text(
        'raise ImportError("dlopen(libportaudio.dylib): image not found s3cret")\n'
    )
    code = f"""
import sys
sys.path.insert(0, {str(stub)!r})
from onoats.config.audio_devices import PortAudioMissingError, require_portaudio

try:
    require_portaudio()
except PortAudioMissingError as exc:
    text = str(exc)
    assert "not installed" not in text, text
    assert "cannot be loaded" in text, text
    assert "ImportError" in text, text
    assert "brew install portaudio" in text, text
    assert "s3cret" not in text, text
else:
    raise SystemExit("no error")
"""
    env = _env(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "ends_with",
    ["pass", "raise ImportError('dlopen')", "raise ModuleNotFoundError('x', name='x')"],
    ids=["loads", "cannot load", "lacks a module"],
)
@pytest.mark.parametrize("call", ["require_portaudio", "portaudio_available"])
def test_pyaudios_own_line_never_reaches_stdout(
    monkeypatch, tmp_path, capsys, call, ends_with
):
    """PyAudio 0.2.14 prints a line before it raises; stdout is onoats's own."""
    from onoats.config import audio_devices

    (tmp_path / "pyaudio.py").write_text(
        f"print('Could not import the PyAudio C module')\n{ends_with}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "pyaudio", raising=False)
    before = sys.stdout
    try:
        getattr(audio_devices, call)()
    except audio_devices.PortAudioMissingError:
        assert call == "require_portaudio" and ends_with != "pass"
    finally:
        sys.modules.pop("pyaudio", None)
    assert sys.stdout is before
    print("ours")
    assert capsys.readouterr() == ("ours\n", "")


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
