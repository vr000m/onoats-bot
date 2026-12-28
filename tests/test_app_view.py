"""``onoats.app_view``: deny-by-default app environment and bounded spawns.

Process-boundary regression set (AGENTS.md checklist): session, env, fds, argv,
bounded wait plus group kill, output cap. Probe tests inject a fake runner so no
real ``launchctl`` or ``defaults`` is ever spawned; the real-process checks use
only ``/bin/sleep`` and ``/bin/echo``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from onoats import app_view
from onoats.app_view import (
    APP_BUNDLE_ID,
    CHILD_PATH,
    RunResult,
    build_child_env,
    derive_allowlist,
    is_excluded,
    probe_app_view,
    run_bounded,
    scan_source_env_names,
    unreviewed_config_env_names,
)

DEFAULTS = "/usr/bin/defaults"
LAUNCHCTL = "/bin/launchctl"
SECRETS = {
    "STT_WS_TOKEN": "tok-secret",
    "DEEPGRAM_API_KEY": "dg-secret",
    "DYLD_INSERT_LIBRARIES": "/evil.dylib",
    "STT_SERVICE": "caller-service",
    "XDG_CONFIG_HOME": "/caller/xdg",
    "KODA_DATA_DIR": "/caller/koda",
    "PYTHONPATH": "/caller/py",
}
PASSTHROUGH = {"HOME": "/Users/x", "TMPDIR": "/tmp/x/", "USER": "x", "LOGNAME": "x"}


_UNSET = object()


class FakeRunner:
    """Records every call; ``launchctl`` maps name -> RunResult, ``defaults`` is one result."""

    def __init__(self, launchctl=None, defaults=_UNSET, default_launchctl=None):
        self.launchctl = launchctl or {}
        self.defaults = RunResult(1) if defaults is _UNSET else defaults
        self.default_launchctl = (
            default_launchctl if default_launchctl is not None else RunResult(1)
        )
        self.calls: list[tuple[list[str], dict[str, str], float]] = []

    def __call__(self, argv, env, timeout):
        self.calls.append((list(argv), dict(env), timeout))
        if argv[0] == DEFAULTS or argv[1] == "read":
            result = self.defaults
        else:
            result = self.launchctl.get(argv[2], self.default_launchctl)
        if isinstance(result, BaseException):
            raise result
        return result


def _probe(runner, allowlist=("STT_MODEL",), **kw):
    kw.setdefault("caller_env", {})
    kw.setdefault("app_data_root", "/data/app")
    kw.setdefault("home", "/home/u")
    kw.setdefault("platform", "darwin")
    return probe_app_view(runner=runner, allowlist=allowlist, **kw)


# ---------------------------------------------------------------------------
# Environment policy
# ---------------------------------------------------------------------------


def test_child_env_is_exactly_path_plus_passthrough() -> None:
    env = build_child_env({**SECRETS, **PASSTHROUGH, "PATH": "/caller/bin"})
    assert env == {"PATH": CHILD_PATH, **PASSTHROUGH}


def test_child_env_drops_empty_and_missing_passthrough() -> None:
    assert build_child_env({"HOME": "", "USER": "u"}) == {
        "PATH": CHILD_PATH,
        "USER": "u",
    }


def test_runner_sees_only_deny_by_default_env() -> None:
    runner = FakeRunner()
    _probe(
        runner,
        allowlist=("STT_SERVICE", "STT_WS_TOKEN"),
        caller_env={**SECRETS, **PASSTHROUGH, "PATH": "/caller/bin"},
    )
    assert runner.calls
    for _argv, env, _timeout in runner.calls:
        assert env == {"PATH": CHILD_PATH, **PASSTHROUGH}


def test_planted_caller_secrets_never_reach_result_env() -> None:
    probe = _probe(
        FakeRunner(),
        allowlist=("STT_SERVICE", "XDG_CONFIG_HOME", "STT_WS_TOKEN"),
        caller_env={**SECRETS, **PASSTHROUGH, "PATH": "/caller/bin"},
    )
    for name in SECRETS:
        assert name not in probe.env
        assert name not in probe.sources
    assert set(probe.env) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "AUDIO_SOURCE",
        "ONOATS_DATA_DIR",
    }
    assert probe.env["PATH"] == CHILD_PATH
    assert probe.env_keys == tuple(sorted(probe.env))


def test_launchctl_value_is_the_only_source_for_allowlisted_names() -> None:
    runner = FakeRunner(launchctl={"STT_SERVICE": RunResult(0, "websocket\n")})
    probe = _probe(
        runner, allowlist=("STT_SERVICE",), caller_env={"STT_SERVICE": "caller"}
    )
    assert probe.env["STT_SERVICE"] == "websocket"
    assert probe.sources["STT_SERVICE"] == "launchctl"


def test_sources_label_caller_fixed_and_pinned() -> None:
    probe = _probe(FakeRunner(), caller_env=PASSTHROUGH)
    assert probe.sources["HOME"] == "caller"
    assert probe.sources["PATH"] == "fixed"
    assert probe.sources["AUDIO_SOURCE"] == "app-pinned"
    assert probe.sources["ONOATS_DATA_DIR"] == "app-pinned"


def test_default_caller_env_is_os_environ(monkeypatch) -> None:
    monkeypatch.setenv("USER", "zed")
    probe = probe_app_view(
        app_data_root="/d", platform="linux", home="/h", runner=FakeRunner()
    )
    assert probe.env["USER"] == "zed"


def test_app_pinned_keys_applied_last_with_shadowed_reporting() -> None:
    runner = FakeRunner(
        launchctl={
            "AUDIO_SOURCE": RunResult(0, "portaudio\n"),
            "ONOATS_DATA_DIR": RunResult(0, "/elsewhere\n"),
            "STT_MODEL": RunResult(0, "m\n"),
        }
    )
    probe = _probe(runner, allowlist=("AUDIO_SOURCE", "ONOATS_DATA_DIR", "STT_MODEL"))
    assert probe.env["AUDIO_SOURCE"] == "socket"
    assert probe.env["ONOATS_DATA_DIR"] == "/data/app"
    assert probe.sources["AUDIO_SOURCE"] == "app-pinned"
    assert probe.sources["ONOATS_DATA_DIR"] == "app-pinned"
    assert probe.shadowed == ("AUDIO_SOURCE", "ONOATS_DATA_DIR")
    assert probe.env["STT_MODEL"] == "m"


def test_pinned_keys_not_shadowed_when_launchctl_unset() -> None:
    probe = _probe(FakeRunner(), allowlist=("AUDIO_SOURCE", "ONOATS_DATA_DIR"))
    assert probe.shadowed == ()
    assert probe.env["AUDIO_SOURCE"] == "socket"


# ---------------------------------------------------------------------------
# launchctl status vocabulary and argv
# ---------------------------------------------------------------------------


def test_launchctl_argv_is_exact_and_absolute() -> None:
    runner = FakeRunner()
    _probe(runner, allowlist=("STT_MODEL", "STT_LANGUAGE"))
    assert os.path.isabs(app_view.LAUNCHCTL_PATH)
    assert os.path.isabs(app_view.DEFAULTS_PATH)
    argvs = [c[0] for c in runner.calls]
    assert argvs == [
        [LAUNCHCTL, "getenv", "STT_MODEL"],
        [LAUNCHCTL, "getenv", "STT_LANGUAGE"],
        [DEFAULTS, "read", APP_BUNDLE_ID, "cliPath"],
    ]


def test_status_ok() -> None:
    assert _probe(FakeRunner()).launchctl == "ok"


def test_status_not_macos_never_calls_runner() -> None:
    runner = FakeRunner()
    probe = _probe(runner, platform="linux")
    assert probe.launchctl == "skipped:not-macos"
    assert runner.calls == []
    assert probe.cli_path_note == "not-macos"
    assert probe.app_cli_path is None
    assert probe.env["AUDIO_SOURCE"] == "socket"


def test_status_launchctl_missing_without_spawning(tmp_path) -> None:
    probe = probe_app_view(
        {},
        app_data_root="/d",
        runner=None,
        allowlist=("STT_MODEL",),
        launchctl_path=str(tmp_path / "no-launchctl"),
        defaults_path=str(tmp_path / "no-defaults"),
        home="/h",
        platform="darwin",
    )
    assert probe.launchctl == "skipped:launchctl-missing"
    assert probe.cli_path_note == "defaults-missing"
    assert probe.app_cli_path is None


def test_status_allowlist_unavailable_when_derivation_raises(monkeypatch) -> None:
    def boom():
        raise OSError("nope")

    monkeypatch.setattr(app_view, "derive_allowlist", boom)
    runner = FakeRunner()
    probe = probe_app_view(
        {}, app_data_root="/d", runner=runner, home="/h", platform="darwin"
    )
    assert probe.launchctl == "skipped:allowlist-unavailable"
    assert "allowlist-unavailable:OSError" in probe.notes
    assert all(c[0][1] != "getenv" for c in runner.calls)


def test_status_allowlist_unavailable_when_derivation_empty(monkeypatch) -> None:
    monkeypatch.setattr(app_view, "derive_allowlist", lambda: ())
    probe = probe_app_view(
        {}, app_data_root="/d", runner=FakeRunner(), home="/h", platform="darwin"
    )
    assert probe.launchctl == "skipped:allowlist-unavailable"


def test_status_partial_lists_failing_keys() -> None:
    runner = FakeRunner(
        launchctl={
            "A": RunResult(None, timed_out=True, error="timeout"),
            "B": RunResult(None, error="spawn-failed:OSError"),
            "C": RunResult(0, "v\n"),
        }
    )
    probe = _probe(runner, allowlist=("A", "B", "C"))
    assert probe.launchctl == "skipped:partial:A,B"
    assert probe.env["C"] == "v"
    assert "A" not in probe.env


# ---------------------------------------------------------------------------
# Result interpretation
# ---------------------------------------------------------------------------


def test_nonzero_rc_with_empty_stdout_is_unset_not_failure() -> None:
    probe = _probe(FakeRunner(launchctl={"STT_MODEL": RunResult(113, "")}))
    assert probe.launchctl == "ok"
    assert "STT_MODEL" not in probe.env


def test_nonzero_rc_with_nonempty_stdout_is_failure() -> None:
    probe = _probe(FakeRunner(launchctl={"STT_MODEL": RunResult(2, "junk\n")}))
    assert probe.launchctl == "skipped:partial:STT_MODEL"
    assert "STT_MODEL" not in probe.env
    assert "launchctl-rc2:STT_MODEL" in probe.notes


def test_zero_byte_stdout_with_rc0_is_unset() -> None:
    probe = _probe(FakeRunner(launchctl={"A": RunResult(0, "")}), allowlist=("A",))
    assert probe.launchctl == "ok"
    assert "A" not in probe.env


def test_set_but_empty_launchctl_value_is_kept_as_present() -> None:
    # `launchctl setenv K ""` makes getenv print "\n"; STT_LAUNCHD_LABEL treats
    # a present-but-empty value as "self-healing disabled", so presence counts.
    probe = _probe(
        FakeRunner(launchctl={"STT_LAUNCHD_LABEL": RunResult(0, "\n")}),
        allowlist=("STT_LAUNCHD_LABEL",),
    )
    assert probe.launchctl == "ok"
    assert probe.env["STT_LAUNCHD_LABEL"] == ""
    assert probe.sources["STT_LAUNCHD_LABEL"] == "launchctl"


def test_value_strips_only_line_endings() -> None:
    runner = FakeRunner(launchctl={"A": RunResult(0, "  spaced \r\n")})
    probe = _probe(runner, allowlist=("A",))
    assert probe.env["A"] == "  spaced "
    assert probe.launchctl == "ok"


# Every length a value can have once it fits the byte cap: at the char cap, one
# over, and the longest that still fits MAX_OUTPUT_BYTES with its newline.
_LENGTH_CELLS = (
    (app_view.MAX_VALUE_CHARS - 1, True),
    (app_view.MAX_VALUE_CHARS, True),
    (app_view.MAX_VALUE_CHARS + 1, False),
    (app_view.MAX_OUTPUT_BYTES - 1, False),
)


@pytest.mark.parametrize(("length", "kept"), _LENGTH_CELLS)
def test_over_long_launchctl_value_is_a_failed_key_never_shortened(
    length, kept
) -> None:
    value = "x" * length
    runner = FakeRunner(
        launchctl={"A": RunResult(0, value + "\n"), "B": RunResult(0, "b\n")}
    )
    probe = _probe(runner, allowlist=("A", "B"))
    assert probe.env["B"] == "b"
    if kept:
        assert probe.env["A"] == value
        assert probe.sources["A"] == "launchctl"
        assert probe.launchctl == "ok"
    else:
        assert "A" not in probe.env
        assert "A" not in probe.sources
        assert probe.launchctl == "skipped:partial:A"
        assert "launchctl-value-too-long:A" in probe.notes


@pytest.mark.parametrize(("length", "kept"), _LENGTH_CELLS)
def test_over_long_cli_path_falls_back_with_a_failure_note(length, kept) -> None:
    value = "/" + "x" * (length - 1)
    probe = _probe(FakeRunner(defaults=RunResult(0, value + "\n")))
    if kept:
        assert probe.app_cli_path == (value, "defaults")
        assert probe.cli_path_note is None
    else:
        assert probe.app_cli_path is None
        assert probe.cli_path_note == app_view.CLI_PATH_NOTE_TOO_LONG
        assert not app_view.is_benign_cli_path_note(probe.cli_path_note)


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("~a\x00b/onoats", None),
        ("/opt/a\x00b/onoats", "/opt/a\x00b/onoats"),
        ("~/bin/onoats", "/home/u/bin/onoats"),
    ],
)
def test_cli_path_that_cannot_be_expanded_falls_back_with_a_note(value, shown) -> None:
    probe = _probe(FakeRunner(defaults=RunResult(0, value + "\n")))
    if shown is None:
        assert probe.app_cli_path is None
        assert probe.cli_path_note == app_view.CLI_PATH_NOTE_INVALID
        assert not app_view.is_benign_cli_path_note(probe.cli_path_note)
    else:
        assert probe.app_cli_path == (shown, "defaults")
        assert probe.cli_path_note is None


@pytest.mark.parametrize(
    "bad,reason",
    [
        (RuntimeError("boom"), "runner-failed:RuntimeError"),
        ("not a RunResult", "runner-bad-result"),
        (None, "runner-bad-result"),
        ((0, "x"), "runner-bad-result"),
    ],
)
def test_misbehaving_runner_is_recorded_not_propagated(bad, reason) -> None:
    runner = FakeRunner(launchctl={"A": bad}, defaults=bad)
    probe = _probe(runner, allowlist=("A",))
    assert probe.launchctl == "skipped:partial:A"
    assert f"launchctl-{reason}:A" in probe.notes
    assert probe.cli_path_note == f"defaults-{reason}"
    assert probe.app_cli_path is None


def test_runner_exception_does_not_stop_later_keys() -> None:
    runner = FakeRunner(launchctl={"A": RuntimeError("x"), "B": RunResult(0, "ok\n")})
    probe = _probe(runner, allowlist=("A", "B"))
    assert probe.env["B"] == "ok"


# ---------------------------------------------------------------------------
# Shared deadline
# ---------------------------------------------------------------------------


class Ticker:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        value = self.now
        self.now += 1.0
        return value


def test_shared_deadline_keeps_values_already_read() -> None:
    runner = FakeRunner(
        launchctl={
            "A": RunResult(0, "a\n"),
            "B": RunResult(None, timed_out=True, error="timeout"),
            "C": RunResult(0, "c\n"),
        }
    )
    probe = _probe(
        runner,
        allowlist=("A", "B", "C"),
        overall_timeout=2.5,
        call_timeout=100.0,
        clock=Ticker(),
    )
    assert probe.launchctl == "skipped:partial:B,deadline"
    assert probe.env["A"] == "a"
    assert "C" not in probe.env
    called = [c[0][2] for c in runner.calls if c[0][1] == "getenv"]
    assert called == ["A", "B"]


def test_deadline_alone_reports_deadline_and_skips_defaults_call() -> None:
    runner = FakeRunner(launchctl={"A": RunResult(0, "a\n")})
    probe = _probe(
        runner,
        allowlist=("A", "B"),
        overall_timeout=1.5,
        call_timeout=100.0,
        clock=Ticker(),
    )
    assert probe.launchctl == "skipped:partial:deadline"
    assert probe.env["A"] == "a"
    assert probe.cli_path_note == "deadline"
    assert all(c[0][1] != "read" for c in runner.calls)


def test_per_call_timeout_is_min_of_call_and_remaining() -> None:
    runner = FakeRunner()
    _probe(
        runner,
        allowlist=("A",),
        overall_timeout=10.0,
        call_timeout=2.0,
        clock=Ticker(),
    )
    assert runner.calls[0][2] == 2.0
    runner = FakeRunner()
    _probe(
        runner,
        allowlist=("A",),
        overall_timeout=1.5,
        call_timeout=2.0,
        clock=Ticker(),
    )
    assert runner.calls[0][2] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# cliPath
# ---------------------------------------------------------------------------


def test_cli_path_override_expands_against_home() -> None:
    runner = FakeRunner(defaults=RunResult(0, "~/bin/onoats\n"))
    probe = _probe(runner)
    assert probe.app_cli_path == (
        "/home/u/bin/onoats",
        "defaults",
    )
    assert probe.cli_path_note is None


def test_cli_path_absolute_override_kept() -> None:
    probe = _probe(FakeRunner(defaults=RunResult(0, "/opt/onoats\n")))
    assert probe.app_cli_path.value == "/opt/onoats"


@pytest.mark.parametrize(
    "printed", ["(\n)", '(\n    "/a/onoats"\n)', "{\n    a = 1;\n}"]
)
def test_cli_path_that_is_no_string_is_not_a_path(printed) -> None:
    probe = _probe(FakeRunner(defaults=RunResult(0, printed + "\n")))
    assert probe.app_cli_path is None
    assert probe.cli_path_note == app_view.CLI_PATH_NOTE_INVALID


def test_cli_path_unset_falls_back_with_note() -> None:
    probe = _probe(FakeRunner(defaults=RunResult(1, "")))
    assert probe.app_cli_path is None
    assert probe.cli_path_note == "defaults-unset-or-failed:rc=1"


def test_cli_path_empty_stdout_falls_back() -> None:
    probe = _probe(FakeRunner(defaults=RunResult(0, "\n")))
    assert probe.cli_path_note == "defaults-empty"
    assert probe.app_cli_path is None


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # `defaults read` output is the stored string plus one newline;
        # the app uses the string untrimmed (only "" is unset).
        ("/opt/onoats", "/opt/onoats"),
        ("/opt/onoats ", "/opt/onoats "),
        ("/opt/my onoats", "/opt/my onoats"),
        ("~/bin/onoats\t", "/home/u/bin/onoats\t"),
        (" /opt/onoats", os.path.abspath(" /opt/onoats")),
        (" ~/bin/onoats", os.path.abspath(" ~/bin/onoats")),
        ("   ", os.path.abspath("   ")),
        ("/opt/onoats\n", "/opt/onoats\n"),
    ],
)
def test_cli_path_override_is_used_verbatim_like_the_app(stored, expected) -> None:
    probe = _probe(FakeRunner(defaults=RunResult(0, stored + "\n")))
    assert probe.app_cli_path == (expected, "defaults")
    assert probe.cli_path_note is None


def test_cli_path_timeout_and_error_notes() -> None:
    probe = _probe(
        FakeRunner(defaults=RunResult(None, timed_out=True, error="timeout"))
    )
    assert probe.cli_path_note == "defaults-timeout"
    probe = _probe(FakeRunner(defaults=RunResult(None, error="spawn-failed:OSError")))
    assert probe.cli_path_note == "defaults-spawn-failed:OSError"


# ---------------------------------------------------------------------------
# Allowlist scanning
# ---------------------------------------------------------------------------

_SYNTHETIC = """
import os

def f(cfg):
    a = _env_or("ENV_A", "x")
    b = _env_or_with_source("ENV_B", "x")
    c = _source_of("ENV_C")
    d = _tuning_float(cfg, "ENV_D", 1.0)
    if "ENV_E" in os.environ:
        pass
    g = os.environ.get("ENV_G")
    h = os.getenv("ENV_H")
    audio_heartbeat_sec = cfg.get("audio_heartbeat_sec")
    other = cfg.get("NOT_ENV")
    name = "VAR_NAME"
    i = _env_or(name, "x")
    j = os.environ.get(name)
    k = os.getenv(name)
    if name in os.environ:
        pass
    m = os.environ["INDEXED"]
    n = _tuning_float(cfg, name, 1.0)
    if "NOT_IN_ENV" in other_mapping:
        pass
"""


def test_scan_recognises_only_listed_forms() -> None:
    assert scan_source_env_names(_SYNTHETIC) == frozenset(
        {"ENV_A", "ENV_B", "ENV_C", "ENV_D", "ENV_E", "ENV_G", "ENV_H"}
    )


def test_scan_ignores_config_keys_and_variable_arguments() -> None:
    names = scan_source_env_names(_SYNTHETIC)
    assert "audio_heartbeat_sec" not in names
    assert "VAR_NAME" not in names
    assert "NOT_ENV" not in names


def test_scan_tuning_float_uses_second_argument_only() -> None:
    assert scan_source_env_names('_tuning_float("first", "SECOND", 1)') == {"SECOND"}
    assert scan_source_env_names('_tuning_float("only")') == frozenset()


def test_unreviewed_config_env_names_is_empty_on_real_config() -> None:
    assert unreviewed_config_env_names() == ()


def test_unreviewed_flags_a_new_name(tmp_path) -> None:
    path = tmp_path / "cfg.py"
    path.write_text('x = _env_or("BRAND_NEW_SETTING", "d")\n', encoding="utf-8")
    assert "BRAND_NEW_SETTING" in unreviewed_config_env_names(path)


def test_real_allowlist_excludes_secrets_and_keeps_reviewed_names() -> None:
    allow = derive_allowlist()
    assert list(allow) == sorted(allow)
    for name in allow:
        assert not is_excluded(name)
    expected = {n for n in app_view.REVIEWED_ENV_NAMES if not is_excluded(n)}
    assert set(allow) == expected
    for name in (
        "STT_WS_TOKEN",
        "KODA_DATA_DIR",
        "ONOATS_MIC_SOCKET",
        "ONOATS_CAPTURER_NONCE",
        "DEEPGRAM_API_KEY",
    ):
        assert name not in allow
    for name in ("STT_SERVICE", "ONOATS_DATA_DIR", "AUDIO_SOURCE", "XDG_CONFIG_HOME"):
        assert name in allow


def test_heartbeat_env_stays_on_the_allowlist() -> None:
    # The recorder resolves the heartbeat in runtime.py, which the scan does not
    # read; OnoatsConfig.audio_heartbeat_sec is the read that keeps it listed.
    assert "ONOATS_AUDIO_HEARTBEAT_SEC" in derive_allowlist()


@pytest.mark.parametrize(
    "name",
    [
        "STT_WS_TOKEN",
        "ONOATS_CAPTURER_ANYTHING",
        "SOME_SECRET",
        "DB_PASSWORD",
        "X_API_KEY",
        "API_KEY_X",
        "KODA_DATA_DIR",
    ],
)
def test_is_excluded_true(name) -> None:
    assert is_excluded(name)


def test_is_excluded_false_for_ordinary_names() -> None:
    assert not is_excluded("STT_MODEL")


# ---------------------------------------------------------------------------
# run_bounded: real processes (/bin/sleep and /bin/echo only)
# ---------------------------------------------------------------------------


@pytest.fixture
def spawned(monkeypatch):
    """Spy on Popen: records kwargs and each child's pgid right after spawn."""
    records: list[dict] = []
    real = subprocess.Popen

    def spy(argv, **kwargs):
        proc = real(argv, **kwargs)
        records.append(
            {
                "argv": argv,
                "kwargs": kwargs,
                "pid": proc.pid,
                "pgid": os.getpgid(proc.pid),
            }
        )
        return proc

    monkeypatch.setattr(app_view.subprocess, "Popen", spy)
    return records


def test_run_bounded_echo_captures_stdout() -> None:
    result = run_bounded(["/bin/echo", "hello"], {"PATH": CHILD_PATH}, 5.0)
    assert result == RunResult(0, "hello\n")


def test_run_bounded_popen_kwargs_satisfy_checklist(spawned) -> None:
    env = {"PATH": CHILD_PATH}
    run_bounded(["/bin/echo", "x"], env, 5.0)
    (rec,) = spawned
    kw = rec["kwargs"]
    assert rec["argv"] == ["/bin/echo", "x"]
    assert kw["shell"] is False
    assert kw["start_new_session"] is True
    assert kw["close_fds"] is True
    assert kw["stdin"] == subprocess.DEVNULL
    assert kw["stderr"] == subprocess.DEVNULL
    assert kw["stdout"] == subprocess.PIPE
    assert kw["env"] == env


def test_run_bounded_child_leads_its_own_session_group(spawned) -> None:
    run_bounded(["/bin/sleep", "0.05"], {"PATH": CHILD_PATH}, 5.0)
    (rec,) = spawned
    assert rec["pgid"] == rec["pid"]
    assert rec["pgid"] != os.getpgid(0)


def test_run_bounded_passes_exactly_the_given_env(spawned) -> None:
    env = {"PATH": CHILD_PATH, "HOME": "/h"}
    run_bounded(["/bin/echo", "x"], env, 5.0)
    assert spawned[0]["kwargs"]["env"] == env
    assert "STT_WS_TOKEN" not in spawned[0]["kwargs"]["env"]


def test_run_bounded_timeout_kills_the_process_group(spawned, monkeypatch) -> None:
    killed: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy_killpg(pgid, sig):
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(app_view.os, "killpg", spy_killpg)
    started = time.monotonic()
    result = run_bounded(["/bin/sleep", "30"], {"PATH": CHILD_PATH}, 0.3)
    assert time.monotonic() - started < 10
    assert result.timed_out is True
    assert result.error == "timeout"
    assert result.returncode is None
    pid = spawned[0]["pid"]
    assert killed == [(spawned[0]["pgid"], app_view.signal.SIGKILL)]
    assert killed[0][0] == pid
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_run_bounded_does_not_signal_group_after_clean_exit(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(app_view.os, "killpg", lambda *a: calls.append(a[0]))
    result = run_bounded(["/bin/echo", "x"], {"PATH": CHILD_PATH}, 5.0)
    assert result.returncode == 0
    assert calls == []


def test_run_bounded_output_cap_kills_and_reports(spawned) -> None:
    result = run_bounded(
        ["/bin/echo", "0123456789"], {"PATH": CHILD_PATH}, 5.0, max_output=4
    )
    assert result.error == "output-too-large"
    assert result.returncode is None
    assert not result.timed_out
    assert len(result.stdout.encode()) <= 4


def test_run_bounded_output_exactly_at_cap_is_accepted() -> None:
    result = run_bounded(["/bin/echo", "abc"], {"PATH": CHILD_PATH}, 5.0, max_output=4)
    assert result == RunResult(0, "abc\n")


def test_run_bounded_spawn_failure_is_recorded_not_raised(tmp_path) -> None:
    result = run_bounded([str(tmp_path / "missing")], {"PATH": CHILD_PATH}, 5.0)
    assert result.returncode is None
    assert result.error == "spawn-failed:FileNotFoundError"


def test_run_bounded_nonzero_exit_is_reported() -> None:
    result = run_bounded(["/bin/sleep", "-bad"], {"PATH": CHILD_PATH}, 5.0)
    assert result.error is None
    assert result.returncode not in (0, None)


# ---------------------------------------------------------------------------
# The app's own runtime
# ---------------------------------------------------------------------------

NAME_CASES = (
    Path(__file__).resolve().parents[1]
    / "native/onoats-menubar/Tests/runtime-directory-names.json"
)


def _runtime(home: Path, name: str = "1.9.0-0123abcd") -> Path:
    root = home / app_view.MANAGED_ROOT_RELATIVE
    (root / name).mkdir(parents=True)
    (root / name / app_view.MANAGED_COMPLETE_MARKER).touch()
    (root / "current").symlink_to(name)
    return root


@pytest.mark.skipif(not NAME_CASES.exists(), reason="native tree not present")
def test_the_directory_name_rule_reads_the_table_swift_reads() -> None:
    rows = json.loads(NAME_CASES.read_text(encoding="utf-8"))
    assert len(rows) > 20
    for name, valid in rows:
        assert app_view.is_managed_directory_name(name) is valid, repr(name)


def _no_current(root: Path) -> None:
    (root / "current").unlink()


def _point_at(target: str):
    def change(root: Path) -> None:
        (root / "current").unlink()
        (root / "current").symlink_to(target)

    return change


def _current_is_a_directory(root: Path) -> None:
    (root / "current").unlink()
    (root / "1.9.0-0123abcd").rename(root / "current")


def _no_marker(root: Path) -> None:
    (root / "1.9.0-0123abcd/.complete").unlink()


def _marker_is_a_directory(root: Path) -> None:
    _no_marker(root)
    (root / "1.9.0-0123abcd/.complete").mkdir()


def _marker_is_a_link(root: Path) -> None:
    _no_marker(root)
    (root / "marker").touch()
    (root / "1.9.0-0123abcd/.complete").symlink_to("../marker")


def _addons_is_a_directory(root: Path) -> None:
    (root / "1.9.0-0123abcd/.addons").mkdir()


def _addons_is_a_link(root: Path) -> None:
    (root / "1.9.0-0123abcd/.addons").symlink_to("../missing")


def _addons_is_a_file(root: Path) -> None:
    (root / "1.9.0-0123abcd/.addons").write_text("whisper\n")


def _addons_is_too_large(root: Path) -> None:
    (root / "1.9.0-0123abcd/.addons").write_bytes(b"\n" * ((1 << 20) + 1))


def _addons_is_unreadable(root: Path) -> None:
    _addons_is_a_file(root)
    (root / "1.9.0-0123abcd/.addons").chmod(0)


def _version_directory_is_a_link(root: Path) -> None:
    (root / "1.9.0-0123abcd").rename(root / "elsewhere")
    (root / "1.9.0-0123abcd").symlink_to("elsewhere")


def _absolute(root: Path) -> None:
    _point_at(str(root / "1.9.0-0123abcd"))(root)


@pytest.mark.parametrize(
    ("change", "complete"),
    [
        (lambda root: None, True),
        (_no_current, False),
        (_point_at("1.9.0-ffffffff"), False),
        (_point_at("./1.9.0-0123abcd"), False),
        (_point_at("1.8.0-L-all"), False),
        (_absolute, False),
        (_current_is_a_directory, False),
        (_no_marker, False),
        (_marker_is_a_directory, False),
        (_marker_is_a_link, False),
        (_addons_is_a_file, True),
        (_addons_is_a_directory, False),
        (_addons_is_a_link, False),
        (_addons_is_too_large, False),
        (_addons_is_unreadable, False),
        (_version_directory_is_a_link, False),
    ],
)
@pytest.mark.parametrize("explicit", [None, "", "/opt/missing/onoats"])
def test_cli_path_order(tmp_path, change, complete, explicit) -> None:
    root = _runtime(tmp_path)
    (root / "1.8.0-L-all").mkdir()
    (root / "1.8.0-L-all/.complete").touch()
    # A CLI that nobody named is never reported.
    stale = tmp_path / app_view.DEFAULT_CLI_RELATIVE
    stale.parent.mkdir(parents=True)
    stale.touch(mode=0o755)
    change(root)
    result = RunResult(1, "") if explicit is None else RunResult(0, explicit + "\n")
    found, note = app_view.read_app_cli_path(
        {},
        runner=lambda argv, env, timeout: result,
        home=str(tmp_path),
        platform="darwin",
    )
    if explicit:
        assert found == (explicit, "defaults")
    elif complete:
        assert found == (str(tmp_path / app_view.MANAGED_CLI_RELATIVE), "managed")
    else:
        assert found is None
    assert note is None or app_view.is_benign_cli_path_note(note)


def test_a_failed_cli_path_read_goes_on_with_the_runtime_and_says_so(tmp_path) -> None:
    _runtime(tmp_path)
    found, note = app_view.read_app_cli_path(
        {},
        runner=lambda *a: RunResult(None, timed_out=True, error="timeout"),
        home=str(tmp_path),
        platform="darwin",
    )
    assert found is not None and found.source == "managed"
    assert note == "defaults-timeout" and not app_view.is_benign_cli_path_note(note)
