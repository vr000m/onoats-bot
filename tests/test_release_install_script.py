"""native/release_install.sh swaps [storage].data_dir for the smoke run and must
always put the user's config back. `--selftest-config` runs only that part."""

from __future__ import annotations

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
