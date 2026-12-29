"""native/release_install.sh swaps [storage].data_dir for the smoke run and must
always put the user's config back. `--selftest-config` runs only that part."""

from __future__ import annotations

import json
import plistlib
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "native" / "release_install.sh"
CONFIG = (
    '[storage]\ndata_dir = "/Users/someone/real-data"\n\n[stt]\nservice = "websocket"\n'
)

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="native tree not present")


def _env(home: Path, config: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "ONOATS_CONFIG_PATH": str(config),
    }


def _run(home: Path, config: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *(args or ("--selftest-config",))],
        env=_env(home, config),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
def short_tmp():
    # The smoke directory must stay under 75 bytes (control-socket limit), so
    # the fake HOME cannot live under pytest's long tmp_path.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ri") as name:
        yield Path(name)


def _setup(root: Path, text: str = CONFIG) -> tuple[Path, Path]:
    home = root / "h"
    home.mkdir()
    config = home / "config.toml"
    config.write_text(text)
    config.chmod(0o600)
    return home, config


def test_swaps_then_restores_config_and_removes_the_smoke_dir(short_tmp):
    home, config = _setup(short_tmp)
    result = _run(home, config)
    assert result.returncode == 0, result.stderr
    assert "SELFTEST_SWAPPED" in result.stdout
    assert "config data_dir ->" in result.stdout
    assert "config restored" in result.stdout
    assert config.read_text() == CONFIG
    assert (config.stat().st_mode & 0o777) == 0o600
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))


def test_a_leftover_backup_is_refused_and_nothing_is_touched(short_tmp):
    home, config = _setup(short_tmp)
    backup = Path(str(config) + ".bak-smoke")
    backup.write_text("stale backup from an earlier run\n")
    result = _run(home, config)
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert config.read_text() == CONFIG
    assert backup.read_text() == "stale backup from an earlier run\n"
    assert not list(home.glob("onoats-smoke.*"))


def test_a_config_without_data_dir_fails_and_is_restored(short_tmp):
    original = '[stt]\nservice = "websocket"\n'
    home, config = _setup(short_tmp, original)
    result = _run(home, config)
    assert result.returncode != 0
    assert "data_dir" in result.stderr
    assert config.read_text() == original
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))


def test_a_home_too_long_for_the_control_socket_is_refused_and_restored(tmp_path):
    long_root = tmp_path / ("long-" * 16)  # 80 bytes alone, whatever --basetemp is
    long_root.mkdir()
    home, config = _setup(long_root)
    result = _run(home, config)
    assert result.returncode != 0
    assert "75 bytes" in result.stderr
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))


def test_a_symlinked_config_stays_a_symlink(short_tmp):
    home, link = _setup(short_tmp)
    real = short_tmp / "dotfiles.toml"
    link.rename(real)
    link.symlink_to(real)
    result = _run(home, link)
    assert result.returncode == 0, result.stderr
    assert link.is_symlink()
    assert real.read_text() == CONFIG
    assert not Path(str(link) + ".bak-smoke").exists()


def test_an_unknown_argument_never_starts_a_release_run(short_tmp):
    home, config = _setup(short_tmp)
    result = _run(home, config, "--help")
    assert result.returncode != 0
    assert "unknown argument" in result.stderr
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))


@pytest.mark.parametrize(
    ("sig", "rc"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 143)]
)
def test_a_signal_while_swapped_restores_the_config(short_tmp, sig, rc):
    home, config = _setup(short_tmp)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--selftest-config", "hold"],
        env=_env(home, config),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for line in proc.stdout:
            if "SELFTEST_SWAPPED" in line:
                break
        assert config.read_text() != CONFIG
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == rc, err
    assert "config restored" in out
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()
    # The smoke was in flight: its directory may hold a live recorder's files.
    assert len(list(home.glob("onoats-smoke.*"))) == 1
    assert "smoke directory kept" in err


def test_repeated_ctrl_c_cannot_interrupt_the_restore(short_tmp):
    """Mashing Ctrl-C must not kill the restore half way (signals are ignored,
    not reset, while the trap runs). Spaced signals reach the cleanup window."""
    home, config = _setup(short_tmp)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--selftest-config", "hold"],
        env=_env(home, config),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for line in proc.stdout:
            if "SELFTEST_SWAPPED" in line:
                break
        for gap in range(8):
            time.sleep(0.003 * gap)
            proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()


def _hold(home: Path, config: Path, *extra: str) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--selftest-config", "hold", *extra],
        env=_env(home, config),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        if "SELFTEST_SWAPPED" in line:
            break
    return proc


def test_a_data_dir_in_another_table_is_not_the_storage_key(short_tmp):
    original = '[other]\ndata_dir = "/not/storage"\n\n[stt]\nservice = "websocket"\n'
    home, config = _setup(short_tmp, original)
    result = _run(home, config)
    assert result.returncode != 0
    assert "[storage] data_dir" in result.stderr
    assert config.read_text() == original
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))


def test_only_the_storage_data_dir_is_swapped_and_restored(short_tmp):
    text = (
        '[other]\ndata_dir = "/not/storage"\n\n[storage]\ndata_dir = "/real"  # keep\n'
    )
    home, config = _setup(short_tmp, text)
    proc = _hold(home, config)
    swapped = config.read_text()
    out, err = proc.communicate("\n", timeout=30)
    assert 'data_dir = "/not/storage"' in swapped
    assert 'data_dir = "/real"' not in swapped
    assert proc.returncode == 0, err
    assert config.read_text() == text


def test_a_second_concurrent_run_cannot_take_the_backup(short_tmp):
    home, config = _setup(short_tmp)
    first = _hold(home, config)
    swapped = config.read_text()
    second = _run(home, config)
    assert second.returncode != 0
    assert "already exists" in second.stderr
    assert config.read_text() == swapped  # the loser touched nothing
    out, err = first.communicate("\n", timeout=30)
    assert first.returncode == 0, err
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()


def test_an_edit_made_during_the_smoke_is_kept_and_only_data_dir_returns(short_tmp):
    home, config = _setup(short_tmp)
    proc = _hold(home, config, "edit")
    out, err = proc.communicate("\n", timeout=30)
    assert proc.returncode == 0, err
    assert "edits made during the smoke were kept" in out
    assert config.read_text() == CONFIG + "[extra]\nkey = 1\n"
    assert not Path(str(config) + ".bak-smoke").exists()


def test_crlf_lines_other_than_data_dir_survive_an_edit_during_the_smoke(short_tmp):
    text = b'[storage]\r\ndata_dir = "/real"  # keep\r\n\r\n[stt]\r\nservice = "websocket"\r\n'
    home, config = _setup(short_tmp)
    config.write_bytes(text)
    proc = _hold(home, config, "edit")
    out, err = proc.communicate("\n", timeout=30)
    assert proc.returncode == 0, err
    assert "edits made during the smoke were kept" in out
    assert config.read_bytes() == text + b"[extra]\nkey = 1\n"
    assert not Path(str(config) + ".bak-smoke").exists()


def _duplicates(
    short_tmp: Path, line: str, install_dir: Path, stderr: list[str] | None = None
) -> list[str]:
    log = short_tmp / "install.log"
    log.write_text(line + "\n")
    stub = short_tmp / "lsregister"
    calls = short_tmp / "calls"
    # `cat` stands in for any tool that reads stdin: the loop's own stdin is the
    # path list, so a call that inherits it would swallow the paths after it.
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\ncat >/dev/null\n')
    stub.chmod(0o755)
    home = short_tmp / "h"
    home.mkdir(exist_ok=True)
    env = {
        **_env(home, home / "config.toml"),
        "ONOATS_LSREGISTER": str(stub),
        "ONOATS_INSTALL_DIR": str(install_dir),
    }
    result = subprocess.run(
        ["bash", str(SCRIPT), "--selftest-duplicates", str(log)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    if stderr is not None:
        stderr.append(result.stderr)
    return calls.read_text().split("\n")[:-1] if calls.exists() else []


def test_stale_copies_are_unregistered_but_never_the_destination_or_staged(short_tmp):
    dest = short_tmp / "Applications"
    staged = SCRIPT.parent / "Onoats.app"
    line = (
        "\u2717 duplicate LaunchServices bundle registration: "
        f"/old/backup/Onoats-1.7.1.app, {dest}/Onoats.app, {staged}, /gone/wt/Onoats.app"
    )
    calls = _duplicates(short_tmp, line, dest)
    assert calls == ["-u /old/backup/Onoats-1.7.1.app", "-u /gone/wt/Onoats.app"]


def test_nothing_is_unregistered_without_the_duplicate_refusal(short_tmp):
    calls = _duplicates(
        short_tmp, "\u2717 some other install failure: /x/Onoats.app", short_tmp
    )
    assert calls == []


def test_only_absolute_app_bundles_are_ever_unregistered(short_tmp):
    line = (
        "duplicate LaunchServices bundle registration: /a/not-an-app, /b/Real.app, "
        "/c/dir.app/../etc"
    )
    assert _duplicates(short_tmp, line, short_tmp) == ["-u /b/Real.app"]


def _bundle(path: Path, bundle_id: str) -> str:
    (path / "Contents").mkdir(parents=True)
    with open(path / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id}, fh)
    return str(path)


def test_an_existing_bundle_is_unregistered_only_if_it_is_onoats(short_tmp):
    ours = _bundle(short_tmp / "Old Onoats.app", "net.varunsingh.onoats")
    other = _bundle(short_tmp / "Other.app", "com.example.other")
    (short_tmp / "Empty.app").mkdir()
    line = (
        "duplicate LaunchServices bundle registration: "
        f"{other}, {short_tmp}/Empty.app, {ours}"
    )
    assert _duplicates(short_tmp, line, short_tmp) == [f"-u {ours}"]


def test_a_directory_name_holding_a_separator_cannot_name_another_app(short_tmp):
    # "<dir>/evil, /<abs>/Other.app" splits into a second token that is a real
    # app of another bundle id: it must survive.
    other = _bundle(short_tmp / "Other.app", "com.example.other")
    line = f"duplicate LaunchServices bundle registration: {short_tmp}/evil, {other}"
    assert _duplicates(short_tmp, line, short_tmp) == []


def test_unnormalised_nested_and_control_character_paths_are_skipped(short_tmp):
    dest = short_tmp / "Applications"
    staged = SCRIPT.parent / "Onoats.app"
    line = (
        "duplicate LaunchServices bundle registration: "
        "/c/dir.app/../x.app, /c/./y.app, /c/z.app/, "
        f"{dest}/Onoats.app/Contents/Library/Helper.app, "
        f"{staged}/Contents/Helper.app, /c/\x1b[2Jw.app, /ok/Old.app"
    )
    assert _duplicates(short_tmp, line, dest) == ["-u /ok/Old.app"]


def test_a_nul_in_a_token_is_skipped_without_losing_the_paths_after_it(short_tmp):
    # os.path.realpath raises ValueError on a NUL: the control-character check
    # must run first, or the parser dies and every later path is dropped.
    line = (
        "duplicate LaunchServices bundle registration: "
        "/c/a\x00b.app, /ok/Old.app, /ok/Older.app"
    )
    assert _duplicates(short_tmp, line, short_tmp) == [
        "-u /ok/Old.app",
        "-u /ok/Older.app",
    ]


def test_a_refused_bundle_is_named_on_stderr_with_the_reason(short_tmp):
    other = _bundle(short_tmp / "Other.app", "com.example.other")
    dest = short_tmp / "Applications"
    line = (
        "duplicate LaunchServices bundle registration: "
        f"{other}, {dest}/Onoats.app, /c/./y.app"
    )
    seen: list[str] = []
    assert _duplicates(short_tmp, line, dest, seen) == []
    assert (
        f"not unregistering '{other}': it is an existing bundle that is not Onoats"
        in seen[0]
    )
    assert "it is the staged bundle or the install destination" in seen[0]
    assert "the path is not normalised" in seen[0]


# ---- the app's cliPath default ------------------------------------------

DOMAIN = "net.varunsingh.onoats"
# A stand-in for `defaults` that keeps its values in one JSON file and records what it
# was asked to do. `broken` makes every read fail.
DEFAULTS_STUB = """#!/usr/bin/env python3
import json, os, plistlib, sys
from pathlib import Path

root = Path(__file__).parent
store = root / "store.json"
values = json.loads(store.read_text())
with open(root / "calls.jsonl", "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
verb, domain, *rest = sys.argv[1:]
if (root / "broken").exists() or domain != "net.varunsingh.onoats":
    sys.exit("the stand-in refuses")
if verb == "export":
    sys.stdout.buffer.write(plistlib.dumps(values))
elif verb == "write":
    key, kind, value = rest
    assert kind == "-string"
    values[key] = value
elif verb == "delete":
    del values[rest[0]]
else:
    sys.exit("unknown verb " + verb)
store.write_text(json.dumps(values))
"""


class _Defaults:
    def __init__(self, root: Path, cli_path: str | None) -> None:
        self.root = root / "d"
        self.root.mkdir()
        self.program = self.root / "defaults"
        self.program.write_text(DEFAULTS_STUB)
        self.program.chmod(0o755)
        self.before = {"panelAppearance": "dark"}
        if cli_path is not None:
            self.before["cliPath"] = cli_path
        (self.root / "store.json").write_text(json.dumps(self.before))

    @property
    def values(self) -> dict[str, str]:
        return json.loads((self.root / "store.json").read_text())

    @property
    def changes(self) -> list[list[str]]:
        lines = (self.root / "calls.jsonl").read_text().splitlines()
        return [call for call in map(json.loads, lines) if call[0] != "export"]


def _cli_env(home: Path, defaults: _Defaults) -> dict[str, str]:
    env = _env(home, home / "config.toml")
    return {**env, "ONOATS_DEFAULTS": str(defaults.program)}


@pytest.mark.parametrize("end", ["", "fail", "SIGINT", "SIGTERM"])
@pytest.mark.parametrize("before", ["unset", "empty", "equal", "tilde", "other"])
def test_the_app_cli_path_state_space(short_tmp, before, end):
    home, config = _setup(short_tmp)
    canonical = f"{home}/.local/bin/onoats"
    value = {
        "unset": None,
        "empty": "",
        "equal": canonical,
        "tilde": "~/.local/bin/onoats",
        "other": "/opt/mine/onoats",
    }[before]
    defaults = _Defaults(short_tmp, value)
    mode = "hold" if end.startswith("SIG") else end
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--selftest-clipath", *([mode] if mode else [])],
        env=_cli_env(home, defaults),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if mode == "hold" and before != "other":
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.strip() == "SELFTEST_CLIPATH":
                break
        proc.send_signal(getattr(signal, end))
    out, err = proc.communicate(timeout=60)

    if before == "other":
        assert proc.returncode == 1 and "SELFTEST_CLIPATH" not in out
        assert "/opt/mine/onoats" in err and canonical in err
        assert defaults.values == defaults.before and defaults.changes == []
        return
    expected_rc = {"": 0, "fail": 3, "SIGINT": 130, "SIGTERM": 143}[end]
    assert proc.returncode == expected_rc, err
    if before in ("equal", "tilde"):
        assert defaults.values == defaults.before and defaults.changes == []
    elif end:
        assert defaults.values == defaults.before
    else:
        assert defaults.values == {**defaults.before, "cliPath": canonical}
        assert defaults.changes == [["write", DOMAIN, "cliPath", "-string", canonical]]
    assert config.read_text() == CONFIG


def test_an_unreadable_app_cli_path_is_not_taken_for_unset(short_tmp):
    home, config = _setup(short_tmp)
    defaults = _Defaults(short_tmp, "/opt/mine/onoats")
    (defaults.root / "broken").touch()
    result = subprocess.run(
        ["bash", str(SCRIPT), "--selftest-clipath"],
        env=_cli_env(home, defaults),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1 and "could not read" in result.stderr
    assert defaults.changes == []


def test_a_cli_path_set_during_the_run_is_kept(short_tmp):
    home, config = _setup(short_tmp)
    defaults = _Defaults(short_tmp, None)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--selftest-clipath", "hold"],
        env=_cli_env(home, defaults),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        if line.strip() == "SELFTEST_CLIPATH":
            break
    (defaults.root / "store.json").write_text('{"cliPath": "/opt/new/onoats"}')
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=60)
    assert proc.returncode == 143
    assert defaults.values == {"cliPath": "/opt/new/onoats"}


def test_a_real_run_refuses_the_defaults_stand_in(short_tmp):
    home, config = _setup(short_tmp)
    defaults = _Defaults(short_tmp, None)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=_cli_env(home, defaults),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1 and "ONOATS_DEFAULTS" in result.stderr
    assert not (defaults.root / "calls.jsonl").exists()


def test_the_app_cli_path_step_stands_between_the_preflight_and_the_smoke():
    text = SCRIPT.read_text(encoding="utf-8")
    real = text[text.index("# ---- preflight") :]
    order = [
        "\nensure_cli_path\n",
        "\nswap_config\n",
        "installed_recording_smoke.py",
        '\ncli_path_before=""',
        'echo "installed Onoats',
    ]
    positions = [real.index(part) for part in order]
    assert positions == sorted(positions)
    assert real.index("release-identity") < positions[0]


@pytest.mark.parametrize("uv_rc", [0, 1])
def test_make_install_cli_names_its_cli_in_the_app(short_tmp, uv_rc):
    home, _config = _setup(short_tmp)
    defaults = _Defaults(short_tmp, "/opt/old/onoats")
    tools = short_tmp / "bin"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(f'#!/bin/sh\necho "$@" > "{short_tmp}/uv-args"\nexit {uv_rc}\n')
    uv.chmod(0o755)
    result = subprocess.run(
        [
            "make",
            "-C",
            str(SCRIPT.parent),
            "install-cli",
            f"DEFAULTS={defaults.program}",
        ],
        env={"HOME": str(home), "PATH": f"{tools}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "tool install --editable" in (short_tmp / "uv-args").read_text()
    if uv_rc:
        assert result.returncode != 0
        assert defaults.values == defaults.before
    else:
        assert result.returncode == 0, result.stderr
        cli = f"{home}/.local/bin/onoats"
        assert defaults.changes == [["write", DOMAIN, "cliPath", "-string", cli]]
