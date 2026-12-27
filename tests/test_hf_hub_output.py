"""What huggingface_hub prints never reaches the output of the model commands.

Its text can hold the value of any ``HF_`` setting, and a token can be pasted into the
wrong one. The commands run in a subprocess, as the app runs them, with a planted token
in one setting at a time. Nothing here reaches the network: the only address is a port
of this computer.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import types
from importlib.util import find_spec
from pathlib import Path

import pytest

from onoats.stt import hf_hub

TOKEN = "hf_PLANTEDTOKEN"

_COMMANDS = [
    ["model", "status", "--json"],
    ["model", "status"],
    ["model", "download"],
    ["diarizer", "status", "--json"],
    ["diarizer", "status"],
    ["diarizer", "download"],
]

# argv: whether Whisper is on MLX, a line to run first, then the command.
_RUN = """
import sys
from pathlib import Path
import onoats.config
from onoats.stt import whisper_model

onoats.config._DEV_ENV_PATH = Path("/nonexistent")
whisper_model.mlx_installed = lambda: sys.argv[1] == "mlx"
whisper_model.mlx_required = lambda: False
exec(sys.argv[2])
from onoats import cli

sys.exit(cli.main(sys.argv[3:]))
"""


def _run(tmp_path: Path, argv: list[str], *, path="mlx", first="", **settings: str):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HF_", "HUGGING", "XDG_", "STT_"))
        and not k.lower().endswith("_proxy")
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        ONOATS_DATA_DIR=str(tmp_path / "data"),
        HF_HOME=str(tmp_path / "hf"),
        HF_ENDPOINT="http://127.0.0.1:9",  # nothing listens there
        no_proxy="*",
    )
    env.update(settings)
    return subprocess.run(
        [sys.executable, "-c", _RUN, path, first, *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
    )


def _settings_huggingface_hub_reads() -> set[str]:
    spec = find_spec("huggingface_hub")
    assert spec is not None and spec.origin
    root = Path(spec.origin).parent
    names: set[str] = set()
    for file in [root / "constants.py", *root.glob("utils/*.py")]:
        names |= set(
            re.findall(
                r"""(?:environ\.get|getenv|environ)[(\[]\s*["']((?:HF|HUGGING)\w+)""",
                file.read_text(encoding="utf-8"),
            )
        )
    return names


# The settings huggingface_hub reads as a number: any text makes its import fail.
_NUMBERS = ["HF_HUB_DOWNLOAD_TIMEOUT", "HF_HUB_ETAG_TIMEOUT"]


def test_the_number_settings_are_still_read():
    assert {*_NUMBERS, "HF_HUB_VERBOSITY"} <= _settings_huggingface_hub_reads()


def _one_answer(result, argv: list[str]) -> None:
    """The answer on stdout, or one line on stderr, and nothing besides."""
    assert TOKEN not in result.stdout + result.stderr, result.stdout + result.stderr
    if result.returncode:
        assert (result.returncode, result.stdout) == (1, ""), result.stderr
        assert len(result.stderr.splitlines()) == 1, result.stderr
        return
    assert result.stderr == ""
    (line,) = result.stdout.splitlines()
    if "--json" in argv:
        assert json.loads(line)["cached"] is False
    else:
        assert line == "not cached"


@pytest.mark.parametrize("argv", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("path", ["mlx", "cpu"])
@pytest.mark.parametrize("setting", _NUMBERS)
def test_a_token_in_a_number_setting_is_one_fixed_line(tmp_path, setting, path, argv):
    result = _run(tmp_path, argv, path=path, **{setting: TOKEN})
    assert result.returncode == 1, result.stdout
    _one_answer(result, argv)
    # One rule: only the name of the command and its action differ.
    prefix = (
        f"onoats model: {argv[1]}" if argv[0] == "model" else f"diarizer: {argv[1]}"
    )
    assert result.stderr == (
        f"{prefix} failed (huggingface_hub cannot be loaded: ValueError; check the HF_ "
        "settings in the environment)\n"
    )


@pytest.mark.parametrize("argv", _COMMANDS, ids=" ".join)
@pytest.mark.parametrize("what", ["verbosity", "endpoint", "token", "every other"])
def test_a_token_in_another_setting_is_never_printed(tmp_path, what, argv):
    settings = {
        # An unknown level is quoted in a warning.
        "verbosity": {"HF_HUB_VERBOSITY": TOKEN},
        "endpoint": {"HF_ENDPOINT": f"http://user:{TOKEN}@127.0.0.1:9"},
        # No header can hold it, and the error quotes the header.
        "token": {"HF_TOKEN": f"{TOKEN}\x01"},
        "every other": dict.fromkeys(
            _settings_huggingface_hub_reads() - set(_NUMBERS), TOKEN
        ),
    }[what]
    result = _run(tmp_path, argv, **settings)
    assert result.returncode == (1 if argv[1] == "download" else 0), result.stderr
    _one_answer(result, argv)


@pytest.mark.parametrize("argv", _COMMANDS, ids=" ".join)
def test_of_an_error_that_onoats_did_not_write_only_the_type_is_shown(tmp_path, argv):
    first = f"""
from onoats.stt import diarization_model, whisper_download

def fails(*args, **kwargs):
    print({TOKEN!r})
    raise RuntimeError({TOKEN!r})

whisper_download.model_folder = whisper_download.ensure_whisper_model = fails
diarization_model.weights_cached = diarization_model.download = fails
"""
    result = _run(tmp_path, argv, first=first)
    _one_answer(result, argv)
    assert result.stderr.endswith(f": {argv[1]} failed (RuntimeError)\n")


@pytest.mark.parametrize("argv", _COMMANDS, ids=" ".join)
def test_without_huggingface_hub_it_is_one_line_too(tmp_path, argv):
    first = "sys.modules['huggingface_hub'] = None"
    result = _run(tmp_path, argv, first=first)
    assert result.returncode == 1
    _one_answer(result, argv)
    assert "huggingface_hub cannot be loaded: ModuleNotFoundError" in result.stderr
    assert "HF_" not in result.stderr


def test_what_huggingface_hub_logs_during_a_download_is_not_printed(tmp_path):
    """It logs each request that it repeats, with the address."""

    class Busy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Busy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = _run(
            tmp_path,
            ["diarizer", "download"],
            HF_ENDPOINT=f"http://user:{TOKEN}@127.0.0.1:{server.server_port}",
            HF_HUB_VERBOSITY="debug",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 1
    _one_answer(result, ["diarizer", "download"])


def test_a_normal_run_still_prints_its_answer(tmp_path):
    first = (
        "from onoats.stt import diarization_model as d; "
        "d.download = lambda: print('chatter'); d.weights_cached = lambda: True"
    )
    result = _run(tmp_path, ["diarizer", "download"], first=first)
    assert (result.returncode, result.stdout, result.stderr) == (0, "cached\n", "")


# What the hub call does once the command was interrupted.
_NOISE = f"""
import logging, sys, threading, warnings

warnings.simplefilter("always")

def noise(kind):
    if kind == "stdout":
        print({TOKEN!r})
    elif kind == "stderr":
        print({TOKEN!r}, file=sys.stderr)
    elif kind == "warns":
        warnings.warn({TOKEN!r})
    elif kind == "logs":
        logging.getLogger("some_library").warning({TOKEN!r})
    elif kind == "raises":
        raise RuntimeError({TOKEN!r})
"""
_KINDS = ["stdout", "stderr", "warns", "logs", "raises", "nothing"]

# Runs one command in every cell and prints {cell: [exit code, stdout, stderr]}. The
# hub calls are stubs. A call in a thread of its own is interrupted by a real SIGINT and
# makes its noise only after the command has returned; any other call is on the main
# thread, so it makes its noise first and the interrupt ends it.
_CELLS = """
import io, json, signal, time, types
import onoats.config
from onoats import _event_loop, cli, diarizer_cmd
from onoats.stt import diarization_model, hf_hub, whisper_download, whisper_model

argv = sys.argv[2:]
whisper_model.mlx_installed = lambda: True

def interrupted(kind):
    try:
        noise(kind)
    finally:
        raise KeyboardInterrupt

def cell(moment, kind):
    returned = threading.Event()

    class Hub(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return interrupted(kind) if moment == "import" else None

    def call(*_args, **_kwargs):
        if moment == "never":
            noise(kind)
        elif threading.current_thread() is threading.main_thread():
            interrupted(kind)
        else:
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            assert returned.wait(20)
            noise(kind)
        return "/a/folder"

    def settings():
        if moment == "settings":
            interrupted("nothing")

    onoats.config.load_dev_env = settings
    hf_hub._loaded = None
    sys.modules["huggingface_hub"] = Hub("huggingface_hub")
    diarization_model.weights_cached = call
    diarization_model.download = call
    if moment == "call" and argv == ["diarizer", "download"]:
        diarization_model.weights_cached = lambda: True
    whisper_download.model_folder = call

    streams = sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
    run = diarizer_cmd.main if argv[0] == "diarizer" else cli._model_main
    code = run(argv[1:])
    calls = list(_event_loop._own_threads)
    returned.set()
    for thread in calls:
        thread.join(20)
    for _ in range(500):  # the streams come back once the call has returned
        if (sys.stdout, sys.stderr) == streams:
            break
        time.sleep(0.01)
    back = (sys.stdout, sys.stderr) == streams
    sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
    return [code, *(s.getvalue() for s in streams), back, bool(calls)]

result = {}
for moment, kind in json.loads(sys.argv[1]):
    result[f"{moment}/{kind}"] = cell(moment, kind)
print(json.dumps(result))
"""


@pytest.mark.parametrize("argv", _COMMANDS, ids=" ".join)
def test_nothing_of_the_hub_is_shown_whenever_ctrl_c_comes(tmp_path, argv):
    """Moment of the interrupt x what the call does with its output."""
    cells = [("settings", "nothing")]
    cells += [(m, k) for m in ("import", "call", "never") for k in _KINDS]
    result = subprocess.run(
        [sys.executable, "-c", _NOISE + _CELLS, json.dumps(cells), *argv],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert (result.returncode, result.stderr) == (0, "")
    name = "onoats model" if argv[0] == "model" else "diarizer"
    in_thread = argv[1] == "download"
    seen = json.loads(result.stdout)
    assert len(seen) == len(cells)
    for (moment, kind), got in zip(cells, seen.values()):
        cell = (moment, kind)
        code, out, err, streams_back, left_running = got
        assert TOKEN not in out + err, cell
        assert streams_back, cell
        assert left_running is (moment == "call" and in_thread), cell
        if moment != "never":
            assert (code, out) == (130, ""), cell
            assert err == f"{name}: {argv[1]} stopped\n", cell
        elif kind == "raises":
            assert (code, out) == (1, ""), cell
            assert err.startswith(f"{name}: {argv[1]} failed ("), cell
            assert len(err.splitlines()) == 1, cell
        else:
            assert (code, err) == (0, ""), cell
            assert "cached" in out and len(out.splitlines()) == 1, cell


# The call goes on after Ctrl+C, and makes its noise while the process is ending.
_INTERRUPTED = """
import os, signal, time
import huggingface_hub
import onoats.config

onoats.config._DEV_ENV_PATH = "/nonexistent"

def snapshot_download(_repo_id):
    os.write(1, b"fetching")
    while signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        time.sleep(0.01)
    try:
        noise(sys.argv[1])
    finally:
        os.write(1, b", noisy")
    if sys.argv[2] == "runs on":
        time.sleep(60)

huggingface_hub.snapshot_download = snapshot_download
from onoats import cli
sys.exit(cli.main(["diarizer", "download"]))
"""


@pytest.mark.parametrize("then", ["returns", "runs on"])
@pytest.mark.parametrize("kind", _KINDS)
def test_a_download_left_by_a_real_ctrl_c_prints_nothing(tmp_path, kind, then):
    command = subprocess.Popen(
        [sys.executable, "-c", _NOISE + _INTERRUPTED, kind, then],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert select.select([command.stdout], [], [], 60)[0], "it did not start"
        assert command.stdout.read(8) == b"fetching"
        # A signal just before the main thread goes to sleep is seen only when it wakes:
        # 5 of 500 were missed without this pause, none of 422 with 0.3 s.
        time.sleep(0.5)
        command.send_signal(signal.SIGINT)
        out, err = command.communicate(timeout=20)
    finally:
        command.kill()
        command.wait()
    assert (command.returncode, out) == (130, b", noisy")
    assert err == b"diarizer: download stopped\n"


@pytest.mark.parametrize("before", ["never", "imported", "failed"])
@pytest.mark.parametrize("now", ["same", "another", "none", "absent"])
def test_load_hub_holds_the_streams_back_only_while_it_imports(
    monkeypatch, capsys, before, now
):
    """What the last call did x what is in ``sys.modules`` at this one."""

    class Hub(types.ModuleType):
        """Prints when a part of it is imported, as the real one does."""

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            print(TOKEN)
            streams.append(sys.stdout)
            return None

    streams: list[object] = []
    monkeypatch.setattr(hf_hub, "_loaded", None)
    first = Hub("huggingface_hub")
    if before != "never":
        in_place = first if before == "imported" else None
        monkeypatch.setitem(sys.modules, "huggingface_hub", in_place)
        with contextlib.suppress(hf_hub.HubUnavailableError):
            hf_hub.load_hub()
    if now == "absent":
        monkeypatch.delitem(sys.modules, "huggingface_hub", raising=False)
        monkeypatch.setattr(sys, "meta_path", [])  # so that it is not found either
    else:
        entry = {"same": first, "another": Hub("huggingface_hub"), "none": None}[now]
        monkeypatch.setitem(sys.modules, "huggingface_hub", entry)
    streams.clear()
    swaps = []
    held_back = hf_hub._held_back
    monkeypatch.setattr(hf_hub, "_held_back", lambda: swaps.append(1) or held_back())

    outcome = (
        pytest.raises(hf_hub.HubUnavailableError)
        if now in ("none", "absent")
        else contextlib.nullcontext()
    )
    with outcome:
        hf_hub.load_hub()
    skipped = (before, now) == ("imported", "same")
    assert bool(swaps) is not skipped
    assert bool(streams) is (now in ("same", "another") and not skipped)
    assert sys.stdout not in streams
    assert capsys.readouterr() == ("", "")


# Each check that a Start makes, in an order in which nothing imported the library yet.
_START_CHECKS = {
    "speaker labels": """
cfg = SimpleNamespace(stt_service="websocket")
runtime._diarization_extra_installed = lambda: True
asyncio.run(runtime._preflight_diarization(cfg))
""",
    "speaker labels, header": "diarization_model.provenance()",
    "whisper, packages": "print(runtime._whisper_packages_missing())",
    "whisper, model on MLX": """
asyncio.run(whisper_download.ensure_whisper_model(
    "mlx-community/none", mlx=True, on_download=stop))
""",
    "whisper, model on the CPU": """
asyncio.run(whisper_download.ensure_whisper_model(
    "tiny", mlx=False, on_download=stop))
""",
}
_START = """
import asyncio, sys
from types import SimpleNamespace
from onoats import runtime
from onoats.stt import diarization_model, whisper_download

def stop():
    raise SystemExit("a download would start")

try:
    exec(sys.argv[1])
except runtime.DiarizationPreflightError as exc:
    print("refused:", exc)
except whisper_download.WhisperModelError as exc:
    print("refused:", exc)
"""


@pytest.mark.parametrize("setting", ["HF_HUB_DOWNLOAD_TIMEOUT", "HF_HUB_VERBOSITY"])
@pytest.mark.parametrize("check", _START_CHECKS)
def test_a_start_never_prints_a_token_from_an_hf_setting(tmp_path, check, setting):
    """The recorder's stdout and stderr are the run log that the app keeps."""
    result = subprocess.run(
        [sys.executable, "-c", _START, _START_CHECKS[check]],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "HF_HOME": str(tmp_path / "hf"),
            "HF_HUB_OFFLINE": "1",
            setting: TOKEN,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    shown = result.stdout + result.stderr
    assert TOKEN not in shown
    assert "Traceback" not in shown
    if setting == "HF_HUB_DOWNLOAD_TIMEOUT" and check in (
        "speaker labels",
        "whisper, model on MLX",
        "whisper, model on the CPU",
    ):
        assert "refused:" in result.stdout
        assert "check the HF_ settings" in result.stdout
