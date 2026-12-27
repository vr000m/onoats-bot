"""``onoats model status|download`` and the table that names the Whisper repo.

The commands run in a subprocess, because what they promise is a process boundary:
what is on stdout and stderr, the exit code, and what was never imported (pipecat,
``onoats.runtime``, ``mlx``, ``mlx_whisper``), since the app calls them at launch.
The hub and the download child are stubbed inside that process; only the
``HF_HOME`` cases use the real cache probe, on a temp cache.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from onoats.stt import whisper_model
from _partial_files import PartialFiles

TURBO = whisper_model.MLX_REPO_IDS["large-v3-turbo"]

# pipecat's MLXModel member for each name the recorder accepts.
_ENUM_MEMBERS = {
    "tiny": "TINY",
    "medium": "MEDIUM",
    "large-v3": "LARGE_V3",
    "large-v3-turbo": "LARGE_V3_TURBO",
    "large-v3-turbo-q4": "LARGE_V3_TURBO_Q4",
    "distil-large-v3": "DISTIL_LARGE_V3",
}


# ---------------------------------------------------------------------------
# whisper_model: the table, the default and the fallback
# ---------------------------------------------------------------------------


def test_the_table_names_exactly_the_models_the_recorder_accepts():
    assert set(whisper_model.MLX_REPO_IDS) == set(_ENUM_MEMBERS)
    assert whisper_model.DEFAULT_MODEL == "large-v3-turbo"
    assert whisper_model.DEFAULT_MODEL in whisper_model.MLX_REPO_IDS


def _pipecat_mlx_model_values() -> dict[str, str]:
    """``MLXModel``'s members, read from source: importing pipecat's Whisper module
    needs ``mlx-whisper`` on Apple Silicon, which a plain checkout lacks."""
    spec = importlib.util.find_spec("pipecat.services.whisper.stt")
    assert spec is not None and spec.origin
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
    (enum,) = (
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "MLXModel"
    )
    return {
        node.targets[0].id: node.value.value
        for node in enum.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
    }


@pytest.mark.parametrize("name", sorted(_ENUM_MEMBERS))
def test_every_repo_id_is_the_value_of_pipecats_enum(name):
    """The leaf repeats the values so it never imports pipecat; this keeps them true."""
    values = _pipecat_mlx_model_values()
    assert whisper_model.MLX_REPO_IDS[name] == values[_ENUM_MEMBERS[name]]


def test_pipecats_enum_has_no_model_the_table_lacks():
    assert set(_pipecat_mlx_model_values()) == set(_ENUM_MEMBERS.values())


@pytest.mark.parametrize("name", [None, ""])
def test_no_name_is_the_default_model(name):
    assert whisper_model.resolve_mlx_repo(name) == (TURBO, True)


@pytest.mark.parametrize("name", sorted(_ENUM_MEMBERS))
def test_a_known_name_resolves_to_its_own_repo(name):
    assert whisper_model.resolve_mlx_repo(name) == (
        whisper_model.MLX_REPO_IDS[name],
        True,
    )


@pytest.mark.parametrize("name", ["no-such-model", "large-v2", "LARGE-V3", "x/y"])
def test_an_unknown_name_falls_back_to_the_default_and_says_so(name):
    assert whisper_model.resolve_mlx_repo(name) == (TURBO, False)


def _faster_whisper_models() -> dict[str, str]:
    """``faster_whisper.utils._MODELS``, read from source (importing it loads ctranslate2)."""
    spec = importlib.util.find_spec("faster_whisper.utils")
    assert spec is not None and spec.origin
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
    (table,) = (
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) == "_MODELS" for t in node.targets)
    )
    return ast.literal_eval(table)


def test_the_cpu_table_is_faster_whispers_own():
    """The leaf repeats the table so it never imports faster-whisper; this keeps it true."""
    assert whisper_model.CPU_REPO_IDS == _faster_whisper_models()
    assert whisper_model.CPU_DEFAULT_MODEL in whisper_model.CPU_REPO_IDS


def test_the_cpu_default_is_what_the_recorder_loads(monkeypatch):
    assert whisper_model.resolve_cpu_repo(None) == whisper_model.resolve_cpu_repo("")
    assert whisper_model.resolve_cpu_repo("") == "Systran/faster-whisper-base"

    from onoats import runtime

    monkeypatch.setattr(runtime, "_mlx_available", lambda: False)
    monkeypatch.setattr(whisper_model, "CPU_DEFAULT_MODEL", "small")
    model, mlx = runtime._whisper_model(SimpleNamespace(stt_model=""))
    assert (model, mlx) == ("small", False), "the recorder has a default of its own"


@pytest.mark.parametrize("name", ["hf_SECRET", "x/y", "/some/dir", "BASE", "nova-3"])
def test_only_a_size_name_has_a_cpu_repo(name):
    assert whisper_model.resolve_cpu_repo(name) is None


def test_mlx_is_never_available_off_apple_silicon(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    assert whisper_model.mlx_available() is False


# ---------------------------------------------------------------------------
# The command, in a subprocess with the hub stubbed
# ---------------------------------------------------------------------------

_ACTIONS = [["status", "--json"], ["status"], ["download"]]
_HEAVY = ("pipecat", "onoats.runtime", "mlx", "mlx_whisper", "mlx_audio")

# Argument 1 is a JSON spec; the result goes to a file so stdout stays the command's.
_DRIVER = """
import json, sys
from pathlib import Path

spec = json.loads(sys.argv[1])
if spec["windows"]:
    # The libraries first: this is about the names that onoats itself uses.
    import asyncio, signal, subprocess, tempfile
    from huggingface_hub import snapshot_download, try_to_load_from_cache
    import os

    for name in (
        "O_CLOEXEC O_DIRECTORY O_NOCTTY O_NOFOLLOW O_NONBLOCK chown fchmod fchown fork "
        "getegid geteuid getgid getpgid getpgrp getsid getuid killpg mkfifo "
        "register_at_fork setsid"
    ).split():
        delattr(os, name)
    # Popen.kill needs no SIGKILL on Windows.
    subprocess.Popen.kill = lambda child, nine=signal.SIGKILL: child.send_signal(nine)
    for name in "SIGALRM SIGHUP SIGKILL SIGPIPE SIGQUIT SIGUSR1 SIGUSR2".split():
        delattr(signal, name)
import onoats.config
import onoats.stt.whisper_download as wd
import onoats.stt.whisper_model as wm

# Never the real src/.env of this checkout.
onoats.config._DEV_ENV_PATH = Path(spec["dev_env"])

if spec["mlx"] is not None:
    wm.mlx_installed = wm.mlx_available = lambda: spec["mlx"]
    wm.mlx_required = lambda: spec["apple"]

calls = []
if spec["folder"] != "real":
    def model_folder(model, *, mlx):
        calls.append(["model_folder", model, mlx])
        if spec["folder"] == "raise":
            raise wd.WhisperModelError("the folder is not a model")
        if spec["folder"] == "boom":
            raise RuntimeError(spec["message"])
        return "/cache/model" if spec["folder"] == "cached" else None

    wd.model_folder = model_folder

if spec["download"] != "real":
    async def ensure(model, *, mlx, on_download):
        calls.append(["ensure", model, mlx])
        on_download()  # a real download says so before it fails
        if spec["download"] == "fail":
            raise wd.WhisperModelError(spec["message"])
        if spec["download"] == "boom":
            raise RuntimeError(spec["message"])

    wd.ensure_whisper_model = ensure
elif spec["child"] is not None:
    wd._DOWNLOAD_MLX = spec["child"]

from onoats import cli

try:
    rc = cli.main(spec["argv"])
except SystemExit as exc:
    rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)

def loaded(name):
    return any(m == name or m.startswith(name + ".") for m in sys.modules)

with open(spec["out"], "w") as fh:
    json.dump(
        {"calls": calls, "heavy": [n for n in spec["heavy"] if loaded(n)]}, fh
    )
sys.exit(rc)
"""


class Run:
    def __init__(self, proc: subprocess.CompletedProcess, side: dict):
        self.rc = proc.returncode
        self.out = proc.stdout
        self.err = proc.stderr
        self.calls = side["calls"]
        self.heavy = side["heavy"]

    def json(self) -> dict:
        lines = self.out.splitlines()
        assert len(lines) == 1, f"expected one line of JSON, got {self.out!r}"
        assert self.out.endswith("\n")
        return json.loads(lines[0])


@pytest.fixture
def home(tmp_path):
    return tmp_path


def _write_config(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    dropped = {"STT_SERVICE", "STT_MODEL", "HF_TOKEN", "HF_ENDPOINT"}
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in dropped and not k.startswith(("HF_", "HUGGING", "XDG_"))
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        ONOATS_DATA_DIR=str(tmp_path / "data"),
    )
    env.update(extra)
    return env


def _run(
    tmp_path: Path,
    *argv: str,
    mlx: bool | None = True,
    apple: bool = False,
    folder: str = "none",
    download: str = "ok",
    message: str = "",
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 120,
    windows: bool = False,
    child: str | None = None,
) -> Run:
    out = tmp_path / "side.json"
    spec = {
        "argv": ["model", *argv],
        "mlx": mlx,
        "apple": apple,
        "folder": folder,
        "download": download,
        "message": message,
        "out": str(out),
        "dev_env": str(tmp_path / "dev.env"),
        "heavy": list(_HEAVY),
        "windows": windows,
        "child": child,
    }
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER, json.dumps(spec)],
        capture_output=True,
        text=True,
        env=env if env is not None else _env(tmp_path),
        cwd=cwd,
        timeout=timeout,
    )
    assert out.exists(), f"the driver did not finish:\n{proc.stderr}"
    return Run(proc, json.loads(out.read_text()))


# --- status --json: the contract the app parses ---------------------------------


@pytest.mark.parametrize("folder, cached", [("cached", True), ("none", False)])
def test_status_json_is_one_line_with_exactly_the_four_keys(home, folder, cached):
    run = _run(home, "status", "--json", folder=folder)
    assert run.rc == 0, run.err
    assert run.json() == {
        "schema": 1,
        "service": "whisper",
        "repo_id": TURBO,
        "cached": cached,
    }
    assert list(run.json()) == ["schema", "service", "repo_id", "cached"]
    assert type(run.json()["schema"]) is int
    assert type(run.json()["cached"]) is bool
    assert run.calls == [["model_folder", TURBO, True]]


def test_a_partial_snapshot_reads_as_not_cached(home):
    """A cancelled download leaves some files; model_folder answers None for it."""
    run = _run(home, "status", "--json", folder="none")
    assert run.json()["cached"] is False


def test_a_model_folder_that_is_not_a_model_reads_as_not_cached(home):
    run = _run(home, "status", "--json", folder="raise")
    assert run.rc == 0, run.err
    assert run.json()["cached"] is False


def test_an_unset_service_counts_as_whisper(home):
    run = _run(home, "status", "--json")
    assert run.rc == 0, run.err
    assert run.json()["service"] == "whisper"


def test_the_config_file_names_the_model(home):
    _write_config(home, '[stt.whisper]\nmodel = "medium"\n')
    run = _run(home, "status", "--json")
    assert run.json()["repo_id"] == whisper_model.MLX_REPO_IDS["medium"]
    assert run.calls == [["model_folder", whisper_model.MLX_REPO_IDS["medium"], True]]


def test_an_unknown_name_reports_the_default_and_keeps_stdout_clean(home):
    _write_config(home, '[stt.whisper]\nmodel = "no-such-model"\n')
    run = _run(home, "status", "--json")
    assert run.rc == 0, run.err
    assert run.json()["repo_id"] == TURBO
    assert "no-such-model" not in run.out


def test_without_json_it_still_answers_and_exits_zero(home):
    run = _run(home, "status", folder="cached")
    assert run.rc == 0, run.err
    assert run.out.strip()
    assert not run.out.lstrip().startswith("{")


# --- the service decides ------------------------------------------------------


@pytest.mark.parametrize("action", [["status", "--json"], ["status"], ["download"]])
def test_a_service_that_is_not_whisper_exits_two_with_empty_stdout(home, action):
    _write_config(home, '[stt]\nservice = "websocket"\n')
    run = _run(home, *action)
    assert run.rc == 2
    assert run.out == ""
    assert "websocket" in run.err and "whisper" in run.err.lower()
    assert run.calls == [], "a non-Whisper service must not touch the model"


@pytest.mark.parametrize("service", ["deepgram", "websocket"])
def test_the_environment_service_beats_the_file_in_both_directions(home, service):
    _write_config(home, '[stt]\nservice = "whisper"\n')
    refused = _run(home, "status", "--json", env=_env(home, STT_SERVICE=service))
    assert refused.rc == 2 and refused.out == ""

    _write_config(home, f'[stt]\nservice = "{service}"\n')
    allowed = _run(home, "status", "--json", env=_env(home, STT_SERVICE="whisper"))
    assert allowed.rc == 0, allowed.err
    assert allowed.json()["service"] == "whisper"


# --- download ------------------------------------------------------------------


def test_download_fetches_the_model_the_recorder_would_load(home):
    _write_config(home, '[stt.whisper]\nmodel = "large-v3"\n')
    run = _run(home, "download")
    assert run.rc == 0, run.err
    assert run.calls == [["ensure", whisper_model.MLX_REPO_IDS["large-v3"], True]]


def test_download_of_the_default_names_the_default_repo(home):
    run = _run(home, "download")
    assert run.rc == 0, run.err
    assert run.calls == [["ensure", TURBO, True]]


@pytest.mark.parametrize("mlx", [True, False])
@pytest.mark.parametrize("outcome", ["ok", "fail"])
def test_download_first_deletes_what_killed_downloads_left(home, mlx, outcome):
    repo = TURBO if mlx else whisper_model.CPU_REPO_IDS["base"]
    partials = PartialFiles(home / "hf" / "hub", repo)
    env = _env(home, HF_HOME=str(home / "hf"))
    # Only the download deletes anything.
    _run(home, "status", "--json", mlx=mlx, env=env)
    partials.check(deleted=False)
    run = _run(home, "download", mlx=mlx, download=outcome, env=env)
    assert run.rc == (0 if outcome == "ok" else 1), run.err
    partials.check()


_SECRETS = ("s3cret", "abc123", "hf_SECRETTOKEN")


@pytest.mark.parametrize("download", ["fail", "boom"])
def test_a_failed_download_exits_non_zero_with_one_redacted_line(home, download):
    message = (
        "could not reach https://user:s3cret@hub.example.com/models?token=abc123 "
        "(connection reset)"
    )
    run = _run(
        home,
        "download",
        download=download,
        message=message,
        env=_env(home, HF_TOKEN="hf_SECRETTOKEN"),
    )
    assert run.rc != 0
    lines = [line for line in run.err.splitlines() if line.strip()]
    assert len(lines) == 1, run.err
    for secret in _SECRETS:
        assert secret not in run.err + run.out


@pytest.mark.parametrize("name", ["", "medium", "no-such-model"])
@pytest.mark.parametrize("outcome", ["ok", "fail", "boom"])
@pytest.mark.parametrize("action", _ACTIONS)
def test_a_failure_is_one_line_and_an_answer_says_when_the_default_is_used(
    home, action, outcome, name
):
    """Name x outcome x action. The name itself is never shown."""
    download = action == ["download"]
    # For status, WhisperModelError is an answer ("not cached") and not a failure.
    failed = outcome == "boom" or (download and outcome == "fail")
    run = _run(
        home,
        *action,
        folder={"ok": "cached", "fail": "raise", "boom": "boom"}[outcome],
        download=outcome,
        message="no route",
        env=_env(home, STT_MODEL=name),
    )
    unknown = name == "no-such-model"
    note = "the configured Whisper model name is unknown; using large-v3-turbo"
    assert run.rc == (1 if failed else 0), run.err
    assert bool(run.out) is not failed
    assert len(run.err.splitlines()) == (1 if failed or unknown else 0), run.err
    assert (note in run.err) is unknown and "no-such-model" not in run.err
    assert (f"{action[0]} failed (" in run.err) is failed


# The recorder loads a folder with the model's name instead of the model, and only a
# folder: ``whisper_download.model_folder``.
@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize("there", ["nothing", "a file", "a folder", "a whole model"])
@pytest.mark.parametrize(
    ("name", "mlx"),
    # Without MLX an unknown name is refused before: it is none of faster-whisper's.
    [
        ("", True),
        ("medium", True),
        ("no-such-model", True),
        ("", False),
        ("medium", False),
    ],
)
def test_a_folder_with_the_models_name_is_no_hugging_face_model(
    home, name, mlx, there, action
):
    model = (
        whisper_model.resolve_mlx_repo(name)[0]
        if mlx
        else name or whisper_model.CPU_DEFAULT_MODEL
    )
    cwd = home / "work"
    local = cwd / model
    local.parent.mkdir(parents=True)
    if there == "a file":
        local.write_bytes(b"")
    elif there != "nothing":
        local.mkdir()
    if there == "a whole model":
        files = (
            ("config.json", "weights.npz") if mlx else ("model.bin", "vocabulary.txt")
        )
        for file in (*files, "tokenizer.json"):
            (local / file).write_bytes(b"{}")
    run = _run(
        home,
        *action,
        mlx=mlx,
        folder="real",
        cwd=cwd,
        env=_env(home, STT_MODEL=name, HF_HOME=str(home / "hf")),
    )
    if there in ("nothing", "a file"):
        assert run.rc == 0, run.err
        if "--json" in action:
            assert run.json()["cached"] is False
        return
    assert run.rc == 2 and run.out == "" and run.calls == []
    assert len(run.err.splitlines()) == 1 and "folder" in run.err, run.err
    assert model not in run.err


# Reports its own pid and that of a helper, which must not outlive it either.
_SLOW_CHILD = """
import os, subprocess, time
helper = subprocess.Popen(["sleep", "60"])
with open("PIDS.tmp", "w") as file:
    file.write(f"{os.getpid()} {helper.pid}")
os.rename("PIDS.tmp", "PIDS")
time.sleep(60)
"""
_SLOW_DOWNLOAD = """
import sys
from pathlib import Path
import onoats.config
from onoats import cli
from onoats.stt import whisper_download, whisper_model

onoats.config._DEV_ENV_PATH = Path("/nonexistent")
whisper_model.mlx_installed = lambda: True
whisper_download.model_folder = lambda model, *, mlx: None
whisper_download._DOWNLOAD_MLX = sys.argv[1]
sys.exit(cli.main(["model", "download"]))
"""


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_ctrl_c_stops_the_download_with_one_line(home):
    pids = home / "pids"
    child = _SLOW_CHILD.replace("PIDS", str(pids))
    command = subprocess.Popen(
        [sys.executable, "-c", _SLOW_DOWNLOAD, child],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(home),
    )
    try:
        deadline = time.monotonic() + 30
        while not pids.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pids.exists(), "the download did not start"
        command.send_signal(signal.SIGINT)
        out, err = command.communicate(timeout=30)
    finally:
        command.kill()
    assert (command.returncode, out) == (130, "")
    assert err == "onoats model: download stopped\n"
    deadline = time.monotonic() + 5
    left = [int(pid) for pid in pids.read_text().split()]
    while any(map(_is_running, left)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(map(_is_running, left)), "the download or its helper still runs"


# --- the CPU path: faster-whisper's repo, and never a configured value -----------

_KEY = "DGKEY0123456789abcdef0123456789abcdef01"


def test_the_cpu_path_reports_faster_whispers_repo_for_a_size_name(home):
    _write_config(home, '[stt.whisper]\nmodel = "medium"\n')
    run = _run(home, "status", "--json", mlx=False)
    assert run.rc == 0, run.err
    assert run.json()["repo_id"] == whisper_model.CPU_REPO_IDS["medium"]
    assert run.calls == [["model_folder", "medium", False]]


def test_the_cpu_path_without_a_name_is_the_base_model(home):
    run = _run(home, "status", "--json", mlx=False)
    assert run.json()["repo_id"] == whisper_model.CPU_REPO_IDS["base"]
    assert run.calls == [["model_folder", "base", False]]


@pytest.mark.parametrize("action", [["status", "--json"], ["status"], ["download"]])
def test_apple_silicon_without_mlx_whisper_has_no_model_to_fetch(home, action):
    """The recorder refuses that Start, so faster-whisper's `base` is a wrong answer."""
    run = _run(home, *action, mlx=False, apple=True)
    assert run.rc == 1
    assert run.out == ""
    assert len(run.err.strip().splitlines()) == 1 and "onoats[macos]" in run.err
    assert "--editable '.[macos]'" in run.err  # for an install from a checkout
    assert run.calls == [], "no model may be looked for or downloaded"


@pytest.mark.parametrize(
    ("system", "machine", "required"),
    [
        ("darwin", "arm64", True),
        ("darwin", "x86_64", False),
        ("linux", "aarch64", False),
        ("linux", "x86_64", False),
        ("win32", "ARM64", False),
    ],
)
def test_the_command_needs_mlx_exactly_where_the_recorder_does(
    monkeypatch, system, machine, required
):
    from onoats import runtime

    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr("platform.machine", lambda: machine)
    assert whisper_model.mlx_required() is required

    def fails(name, *args):
        raise ImportError(name)

    # None: not installed. faster-whisper is, so only mlx-whisper can be named.
    monkeypatch.setitem(sys.modules, "mlx_whisper", None)
    monkeypatch.setitem(sys.modules, "faster_whisper", object())
    monkeypatch.setattr(runtime.importlib, "import_module", fails)
    assert ("mlx-whisper" in runtime._whisper_packages_missing()) is required


@pytest.mark.parametrize("action", [["status", "--json"], ["status"], ["download"]])
def test_a_key_pasted_as_the_model_never_reaches_output_on_the_cpu_path(home, action):
    run = _run(home, *action, mlx=False, env=_env(home, STT_MODEL=_KEY))
    assert run.rc != 0
    assert run.out == ""
    assert run.err.strip() and "\n" not in run.err.strip()
    assert _KEY not in run.out + run.err and "DGKEY" not in run.out + run.err
    assert run.calls == [], "an unknown name must not touch the cache or the hub"


def test_a_failing_download_of_a_cpu_size_name_says_why_and_exits_one(home):
    _write_config(home, '[stt.whisper]\nmodel = "medium"\n')
    run = _run(home, "download", mlx=False, download="fail", message="no route")
    assert run.rc == 1
    assert run.out == ""
    assert run.err == ("onoats model: download failed (WhisperModelError: no route)\n")
    assert run.calls == [["ensure", "medium", False]]


def test_status_of_a_cpu_size_name_never_starts_that_download(home):
    _write_config(home, '[stt.whisper]\nmodel = "medium"\n')
    run = _run(home, "status", "--json", mlx=False, download="fail")
    assert run.rc == 0 and run.err == ""
    assert run.json()["repo_id"] == whisper_model.CPU_REPO_IDS["medium"]
    assert run.json()["cached"] is False
    assert run.calls == [["model_folder", "medium", False]]


@pytest.mark.parametrize("action", [["status", "--json"], ["status"], ["download"]])
def test_a_key_pasted_as_the_service_never_reaches_output(home, action):
    run = _run(home, *action, env=_env(home, STT_SERVICE=_KEY))
    assert run.rc == 2
    assert run.out == ""
    assert _KEY not in run.err and _KEY.lower() not in run.err
    assert run.calls == []


def test_the_known_service_names_are_the_recorders():
    from onoats import runtime
    from onoats.config import KNOWN_STT_SERVICES

    assert runtime.VALID_STT_SERVICES is KNOWN_STT_SERVICES


# --- a config.toml that cannot be used -------------------------------------------

_GOOD = b'[stt.whisper]\nmodel = "medium"\n'


def _put(content: bytes):
    return lambda path: path.write_bytes(content)


def _no_permission(path: Path) -> None:
    path.write_bytes(_GOOD)
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user can read every file")


def _link(target: str, content: bytes | None):
    def make(path: Path) -> None:
        if content is not None:
            path.with_name(target).write_bytes(content)
        path.symlink_to(path.with_name(target))

    return make


def _parent_is_a_file(path: Path) -> None:
    path.parent.rmdir()
    path.parent.write_bytes(b"")


def _no_parent(path: Path) -> None:
    path.parent.rmdir()


# What is at config.toml, and the model it names; None: it cannot be used.
_CONFIGS = {
    "absent": (lambda path: None, "large-v3-turbo"),
    "no config folder": (_no_parent, "large-v3-turbo"),
    "a link to nothing": (_link("gone.toml", None), "large-v3-turbo"),
    "empty": (_put(b""), "large-v3-turbo"),
    "valid": (_put(_GOOD), "medium"),
    "a link to a valid file": (_link("real.toml", _GOOD), "medium"),
    "as large as is read": (_put(_GOOD + b"#" * ((1 << 20) - len(_GOOD))), "medium"),
    "too large": (_put(_GOOD + b"#" * (1 << 20)), None),
    "stt is text": (_put(b'stt = "whisper"\n'), None),
    "stt is empty text": (_put(b'stt = ""\n'), None),
    "stt is a number": (_put(b"stt = 5\n"), None),
    "stt is a boolean": (_put(b"stt = false\n"), None),
    "stt is a list": (_put(b'stt = ["whisper"]\n'), None),
    "stt is a list of tables": (_put(b'[[stt]]\nservice = "whisper"\n'), None),
    "not TOML": (_put(b'[stt\nservice = "s3cret"\n'), None),
    "not UTF-8": (_put(b'[stt]\nservice = "\xff"\n'), None),
    "a folder": (Path.mkdir, None),
    "a FIFO": (os.mkfifo, None),
    "no permission": (_no_permission, None),
    "a file where its folder should be": (_parent_is_a_file, None),
}


# Windows has no FIFO and no such file mode.
_POSIX_ONLY = {"a FIFO", "no permission"}


@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize(
    ("what", "windows"),
    [(what, False) for what in _CONFIGS]
    + [(what, True) for what in _CONFIGS if what not in _POSIX_ONLY],
)
def test_only_a_config_that_does_not_exist_means_the_defaults(
    home, action, what, windows
):
    """Any other that cannot be used is one line and no answer: the default model's
    answer, or its download, is for a model that nobody chose."""
    make, model = _CONFIGS[what]
    path = home / "config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True)
    make(path)
    # Without ONOATS_DATA_DIR every other command reads the config for it first.
    env = _env(home)
    del env["ONOATS_DATA_DIR"]
    run = _run(home, *action, env=env, timeout=30, windows=windows)
    if model is None:
        _refused_config(home, run)
        return
    assert run.rc == 0 and run.err == "", run.err
    call = "ensure" if action == ["download"] else "model_folder"
    assert run.calls == [[call, whisper_model.MLX_REPO_IDS[model], True]]


def _refused_config(home: Path, run: Run) -> None:
    assert run.rc == 1
    assert run.out == ""
    assert len(run.err.splitlines()) == 1 and "config.toml" in run.err, run.err
    assert "s3cret" not in run.err and str(home) not in run.err
    assert run.calls == []


@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize("folder", ["/dev/null", "~no-such-user-s3cret"])
def test_a_config_home_that_cannot_be_used_is_refused_too(home, action, folder):
    run = _run(home, *action, env=_env(home, XDG_CONFIG_HOME=folder))
    _refused_config(home, run)


@pytest.mark.parametrize(
    "text",
    [
        'storage = "/data"\n',  # not a table, but no business of this command
        "[stt]\nservice = 5\n",
        '[stt]\nwhisper = "medium"\n',
        "[stt.whisper]\nmodel = 5\n",
        "",
    ],
)
def test_other_wrong_types_give_no_traceback(home, text):
    _write_config(home, text)
    env = _env(home)
    del env["ONOATS_DATA_DIR"]
    run = _run(home, "status", "--json", env=env)
    refused = "service = 5" in text
    assert run.rc == (2 if refused else 0), run.err
    assert "Traceback" not in run.err
    if not refused:
        assert run.json()["repo_id"] == TURBO


def test_unreadable_secrets_do_not_matter(home):
    path = home / "config" / "onoats" / "secrets.env"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"DEEPGRAM_API_KEY=\xff\n")
    run = _run(home, "status", "--json")
    assert run.rc == 0 and run.err == ""


@pytest.mark.parametrize("ends", ["ok", "fails"])
def test_a_download_child_needs_no_name_that_windows_lacks(home, ends):
    """The real child process and its cleanup; only the script it runs is replaced."""
    child = "" if ends == "ok" else "raise OSError('no')"
    run = _run(home, "download", download="real", child=child, windows=True)
    assert run.rc == 1 and run.out == ""
    said = "still missing after the download" if ends == "ok" else "(OSError)"
    assert said in run.err and len(run.err.splitlines()) == 1, run.err


# --- nothing heavy is imported ---------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--json"],
        ["status"],
        ["download"],
        ["status", "--help"],
    ],
)
@pytest.mark.parametrize("mlx", [True, False, None])
def test_the_commands_import_no_recorder_pipecat_or_mlx(home, argv, mlx):
    """With ``mlx`` None the real probe runs: it may look for ``mlx_whisper``, never
    import it."""
    run = _run(home, *argv, mlx=mlx)
    assert run.heavy == [], run.heavy


# --- every input that picks the model ------------------------------------------

_INPUTS = [
    # (id, STT_MODEL, [stt.whisper].model, [stt].model)
    ("nothing set", None, None, None),
    ("env only", "medium", None, None),
    ("own table only", None, "large-v3", None),
    ("shared key only", None, None, "tiny"),
    ("shared key beats the default", None, None, "distil-large-v3"),
    ("own table beats shared", None, "large-v3-turbo-q4", "tiny"),
    ("env beats both files", "medium", "large-v3", "tiny"),
    ("unknown in env", "no-such-model", None, None),
    ("unknown in own table", None, "no-such-model", "tiny"),
    ("another service's name in the shared key", None, None, "nova-3"),
]


def _toml(own: str | None, shared: str | None) -> str:
    stt = '[stt]\nservice = "whisper"\n'
    if shared:
        stt += f'model = "{shared}"\n'
    if own:
        stt += f'\n[stt.whisper]\nmodel = "{own}"\n'
    return stt


@pytest.mark.parametrize(
    ("env_model", "own", "shared"),
    [row[1:] for row in _INPUTS],
    ids=[row[0] for row in _INPUTS],
)
def test_status_names_the_repo_the_recorder_loads(
    home, monkeypatch, env_model, own, shared
):
    """One answer to "which model", whichever setting named it."""
    from onoats import runtime
    from onoats.config import load_config

    _write_config(home, _toml(own, shared))
    env = _env(home, **({"STT_MODEL": env_model} if env_model else {}))

    for key in ("STT_SERVICE", "STT_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", env["XDG_CONFIG_HOME"])
    if env_model:
        monkeypatch.setenv("STT_MODEL", env_model)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    repo, is_mlx = runtime._whisper_model(load_config())
    assert is_mlx

    run = _run(home, "status", "--json", env=env)
    assert run.rc == 0, run.err
    assert run.json()["repo_id"] == repo
    assert run.calls == [["model_folder", repo, True]]


# --- src/.env of a checkout: the recorder loads it, so the command must ----------

_RECORDER = """
import sys
from pathlib import Path
import onoats.config

onoats.config._DEV_ENV_PATH = Path(sys.argv[1])
if sys.argv[2] == "dual":
    import onoats.dual
else:
    import onoats.__main__
from onoats import runtime

runtime._mlx_available = lambda: True
cfg = onoats.config.load_config()
print(cfg.stt_service, runtime._whisper_model(cfg)[0])
"""


def _recorder_model(home: Path, entry: str, env: dict[str, str]) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-c", _RECORDER, str(home / "dev.env"), entry],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


@pytest.mark.parametrize("in_file", [None, "tiny"])
@pytest.mark.parametrize("in_dev_env", [None, "medium", "${X:-tiny}"])
@pytest.mark.parametrize("in_shell", [None, "large-v3"])
def test_a_checkouts_dev_env_picks_the_same_model_for_command_and_recorder(
    home, in_shell, in_dev_env, in_file
):
    if in_file:
        _write_config(home, f'[stt.whisper]\nmodel = "{in_file}"\n')
    if in_dev_env:
        (home / "dev.env").write_text(f"STT_MODEL={in_dev_env}\n")
    env = _env(home, **({"STT_MODEL": in_shell} if in_shell else {}))
    # The shell wins, then src/.env, whose `${}` is no reference, then config.toml.
    name = in_shell or in_dev_env or in_file
    repo = whisper_model.resolve_mlx_repo(name)[0]
    assert _recorder_model(home, "dual", env) == ["whisper", repo]
    assert _recorder_model(home, "single", env) == ["whisper", repo]

    status = _run(home, "status", "--json", env=env)
    assert status.rc == 0, status.err
    assert status.json()["repo_id"] == repo
    download = _run(home, "download", env=env)
    assert download.calls == [["ensure", repo, True]]


def test_the_service_and_the_config_folder_can_come_from_the_dev_env(home):
    (home / "dev.env").write_text("STT_SERVICE=deepgram\n")
    assert _recorder_model(home, "dual", _env(home))[0] == "deepgram"
    assert _run(home, "status", "--json").rc == 2

    other = home / "other"
    _write_config(other, '[stt.whisper]\nmodel = "medium"\n')
    (home / "dev.env").write_text(f"XDG_CONFIG_HOME={other / 'config'}\n")
    env = _env(home)
    del env["XDG_CONFIG_HOME"]
    medium = whisper_model.MLX_REPO_IDS["medium"]
    assert _recorder_model(home, "dual", env) == ["whisper", medium]
    assert _run(home, "status", "--json", env=env).json()["repo_id"] == medium


_DEV = b"STT_MODEL=medium\n"

# What is at src/.env, and the model it names; None: it cannot be used. The recorder
# reads it with the same function, so what that ignores is ignored here too.
_DEV_ENVS = {
    "absent": (lambda path: None, "large-v3-turbo"),
    "a folder": (Path.mkdir, "large-v3-turbo"),
    "a link to nothing": (_link("gone.env", None), "large-v3-turbo"),
    "empty": (_put(b""), "large-v3-turbo"),
    "valid": (_put(_DEV), "medium"),
    "a link to a valid file": (_link("real.env", _DEV), "medium"),
    "not UTF-8": (_put(b"STT_MODEL=\xff\n"), None),
    "no permission": (_no_permission, None),
}


@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize("what", _DEV_ENVS)
def test_a_dev_env_is_used_ignored_or_refused_in_one_line(home, action, what):
    make, model = _DEV_ENVS[what]
    make(home / "dev.env")
    run = _run(home, *action)
    if model is None:
        assert run.rc == 1 and run.out == "" and run.calls == []
        assert run.err.startswith("onoats model: src/.env cannot be read (")
        assert len(run.err.splitlines()) == 1
        return
    assert run.rc == 0 and run.err == ""
    assert run.calls[0][1] == whisper_model.MLX_REPO_IDS[model]


@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize("name, rc, errors", [("medium", 0, 0), ("no-such-size", 2, 1)])
def test_a_dev_env_line_that_does_not_parse_adds_no_line(
    home, action, name, rc, errors
):
    """The recorder skips that line and uses the others, so the command does too."""
    (home / "dev.env").write_text(f"bad dotenv line\nSTT_MODEL={name}\n")
    run = _run(home, *action, mlx=False)
    assert (run.rc, len(run.err.splitlines())) == (rc, errors), run.err
    assert run.out == "" if rc else run.calls[0][1] == name


@pytest.mark.parametrize("action", ["status", "download"])
@pytest.mark.parametrize(
    ("command_name", "prefix"), [("model", "onoats model"), ("diarizer", "diarizer")]
)
def test_ctrl_c_while_the_settings_are_read_is_one_line(
    home, command_name, prefix, action
):
    """A program that serves src/.env can keep the command waiting."""
    fifo = home / "dev.env"
    os.mkfifo(fifo)
    code = (
        "import sys; from pathlib import Path; import onoats.config\n"
        "onoats.config._DEV_ENV_PATH = Path(sys.argv[1])\n"
        "from onoats import cli; sys.exit(cli.main(sys.argv[2:]))"
    )
    command = subprocess.Popen(
        [sys.executable, "-c", code, str(fifo), command_name, action],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(home),
    )
    writer = None
    try:
        deadline = time.monotonic() + 30
        while writer is None and time.monotonic() < deadline:
            try:  # opens only once the command has the other end open
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                time.sleep(0.02)
        assert writer is not None, "the command did not open src/.env"
        # Between its open and its read Python only notes a signal, and then waits.
        time.sleep(0.5)
        command.send_signal(signal.SIGINT)
        out, err = command.communicate(timeout=30)
    finally:
        command.kill()
        if writer is not None:
            os.close(writer)
    assert (command.returncode, out, err) == (
        130,
        "",
        f"{prefix}: {action} stopped\n",
    )


def test_a_dev_env_that_a_program_serves_through_a_fifo_is_read(home):
    """Password managers do that, and python-dotenv supports it. So it is not refused
    as a FIFO at config.toml is: the recorder reads it too."""
    fifo = home / "dev.env"
    os.mkfifo(fifo)
    writer = threading.Thread(target=fifo.write_bytes, args=(_DEV,), daemon=True)
    writer.start()
    run = _run(home, "status", "--json", timeout=30)
    assert run.json()["repo_id"] == whisper_model.MLX_REPO_IDS["medium"], run.err


# --- the real cache probe, on a temp HF_HOME -----------------------------------


def _fill_cache(hf_home: Path, repo: str, *, weights: bool) -> None:
    """A snapshot the way huggingface_hub lays it out: refs/main and snapshots/<sha>."""
    folder = hf_home / "hub" / ("models--" + repo.replace("/", "--"))
    snapshot = folder / "snapshots" / "0123456789abcdef"
    snapshot.mkdir(parents=True)
    (folder / "refs").mkdir()
    (folder / "refs" / "main").write_text("0123456789abcdef")
    (snapshot / "config.json").write_text("{}")
    if weights:
        (snapshot / "weights.safetensors").write_bytes(b"\0")


def _status_in(home: Path, hf_home: Path) -> Run:
    return _run(
        home,
        "status",
        "--json",
        folder="real",
        env=_env(home, HF_HOME=str(hf_home)),
    )


def test_hf_home_with_the_whole_file_set_reads_as_cached(home):
    hf_home = home / "hf"
    _fill_cache(hf_home, TURBO, weights=True)
    run = _status_in(home, hf_home)
    assert run.rc == 0, run.err
    assert run.json()["cached"] is True
    assert run.heavy == []


def test_an_empty_hf_home_reads_as_not_cached(home):
    hf_home = home / "hf"
    hf_home.mkdir()
    run = _status_in(home, hf_home)
    assert run.rc == 0, run.err
    assert run.json()["cached"] is False


def test_a_cache_without_the_weights_reads_as_not_cached(home):
    hf_home = home / "hf"
    _fill_cache(hf_home, TURBO, weights=False)
    run = _status_in(home, hf_home)
    assert run.json()["cached"] is False


def test_the_cache_of_another_model_does_not_count(home):
    hf_home = home / "hf"
    _fill_cache(hf_home, whisper_model.MLX_REPO_IDS["tiny"], weights=True)
    assert _status_in(home, hf_home).json()["cached"] is False
