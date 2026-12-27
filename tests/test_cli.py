"""CLI dispatch: --help, subcommand routing (heavy entrypoints mocked), flush."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from onoats import cli


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("KODA_DATA_DIR", raising=False)
    return tmp_path / "data"


# ---------------------------------------------------------------------------
# --help short-circuits before any heavy import
# ---------------------------------------------------------------------------


def test_top_level_help_no_command(capsys):
    rc = cli.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "onoats" in out
    for sub in (
        "init",
        "bot",
        "bot-single",
        "flush",
        "stop",
        "convert",
        "devices",
        "status",
        "model",
    ):
        assert sub in out


def test_top_level_help_flag(capsys):
    rc = cli.main(["--help"])
    assert rc == 0
    assert "usage" in capsys.readouterr().out.lower()


def _version_output(capsys, argv):
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code or 0
    return rc, capsys.readouterr()


def test_version_is_one_line_in_the_format_the_app_parses(capsys):
    """The app accepts only ``^onoats [0-9]+\\.[0-9]+\\.[0-9]+$`` on one line."""
    import re

    rc, captured = _version_output(capsys, ["--version"])
    assert rc == 0
    assert re.fullmatch(r"onoats [0-9]+\.[0-9]+\.[0-9]+\n", captured.out), captured.out
    assert captured.err == ""


def test_version_is_the_installed_distribution_version(capsys):
    from importlib.metadata import version

    _rc, captured = _version_output(capsys, ["--version"])
    assert captured.out == f"onoats {version('onoats')}\n"


def test_version_needs_no_config_or_data_dir(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "does" / "not" / "exist"))
    rc, captured = _version_output(capsys, ["--version"])
    assert rc == 0 and captured.out.startswith("onoats ")
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (["--version", "status"], "--version on its own"),
        (["--version", "model", "status"], "unrecognized arguments"),
        (["--version", "--version"], "--version on its own"),
        (["--vers"], "--version on its own"),
        (["--v"], "--version on its own"),
        (["--", "status"], "expected a command first"),
        (["--version", "nonsense"], "invalid choice"),
        (["--version", "--nonsense"], "unrecognized arguments"),
        (["--version=1"], "ignored explicit argument"),
        (["--versions"], "unrecognized arguments"),
        (["status", "--version"], "unrecognized arguments"),
        (["stop", "--vers"], "unrecognized arguments"),
        (["model", "status", "--version"], "unrecognized arguments"),
        # --help wins, as argparse has it everywhere.
        (["--version", "--help"], None),
        (["--version", "-h"], None),
        (["--help", "--version"], None),
        (["--version", "model", "--help"], None),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else "",
)
def test_only_version_on_its_own_prints_the_version(capsys, argv, says):
    """Every other line with it is an error that says something, never a silent one,
    or the help that it asks for."""
    rc, captured = _version_output(capsys, argv)
    if says is None:
        assert rc == 0 and captured.err == ""
        assert captured.out.startswith("usage: onoats")
        return
    assert rc == 2
    assert captured.out == ""
    assert "usage: onoats" in captured.err and says in captured.err


def test_model_is_a_routed_command_with_two_actions(capsys):
    assert "model" in cli._HANDLERS
    rc, captured = _version_output(capsys, ["model", "--help"])
    assert rc == 0
    assert "status" in captured.out and "download" in captured.out


def test_model_without_a_known_action_errors():
    with pytest.raises(SystemExit) as exc:
        cli.main(["model", "nonsense"])
    assert exc.value.code != 0


def test_unknown_command_errors():
    with pytest.raises(SystemExit) as exc:
        cli.main(["nonsense"])
    assert exc.value.code != 0


# ---------------------------------------------------------------------------
# Subcommand routing — each heavy entrypoint is patched
# ---------------------------------------------------------------------------


def test_bot_routes_to_dual(monkeypatch):
    called = {}
    snapshot = SimpleNamespace(audio_source="portaudio")

    def fake_main(argv=None, *, session_config=None, config=None):
        called["argv"] = argv
        called["session_config"] = session_config
        called["config"] = config
        return 0

    monkeypatch.setattr(
        "onoats.runtime.RecorderSessionConfig.capture", lambda _config: snapshot
    )
    monkeypatch.setattr("onoats.dual.main", fake_main)
    rc = cli.main(["bot", "--live-terminal"])
    assert rc == 0
    assert called["argv"] == ["--live-terminal"]
    assert called["session_config"] is None
    assert called["config"].audio_source == "portaudio"


def test_bot_help_under_socket_does_not_enter_supervisor(monkeypatch, capsys):
    """`onoats bot --help` must print bot help even under AUDIO_SOURCE=socket.

    The bot's own parser resolves --help (and arg errors) BEFORE _cmd_bot picks
    a backend, so a help request never enters the socket supervisor — which
    would otherwise require/spawn ONOATS_CAPTURER_BIN just to answer --help,
    regressing the "subcommand help resolves without booting services" contract.
    """
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    monkeypatch.delenv("ONOATS_CAPTURER_BIN", raising=False)

    def _boom(rest):
        raise AssertionError("socket supervisor entered for a --help request")

    monkeypatch.setattr(cli, "_run_socket_supervisor", _boom)

    with pytest.raises(SystemExit) as exc:
        cli.main(["bot", "--help"])
    assert exc.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_bot_source_socket_flag_enters_supervisor(monkeypatch):
    """`--source socket` selects the supervisor even when env/config say portaudio."""
    monkeypatch.setenv("AUDIO_SOURCE", "portaudio")
    called = {}

    def fake_supervisor(rest, *, config=None):
        called["rest"] = rest
        called["config"] = config
        return 0

    monkeypatch.setattr(cli, "_run_socket_supervisor", fake_supervisor)
    rc = cli.main(["bot", "--source", "socket"])
    assert rc == 0
    assert called["rest"] == ["--source", "socket"]
    assert called["config"].audio_source == "socket"


def test_bot_source_portaudio_flag_overrides_socket_env(monkeypatch):
    """`--source portaudio` wins over AUDIO_SOURCE=socket (flag > env > config)."""
    monkeypatch.setenv("AUDIO_SOURCE", "socket")

    def _boom(rest, **_kwargs):
        raise AssertionError("supervisor entered despite --source portaudio")

    monkeypatch.setattr(cli, "_run_socket_supervisor", _boom)
    called = {}
    monkeypatch.setattr("onoats.dual.main", _recorder(called))
    rc = cli.main(["bot", "--source", "portaudio"])
    assert rc == 0
    assert called["argv"] == ["--source", "portaudio"]


def test_bot_source_rejects_unknown_backend(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["bot", "--source", "alsa"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["portaudio", "socket"])
def test_bot_captures_snapshot_at_backend_ownership_boundary(monkeypatch, source):
    snapshot = SimpleNamespace(audio_source=source)
    captures: list[object] = []
    received: list[object] = []

    def capture(_config=None):
        captures.append(snapshot)
        return snapshot

    def dual_main(_rest, *, session_config=None, config=None):
        received.append((session_config, config))
        return 0

    def supervisor(_rest, *, config=None):
        received.append(config)
        return 0

    monkeypatch.setattr("onoats.runtime.RecorderSessionConfig.capture", capture)
    monkeypatch.setattr("onoats.dual.main", dual_main)
    monkeypatch.setattr(cli, "_run_socket_supervisor", supervisor)

    assert cli.main(["bot", "--source", source]) == 0
    if source == "portaudio":
        assert captures == []
        assert len(received) == 1
        assert received[0][0] is None
        assert received[0][1].audio_source == "portaudio"
    else:
        assert captures == []
        assert len(received) == 1
        assert received[0].audio_source == "socket"


def _recorder(called):
    def fake_main(argv=None, **kwargs):
        called["argv"] = argv
        called.update(kwargs)
        return 0

    return fake_main


def test_bot_single_routes_to_main(monkeypatch):
    called = {}
    monkeypatch.setattr("onoats.__main__.main", _recorder(called))
    rc = cli.main(["bot-single", "--category", "work"])
    assert rc == 0
    assert called["argv"] == ["--category", "work"]


@pytest.mark.parametrize(
    "entrypoint",
    [
        pytest.param("onoats.__main__", id="bot-single"),
        pytest.param("onoats.dual", id="bot"),
    ],
)
def test_invalid_category_emits_exact_machine_tag_and_separate_explanation(
    entrypoint, capsys
):
    """Producer output keeps the machine contract independent of human prose."""
    from importlib import import_module

    from onoats.categories import INVALID_CATEGORY_ERROR_TAG

    module = import_module(entrypoint)
    rc = module.main(["--category", "seminars"])

    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert rc == 1
    assert captured.out == ""
    assert lines[0] == INVALID_CATEGORY_ERROR_TAG
    assert lines[1].startswith("Error: --category must be one of:")
    assert "seminars" in lines[1]
    assert INVALID_CATEGORY_ERROR_TAG not in lines[1]


def test_convert_routes_and_defaults_to_once(monkeypatch):
    called = {}
    monkeypatch.setattr("onoats.convert.main", _recorder(called))
    # bare `onoats convert` defaults to --once
    assert cli.main(["convert"]) == 0
    assert called["argv"] == ["--once"]


def test_convert_forwards_explicit_args(monkeypatch):
    called = {}
    monkeypatch.setattr("onoats.convert.main", _recorder(called))
    assert cli.main(["convert", "--once", "--data-dir", "/tmp/x"]) == 0
    assert called["argv"] == ["--once", "--data-dir", "/tmp/x"]


def test_init_routes(monkeypatch):
    called = {}
    monkeypatch.setattr("onoats.init.main", _recorder(called))
    assert cli.main(["init", "--categories", "work"]) == 0
    assert called["argv"] == ["--categories", "work"]


def test_devices_routes(monkeypatch):
    """`devices` enumerates via pyaudio; patch PyAudio so no real device needed."""

    class FakePA:
        def get_device_count(self):
            return 1

        def get_device_info_by_index(self, i):
            return {
                "name": "Fake Mic",
                "maxInputChannels": 1,
                "maxOutputChannels": 0,
                "defaultSampleRate": 16000.0,
            }

        def terminate(self):
            pass

    import sys
    import types

    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.PyAudio = FakePA
    monkeypatch.setitem(sys.modules, "pyaudio", fake_pyaudio)
    rc = cli.main(["devices"])
    assert rc == 0


def _install_fake_pyaudio(monkeypatch):
    class FakePA:
        def get_device_count(self):
            return 0

        def get_device_info_by_index(self, i):  # pragma: no cover - count is 0
            raise IndexError(i)

        def terminate(self):
            pass

    import sys
    import types

    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.PyAudio = FakePA
    monkeypatch.setitem(sys.modules, "pyaudio", fake_pyaudio)


def test_devices_socket_note(monkeypatch, capsys):
    """Under AUDIO_SOURCE=socket the enumeration gets the PortAudio-only note —
    the native capturer binds the default input / default-output tap, never a
    device from this list (release-plan Phase 5)."""
    _install_fake_pyaudio(monkeypatch)
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    assert cli.main(["devices"]) == 0
    out = capsys.readouterr().out
    assert "PortAudio-only" in out
    assert "onoats status" in out


def test_devices_no_note_on_portaudio(monkeypatch, capsys):
    _install_fake_pyaudio(monkeypatch)
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    assert cli.main(["devices"]) == 0
    assert "PortAudio-only" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_not_running(capsys, _isolate_env):
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not running" in out.lower()
    assert str(_isolate_env) in out


def test_status_running(capsys, _isolate_env, monkeypatch):
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\nonoats-bot\ncmd\n0.0\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_process_alive", lambda pid: True)
    # Live readback matches the stored fingerprint → genuine recorder.
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: "cmd")
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "RUNNING" in out
    assert "4242" in out


def test_status_recycled_pid_reports_stopped(capsys, _isolate_env, monkeypatch):
    """A stale pid file whose pid the kernel reassigned to an unrelated
    program must NOT report RUNNING: kill(0) says alive, but the cmdline
    fingerprint mismatch proves pid recycling."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_process_alive", lambda pid: True)
    monkeypatch.setattr(
        "onoats._vendor.pid._live_ps_cmdline", lambda pid: "/usr/bin/some-imposter"
    )
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "RUNNING" not in out
    assert "not running" in out.lower()


def test_status_indeterminate_ps_probe_stays_running(capsys, _isolate_env, monkeypatch):
    """A failed ``ps`` readback is indeterminate, not proof of recycling —
    the read-only verdict must not flap a live recorder to stopped."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_process_alive", lambda pid: True)
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: None)
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "RUNNING" in out


@pytest.mark.parametrize(
    ("pid_file", "alive", "ps_cmdline", "running"),
    [
        (False, True, "cmd", False),
        (True, False, "cmd", False),
        (True, True, "cmd", True),
        (True, True, "/usr/bin/some-imposter", False),
        (True, True, None, True),
    ],
)
def test_status_and_status_json_share_one_liveness_verdict(
    capsys, _isolate_env, monkeypatch, pid_file, alive, ps_cmdline, running
):
    import json

    from onoats import app_view, effective

    monkeypatch.setattr(
        app_view,
        "read_app_cli_path",
        lambda caller_env=None, **kw: (effective.Resolved("/x", "app-default"), None),
    )
    if pid_file:
        pid_path = cli._pid_path(_isolate_env)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text("4242\nonoats-bot\ncmd\n0.0\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_process_alive", lambda pid: alive)
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: ps_cmdline)
    owner = cli._identity_checked_liveness
    calls = []
    monkeypatch.setattr(
        cli, "_identity_checked_liveness", lambda d: calls.append(d) or owner(d)
    )

    assert cli.main(["status"]) == 0
    human = capsys.readouterr().out
    assert cli.main(["status", "--json"]) == 0
    obj = json.loads(capsys.readouterr().out)

    assert ("Recorder: RUNNING (pid 4242)" in human) is running
    assert obj["recorder"]["running"] is running
    assert obj["recorder"]["pid"] == (4242 if running else None)
    assert calls == [_isolate_env, _isolate_env]


# Every command but ``status``, by whether it reads or writes a data folder.
_DATA_DIR = {"bot", "bot-single", "flush", "stop", "convert"}
_NO_DATA_DIR = {"init", "devices", "deepgram-key", "diarizer", "model"}


def test_every_command_is_listed_as_using_a_data_folder_or_not():
    assert _DATA_DIR | _NO_DATA_DIR | {"status"} == set(cli._HANDLERS)


@pytest.mark.parametrize(
    ("command", "rest", "is_json"),
    [
        ("status", ["--json"], True),
        ("status", ["--js"], True),
        ("status", ["--json", "--app-view"], True),
        ("status", ["--data-dir", "/x", "--json"], True),
        ("status", ["--json", "--data-dir=/x"], True),
        ("status", [], False),
        ("status", ["--app-view"], False),
        ("status", ["--data-dir=--json"], False),
        ("status", ["--data-dir"], False),
        ("status", ["--json", "--bogus"], False),
        ("status", ["-h", "--json"], False),
        *((command, ["--json"], False) for command in sorted(_DATA_DIR | _NO_DATA_DIR)),
    ],
)
def test_config_data_dir_apply_is_skipped_only_for_status_json(
    monkeypatch, capsys, command, rest, is_json
):
    """Every command that uses a data folder applies config.toml's data_dir first,
    except a well-formed ``status --json``."""
    applied = []
    monkeypatch.setattr(cli, "_apply_config_data_dir", lambda: applied.append(1))
    monkeypatch.setattr(cli, "_HANDLERS", dict.fromkeys(cli._HANDLERS, lambda r: 0))
    assert cli._is_status_json(command, rest) is is_json
    assert cli.main([command, *rest]) == 0
    assert bool(applied) is (command in {*_DATA_DIR, "status"} and not is_json)
    assert capsys.readouterr() == ("", "")


def _status_json_subprocess(env: dict[str, str]):
    import json
    import subprocess
    import sys

    code = (
        "import onoats.app_view as a, onoats.effective as e\n"
        "a.read_app_cli_path = lambda caller_env=None, **k: "
        "(e.Resolved('/x', 'app-default'), None)\n"
        "from onoats import cli\n"
        "raise SystemExit(cli.main(['status', '--json']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr
    return json.loads(proc.stdout)


def _bad_config_env(tmp_path, shape: str) -> dict[str, str]:
    import os

    home = tmp_path / "home"
    cfg_dir = tmp_path / "config" / "onoats"
    cfg_dir.mkdir(parents=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    if shape == "invalid-utf8":
        (cfg_dir / "config.toml").write_bytes(b'[storage]\ndata_dir = "\xff"\n')
    elif shape == "fifo":
        os.mkfifo(cfg_dir / "config.toml")
    elif shape == "unknown-user":
        env["XDG_CONFIG_HOME"] = "~onoats-no-such-user-xyz/cfg"
    return env


@pytest.mark.parametrize(
    ("shape", "where"),
    [("invalid-utf8", "config"), ("fifo", "config"), ("unknown-user", "config_path")],
)
def test_status_json_reports_an_unusable_config_inside_the_json(tmp_path, shape, where):
    obj = _status_json_subprocess(_bad_config_env(tmp_path, shape))
    assert [e["where"] for e in obj["errors"] if e["where"] == where] == [where]
    assert obj["data_root"]["cli"]["source"] in ("default", "env:XDG_DATA_HOME")


@pytest.mark.parametrize(
    ("shape", "exc"),
    [("invalid-utf8", UnicodeDecodeError), ("unknown-user", RuntimeError)],
)
def test_human_status_still_applies_the_config_first(tmp_path, monkeypatch, shape, exc):
    """Unchanged for every other invocation: the apply step runs (and raises)."""
    for key, value in _bad_config_env(tmp_path, shape).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    with pytest.raises(exc):
        cli.main(["status"])


def test_status_portaudio_shows_configured_device_names(
    capsys, _isolate_env, monkeypatch, tmp_path
):
    """PortAudio fallback path: `onoats status` surfaces the [devices] names the
    recorder binds by (the wrong-device guard — release-plan Phase 5)."""
    cfg_dir = tmp_path / "config" / "onoats"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        '[devices]\nmic = "Built-in Mic"\nsystem = "BlackHole 2ch"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)  # default: portaudio
    monkeypatch.delenv("MIC_INPUT_DEVICE", raising=False)
    monkeypatch.delenv("SYSTEM_INPUT_DEVICE", raising=False)

    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "configured mic (PortAudio): Built-in Mic (from config)" in out
    assert "configured system (PortAudio): BlackHole 2ch (from config)" in out


def test_status_portaudio_defaults_without_devices_config(
    capsys, _isolate_env, monkeypatch
):
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    monkeypatch.delenv("MIC_INPUT_DEVICE", raising=False)
    monkeypatch.delenv("SYSTEM_INPUT_DEVICE", raising=False)

    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "configured mic (PortAudio): <system default> (default)" in out
    assert "configured system (PortAudio): <not configured> (default)" in out


def test_status_socket_hides_portaudio_config_lines(capsys, _isolate_env, monkeypatch):
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "configured mic (PortAudio)" not in out


# A frozen capture of the human ``cli.main(["status"])`` output as of commit
# 6fe050ebaee5092096522c7e793a162b6cf41cdc (before ``status --json`` existed), run
# against a controlled data dir; ``<DATA>`` stands for it.
_GOLDEN_STATUS_EMPTY = (
    "Data dir: <DATA>\n"
    "PID file: <DATA>/.active/onoats.pid\n"
    "Status file: <DATA>/.active/onoats.status.json\n"
    "Recorder: not running (no valid pid file)\n"
    "  configured mic (PortAudio): <system default> (default)\n"
    "  configured system (PortAudio): <not configured> (default)\n"
)
_GOLDEN_STATUS_STALE = (
    "Data dir: <DATA>\n"
    "PID file: <DATA>/.active/onoats.pid\n"
    "Status file: <DATA>/.active/onoats.status.json\n"
    "Recorder: stale pid file (pid 4242 not running)\n"
    "  note: stale status file (claims running, pid not alive) \u2014 reporting stopped\n"
    "  audio source: socket\n"
    "  STT: ws test\n"
    "  mic device: Mic (uid=m)\n"
    "  system device: Sys (uid=s)\n"
    "  warning: mic: silent; stt-system: down\n"
    "  last rotation: 1700000000.0\n"
    "  configured mic (PortAudio): <system default> (default)\n"
    "  configured system (PortAudio): <not configured> (default)\n"
)


@pytest.fixture
def _golden_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    monkeypatch.setattr(cli, "_process_alive", lambda pid: False)
    return tmp_path / "data"


def test_human_status_output_is_byte_identical_to_pre_change(capsys, _golden_env):
    data = _golden_env
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert out == _GOLDEN_STATUS_EMPTY.replace("<DATA>", str(data))

    from onoats import status as status_file

    pid_path = cli._pid_path(data)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\nonoats-bot\ncmd\n0.0\n", encoding="utf-8")
    status_file.write_status(
        data,
        status_file.StatusRecord(
            schema=status_file.STATUS_SCHEMA_VERSION,
            pid=4242,
            start_time=1.0,
            audio_source="socket",
            stt_label="ws test",
            running=True,
            last_rotation_time=1700000000.0,
            warning="mic: silent; stt-system: down",
            mic_device="Mic (uid=m)",
            system_device="Sys (uid=s)",
        ),
    )
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert out == _GOLDEN_STATUS_STALE.replace("<DATA>", str(data))


def test_human_status_emits_no_json_and_flags_are_off_by_default(capsys, _golden_env):
    assert cli.main(["status"]) == 0
    assert not capsys.readouterr().out.lstrip().startswith("{")


def test_status_json_prints_one_object_and_exits_zero(
    capsys, _isolate_env, monkeypatch
):
    import json

    from onoats import app_view

    monkeypatch.setattr(
        app_view,
        "read_app_cli_path",
        lambda *a, **k: (app_view.Resolved("/x/onoats", "app-default"), None),
    )
    rc = cli.main(["status", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.endswith("\n")
    obj = json.loads(out)
    assert obj["schema_version"] == 1
    assert obj["view"]["app_view"] is False
    assert obj["view"]["launchctl"] == "not-requested"


def test_status_json_data_dir_flag_sets_flag_source(
    capsys, _isolate_env, monkeypatch, tmp_path
):
    import json

    from onoats import app_view

    monkeypatch.setattr(
        app_view,
        "read_app_cli_path",
        lambda *a, **k: (app_view.Resolved("/x/onoats", "app-default"), None),
    )
    flagged = tmp_path / "flagged"
    rc = cli.main(["status", "--json", "--data-dir", str(flagged)])
    obj = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert obj["data_root"]["cli"] == {
        "value": str(flagged),
        "source": "flag:--data-dir",
    }
    assert obj["data_root"]["used"] == "cli"
    assert obj["status_file"]["path"].startswith(str(flagged))


def test_status_json_app_view_flag_reaches_probe(capsys, _isolate_env, monkeypatch):
    import json

    from onoats import app_view

    seen = {}

    def fake_probe(caller_env, *, app_data_root=None, **kw):
        seen["env"] = dict(caller_env)
        return app_view.AppViewProbe(
            env={},
            sources={},
            env_keys=(),
            launchctl="skipped:not-macos",
            shadowed=(),
            app_cli_path=app_view.Resolved("/a/onoats", "app-default"),
        )

    monkeypatch.setattr(app_view, "probe_app_view", fake_probe)
    rc = cli.main(["status", "--json", "--app-view"])
    obj = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert obj["view"]["app_view"] is True
    assert obj["view"]["launchctl"] == "skipped:not-macos"
    assert obj["data_root"]["used"] == "app"
    assert "ONOATS_DATA_DIR" in seen["env"]


def test_status_app_view_without_json_exits_2(capsys, _isolate_env):
    with pytest.raises(SystemExit) as exc:
        cli.main(["status", "--app-view"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "--app-view requires --json" in captured.err
    assert captured.out == ""


def test_status_help_lists_json_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["status", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--json" in out and "--app-view" in out


def test_main_snapshots_env_before_applying_config_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    monkeypatch.setattr(cli, "_PRE_APPLY_ENV", None)
    seen = {}

    def fake_apply():
        seen["pre"] = dict(cli._PRE_APPLY_ENV or {})
        os.environ["ONOATS_DATA_DIR"] = str(tmp_path / "applied")

    monkeypatch.setattr(cli, "_apply_config_data_dir", fake_apply)
    monkeypatch.setitem(cli._HANDLERS, "status", lambda rest: 0)
    rc = cli.main(["status"])
    assert rc == 0
    assert "ONOATS_DATA_DIR" not in seen["pre"]
    assert cli._PRE_APPLY_ENV is not None
    assert "ONOATS_DATA_DIR" not in cli._PRE_APPLY_ENV


def test_status_json_config_only_data_dir_reports_config_source_end_to_end(
    capsys, tmp_path, monkeypatch
):
    import json

    from onoats import app_view

    home = tmp_path / "home"
    cfg_dir = tmp_path / "cfg" / "onoats"
    cfg_dir.mkdir(parents=True)
    root = tmp_path / "cfgroot"
    (cfg_dir / "config.toml").write_text(
        f'[storage]\ndata_dir = "{root}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    monkeypatch.delenv("KODA_DATA_DIR", raising=False)
    monkeypatch.setattr(
        app_view,
        "read_app_cli_path",
        lambda *a, **k: (app_view.Resolved("/x/onoats", "app-default"), None),
    )
    rc = cli.main(["status", "--json"])
    obj = json.loads(capsys.readouterr().out)
    assert rc == 0
    cfg_path = tmp_path / "cfg" / "onoats" / "config.toml"
    assert obj["data_root"]["cli"] == {
        "value": str(root),
        "source": f"config:{cfg_path}[storage.data_dir]",
    }
    assert obj["status_file"]["path"].startswith(str(root))


# ---------------------------------------------------------------------------
# flush — verifies live process identity before sending SIGUSR1
# ---------------------------------------------------------------------------


def test_flush_sends_generation_to_control_channel_without_signal(
    monkeypatch, _isolate_env
):
    """Happy path: verified generation is delivered as a Flush request."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n10.0\n", encoding="utf-8")

    sent = []

    def fake_kill(pid, sig):
        assert sig == 0, "normal CLI Flush must never signal the recorder"

    def fake_control(data_dir, record, command):
        from onoats.control_socket import ControlResponse

        sent.append((data_dir, record, command))
        return ControlResponse(True, "accepted", "flush rotation completed")

    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("onoats.control_socket.send_control_command", fake_control)
    # Live readback matches the stored 3rd-line fingerprint → identity confirmed.
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: "onoats bot")
    rc = cli.main(["flush"])
    assert rc == 0
    assert len(sent) == 1
    assert sent[0][0] == _isolate_env
    assert sent[0][1].pid == 9001
    assert sent[0][1].start_epoch == 10.0
    assert sent[0][2] == "flush"


def test_flush_no_pid_file(_isolate_env):
    assert cli.main(["flush"]) == 1


def test_flush_stale_dead_pid(monkeypatch, _isolate_env):
    """A pid whose process is gone is stale: no signal, pid file removed."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("12345\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")

    def fake_kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr("os.kill", fake_kill)
    assert cli.main(["flush"]) == 1
    assert not pid_path.exists()  # stale file cleaned up


def test_flush_ignores_foreign_pid_marker(_isolate_env):
    """A pid file without the onoats-bot marker is not flushable."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nsomething-else\ncmd\n0.0\n", encoding="utf-8")
    assert cli.main(["flush"]) == 1


def test_flush_refuses_legacy_pid_file_without_fingerprint(monkeypatch, _isolate_env):
    """A marker-valid but fingerprint-less (legacy) pid file is not signalled."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    # Two-line legacy format: pid + marker, no cmdline fingerprint.
    pid_path.write_text("9001\nonoats-bot\n", encoding="utf-8")

    def fake_kill(pid, sig):  # pragma: no cover - must never be called
        raise AssertionError("flush must not signal a pid it cannot verify")

    monkeypatch.setattr("os.kill", fake_kill)
    rc = cli.main(["flush"])
    assert rc == 1
    # No fingerprint to compare against → file is *not* treated as stale.
    assert pid_path.exists()


def test_flush_keeps_pid_file_when_ps_probe_fails(monkeypatch, capsys, _isolate_env):
    """A live recorder whose ``ps`` identity probe fails (ps missing/timeout)
    must NOT be signalled and must NOT have its pid file deleted — a transient
    probe failure is indeterminate, not proof the recorder is gone."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n10.0\n", encoding="utf-8")

    def fake_kill(pid, sig):
        if sig == 0:
            return  # liveness probe succeeds → process is alive
        raise AssertionError("flush must not signal an unverifiable pid")

    monkeypatch.setattr("os.kill", fake_kill)
    # Identity probe fails (e.g. ps unavailable / timed out).
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: None)

    rc = cli.main(["flush"])
    err = capsys.readouterr().err.lower()

    assert rc == 1
    assert "could not verify" in err
    # Live recorder's pid file must survive an indeterminate probe.
    assert pid_path.exists()


def test_flush_refuses_recycled_pid_identity_mismatch(capsys, _isolate_env):
    """Regression: a recycled pid pointing at an unrelated *live* process must
    not be signalled. Mirrors koda's shell-guard regression.

    Integration-flavoured: exercises the real ``ps`` readback path. Skips on
    the (rare) host without ``ps``/``sleep`` rather than misreporting the
    mismatch as a "not running" stale path.
    """
    import shutil
    import subprocess

    if not shutil.which("ps") or not shutil.which("sleep"):
        pytest.skip("requires ps and sleep for the live identity readback")

    # A real, unrelated live process whose cmdline will not match the stored
    # fingerprint. SIGUSR1 would terminate it if flush signalled blindly.
    proc = subprocess.Popen(["sleep", "30"])
    try:
        pid_path = cli._pid_path(_isolate_env)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(
            f"{proc.pid}\nonoats-bot\nonoats bot (this is not sleep)\n0.0\n",
            encoding="utf-8",
        )

        rc = cli.main(["flush"])
        err = capsys.readouterr().err.lower()

        assert rc == 1
        assert "identity mismatch" in err
        # The unrelated process must still be alive — no signal was sent.
        assert proc.poll() is None
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# stop — behavioural twin of flush over the generation-authenticated recorder
# control socket. Both share the same fail-closed identity checks, so a recycled
# foreign pid never receives a command.
# Every test_flush_* branch is mirrored 1:1 below.
# ---------------------------------------------------------------------------


def test_stop_sends_generation_to_control_channel_without_signal(
    monkeypatch, _isolate_env
):
    """Happy path: verified generation is delivered as a Stop request."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n10.0\n", encoding="utf-8")

    sent = []

    def fake_kill(pid, sig):
        assert sig == 0, "normal CLI Stop must never signal the recorder"

    def fake_control(data_dir, record, command):
        from onoats.control_socket import ControlResponse

        sent.append((data_dir, record, command))
        return ControlResponse(True, "accepted", "graceful stop requested")

    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("onoats.control_socket.send_control_command", fake_control)
    # Live readback matches the stored 3rd-line fingerprint → identity confirmed.
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: "onoats bot")
    rc = cli.main(["stop"])
    assert rc == 0
    assert len(sent) == 1
    assert sent[0][0] == _isolate_env
    assert sent[0][1].pid == 9001
    assert sent[0][2] == "stop"


@pytest.mark.parametrize("command", ["stop", "flush"])
def test_stop_and_flush_send_distinct_control_commands(
    monkeypatch, _isolate_env, command
):
    """Handler-swap differential: the wire command is the only divergence."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")

    sent = []

    def fake_kill(pid, sig):
        assert sig == 0, "control commands must not use PID signalling"

    def fake_control(_data_dir, _record, wire_command):
        from onoats.control_socket import ControlResponse

        sent.append(wire_command)
        return ControlResponse(True, "accepted", wire_command)

    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("onoats.control_socket.send_control_command", fake_control)
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: "onoats bot")

    rc = cli.main([command])
    assert rc == 0
    assert sent == [command]


@pytest.mark.parametrize("command", ["flush", "stop"])
@pytest.mark.parametrize(
    ("identity", "signals"),
    [("absent", True), ("matching", True), ("successor", False)],
)
def test_signal_commands_cover_captured_identity_state_space(
    command, identity, signals, monkeypatch, _isolate_env
):
    """A captured UI action can control only the exact recorder generation."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n10.0\n", encoding="utf-8")
    delivered = []

    def fake_kill(pid, sig):
        assert sig == 0

    def fake_control(_data_dir, record, wire_command):
        from onoats.control_socket import ControlResponse

        delivered.append((record, wire_command))
        return ControlResponse(True, "accepted", wire_command)

    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("onoats.control_socket.send_control_command", fake_control)
    monkeypatch.setattr(
        "onoats._vendor.pid._live_ps_cmdline", lambda _pid: "onoats bot"
    )
    argv = [command]
    if identity != "absent":
        argv += [
            "--expected-pid",
            "9001",
            "--expected-start-epoch",
            "10.0" if identity == "matching" else "9.0",
        ]

    assert cli.main(argv) == (0 if signals else 1)
    assert bool(delivered) is signals
    if delivered:
        assert delivered[0][0].start_epoch == 10.0
        assert delivered[0][1] == command


def test_stop_no_pid_file(_isolate_env):
    assert cli.main(["stop"]) == 1


def test_stop_stale_dead_pid(monkeypatch, _isolate_env):
    """A pid whose process is gone is stale: no signal, pid file removed."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("12345\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")

    def fake_kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr("os.kill", fake_kill)
    assert cli.main(["stop"]) == 1
    assert not pid_path.exists()  # stale file cleaned up


def test_stop_ignores_foreign_pid_marker(_isolate_env):
    """A pid file without the onoats-bot marker is not stoppable."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nsomething-else\ncmd\n0.0\n", encoding="utf-8")
    assert cli.main(["stop"]) == 1


def test_stop_refuses_legacy_pid_file_without_fingerprint(monkeypatch, _isolate_env):
    """A marker-valid but fingerprint-less (legacy) pid file is not signalled."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    # Two-line legacy format: pid + marker, no cmdline fingerprint.
    pid_path.write_text("9001\nonoats-bot\n", encoding="utf-8")

    def fake_kill(pid, sig):  # pragma: no cover - must never be called
        raise AssertionError("stop must not signal a pid it cannot verify")

    monkeypatch.setattr("os.kill", fake_kill)
    rc = cli.main(["stop"])
    assert rc == 1
    # No fingerprint to compare against → file is *not* treated as stale.
    assert pid_path.exists()


def test_stop_keeps_pid_file_when_ps_probe_fails(monkeypatch, capsys, _isolate_env):
    """A live recorder whose ``ps`` identity probe fails (ps missing/timeout)
    must NOT be signalled and must NOT have its pid file deleted — a transient
    probe failure is indeterminate, not proof the recorder is gone."""
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")

    def fake_kill(pid, sig):
        if sig == 0:
            return  # liveness probe succeeds → process is alive
        raise AssertionError("stop must not signal an unverifiable pid")

    monkeypatch.setattr("os.kill", fake_kill)
    # Identity probe fails (e.g. ps unavailable / timed out).
    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: None)

    rc = cli.main(["stop"])
    err = capsys.readouterr().err.lower()

    assert rc == 1
    assert "could not verify" in err
    # Live recorder's pid file must survive an indeterminate probe.
    assert pid_path.exists()


def test_stop_refuses_recycled_pid_identity_mismatch(capsys, _isolate_env):
    """Highest-value regression (given SIGTERM's lethality): a recycled pid
    pointing at an unrelated *live* process must not be signalled. A blind
    SIGTERM would terminate that foreign process; the identity check stops it.

    Integration-flavoured: exercises the real ``ps`` readback path. Skips on the
    (rare) host without ``ps``/``sleep`` rather than misreporting the mismatch as
    a "not running" stale path.
    """
    import shutil
    import subprocess

    if not shutil.which("ps") or not shutil.which("sleep"):
        pytest.skip("requires ps and sleep for the live identity readback")

    # A real, unrelated live process whose cmdline will not match the stored
    # fingerprint. SIGTERM would terminate it if stop signalled blindly.
    proc = subprocess.Popen(["sleep", "30"])
    try:
        pid_path = cli._pid_path(_isolate_env)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(
            f"{proc.pid}\nonoats-bot\nonoats bot (this is not sleep)\n0.0\n",
            encoding="utf-8",
        )

        rc = cli.main(["stop"])
        err = capsys.readouterr().err.lower()

        assert rc == 1
        assert "identity mismatch" in err
        # The unrelated process must still be ALIVE — no SIGTERM was sent.
        assert proc.poll() is None
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_stop_in_dispatch_table():
    """`stop` is wired into the subcommand dispatch table."""
    assert cli._HANDLERS["stop"] is cli._cmd_stop


def test_stop_help_resolves_without_booting(capsys):
    """`onoats stop --help` resolves via _cmd_stop's own local argparse (lazy
    resolver import), so it never boots a service."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["stop", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.lower()
    assert "usage" in out
    assert "onoats stop" in out


@pytest.mark.parametrize("command", ["flush", "stop"])
def test_control_channel_failure_never_falls_back_to_pid_signal(
    command, monkeypatch, _isolate_env, capsys
):
    from onoats.control_socket import ControlError

    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot\n10.0\n", encoding="utf-8")

    def fake_kill(_pid, sig):
        assert sig == 0, "missing control endpoint must not restore PID signalling"

    def unavailable(*_args, **_kwargs):
        raise ControlError("legacy recorder has no control channel")

    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr(
        "onoats._vendor.pid._live_ps_cmdline", lambda _pid: "onoats bot"
    )
    monkeypatch.setattr("onoats.control_socket.send_control_command", unavailable)
    assert cli.main([command]) == 1
    assert "control channel" in capsys.readouterr().err


def test_stop_stale_cleanup_preserves_freshly_written_pid(monkeypatch, _isolate_env):
    """[high] regression (Codex adversarial review round 6): stale cleanup must
    COMPARE-and-unlink. A blind unlink would delete a NEWER recorder's pid file
    written in the window between stale resolution and cleanup (the new recorder
    won the single-instance lock and published its pid). Simulate that racing
    write inside generation resolution; stale cleanup must NOT delete it."""
    import os as _os

    from onoats._vendor.pid import FlushTarget, PidRecord

    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    # The old, dead pid `stop` resolves first (valid marker → parseable).
    pid_path.write_text("999999\nonoats-bot\nonoats bot\n0.0\n", encoding="utf-8")

    fresh_pid = _os.getpid()  # a live pid standing in for the new recorder

    def _racing_resolution(p, **_expected):
        # The new recorder won the lock and published its pid in the window
        # between our prior-read and the stale cleanup.
        p.write_text(f"{fresh_pid}\nonoats-bot\nonoats bot\n123.0\n", encoding="utf-8")
        return FlushTarget(
            pid=None,
            reason="stale (dead pid)",
            stale=True,
            record=PidRecord(999999, "onoats bot", 0.0),
        )

    monkeypatch.setattr("onoats._vendor.pid.resolve_flush_target", _racing_resolution)
    rc = cli.main(["stop"])
    assert rc == 1
    # The freshly-written pid file MUST survive — never deleted by stale cleanup.
    assert pid_path.exists(), "stale cleanup must not delete a newer recorder's file"
    assert pid_path.read_text(encoding="utf-8").startswith(f"{fresh_pid}\n")


@pytest.mark.parametrize("command", ["flush", "stop"])
def test_signal_command_fails_closed_if_pid_record_changes_during_authentication(
    command, monkeypatch, capsys, _isolate_env
):
    """The record authenticated by the cmdline probe is the only signal target.

    Replacing the atomic pid record during authentication must not retarget the
    action to the successor and must not signal the now-unpublished predecessor.
    Restoring the old validate-one-record/resolve-another flow makes this fail by
    delivering a signal to pid 9002.
    """
    pid_path = cli._pid_path(_isolate_env)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("9001\nonoats-bot\nonoats bot A\n10.0\n", encoding="utf-8")
    delivered = []

    def replace_during_probe(pid):
        assert pid == 9001
        pid_path.write_text("9002\nonoats-bot\nonoats bot B\n11.0\n", encoding="utf-8")
        return "onoats bot A"

    def fake_kill(pid, sig):
        assert sig == 0

    def fake_control(_data_dir, record, wire_command):
        from onoats.control_socket import ControlResponse

        delivered.append((record, wire_command))
        return ControlResponse(
            False, "generation-mismatch", "recorder generation changed"
        )

    monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", replace_during_probe)
    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("onoats.control_socket.send_control_command", fake_control)

    rc = cli.main(
        [
            command,
            "--expected-pid",
            "9001",
            "--expected-start-epoch",
            "10.0",
        ]
    )
    assert rc == 1
    assert len(delivered) == 1
    assert delivered[0][0].pid == 9001
    assert delivered[0][0].start_epoch == 10.0
    assert delivered[0][1] == command
    assert "generation changed" in capsys.readouterr().err
    assert pid_path.read_text(encoding="utf-8").startswith("9002\n")


def test_bot_single_held_lock_fails_before_device_selection(monkeypatch, _isolate_env):
    """[high] regression (Codex adversarial review round 6): `bot-single` must
    claim the single-instance lock BEFORE any capture setup. With the slot already
    held, run_onoats must fail (rc=1) without ever calling select_input_device —
    a losing start must not enumerate/touch audio before discovering it lost."""
    import fcntl as _fcntl
    import os as _os
    import sys as _sys

    if _sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")

    from onoats.runtime import LOCK_FILENAME

    active = _isolate_env / ".active"
    active.mkdir(parents=True, exist_ok=True)
    holder = _os.open(str(active / LOCK_FILENAME), _os.O_RDWR | _os.O_CREAT, 0o644)
    _fcntl.flock(holder, _fcntl.LOCK_EX | _fcntl.LOCK_NB)

    selected = {"n": 0}
    monkeypatch.setattr(
        "onoats.config.audio_devices.select_input_device",
        lambda **k: selected.__setitem__("n", selected["n"] + 1),
    )
    try:
        from onoats.__main__ import main as single_main

        rc = single_main([])
        assert rc == 1, "a losing bot-single start must exit rc=1"
        assert selected["n"] == 0, (
            "device selection must not run when the instance lock is already held"
        )
    finally:
        _fcntl.flock(holder, _fcntl.LOCK_UN)
        _os.close(holder)
