"""native/release_install.sh swaps [storage].data_dir for the smoke run and must
always put the user's config back. `--selftest-config` runs only that part."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "native" / "release_install.sh"
CONFIG = (
    '[storage]\ndata_dir = "/Users/someone/real-data"\n\n[stt]\nservice = "websocket"\n'
)

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="native tree not present")


def _run(home: Path, config: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "ONOATS_CONFIG_PATH": str(config),
    }
    return subprocess.run(
        ["bash", str(SCRIPT), "--selftest-config"],
        env=env,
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
    home, config = _setup(tmp_path)
    result = _run(home, config)
    assert result.returncode != 0
    assert "75 bytes" in result.stderr
    assert config.read_text() == CONFIG
    assert not Path(str(config) + ".bak-smoke").exists()
    assert not list(home.glob("onoats-smoke.*"))
