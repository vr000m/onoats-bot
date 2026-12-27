"""``onoats diarizer status [--json] | download``, against a stubbed hub.

``status`` is a non-downloading probe; ``download`` fails with one redacted line; a
cancelled or failed download reads as not cached, because the app writes
``[stt].diarization = true`` only after ``status`` says cached.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys

import pytest

from onoats import cli, diarizer_cmd
from onoats.stt import diarization_model as dm
from _partial_files import PartialFiles

ALL = {name: f"/cache/snap/{name}" for name in dm.WEIGHT_FILES}


@pytest.fixture(autouse=True)
def hub(monkeypatch, tmp_path):
    """Never the user's own cache: ``download`` deletes old partial files in it."""
    folder = tmp_path / "hub"
    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_CACHE", str(folder))
    return folder


def _cache(monkeypatch, cached: dict[str, str]) -> None:
    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache",
        lambda repo_id, filename: cached.get(filename),
    )


def _status(capsys, *flags) -> tuple[int, str]:
    rc = diarizer_cmd.main(["status", *flags])
    return rc, capsys.readouterr().out.strip()


def test_status_json_is_one_line_with_the_documented_shape(monkeypatch, capsys):
    _cache(monkeypatch, ALL)
    rc, out = _status(capsys, "--json")
    assert rc == 0 and "\n" not in out
    assert json.loads(out) == {
        "schema": 1,
        "repo_id": dm.REPO_ID,
        "cached": True,
        "extra_installed": dm.extra_installed(),
    }


@pytest.mark.parametrize("present", [True, False])
def test_status_json_says_whether_the_diarization_extra_is_installed(
    monkeypatch, capsys, present
):
    import importlib.util

    _cache(monkeypatch, ALL)
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if present else None
    )
    rc, out = _status(capsys, "--json")
    assert rc == 0 and json.loads(out)["extra_installed"] is present


@pytest.mark.parametrize(
    "cached",
    [
        {},
        {"config.json": "/c/snap/config.json"},
        {"model.safetensors": "/c/snap/model.safetensors"},
    ],
    ids=["missing", "config-only", "weights-only"],
)
def test_status_reads_a_missing_or_partial_cache_as_not_cached_with_exit_0(
    monkeypatch, capsys, cached
):
    _cache(monkeypatch, cached)
    rc, out = _status(capsys, "--json")
    assert rc == 0 and json.loads(out)["cached"] is False
    rc, out = _status(capsys)
    assert rc == 0 and out == "not cached"


def test_status_never_downloads(monkeypatch, capsys):
    _cache(monkeypatch, {})
    monkeypatch.setattr(
        "huggingface_hub.snapshot_download",
        lambda *a, **k: pytest.fail("status must not download"),
    )
    assert _status(capsys, "--json")[0] == 0


def test_download_downloads_the_repo_and_reports_cached(monkeypatch, capsys):
    state: dict[str, str] = {}
    _cache_state = state
    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache",
        lambda repo_id, filename: _cache_state.get(filename),
    )
    asked: list[str] = []

    def fake_download(repo_id, *a, **k):
        asked.append(repo_id)
        state.update(ALL)

    monkeypatch.setattr("huggingface_hub.snapshot_download", fake_download)
    assert diarizer_cmd.main(["download"]) == 0
    assert asked == [dm.REPO_ID]
    assert capsys.readouterr().out.strip() == "cached"


def test_download_first_deletes_what_killed_downloads_left(hub, monkeypatch):
    partials = PartialFiles(hub, dm.REPO_ID)
    state: dict[str, str] = {}
    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache",
        lambda repo_id, filename: state.get(filename),
    )

    def fake_download(repo_id, *a, **k):
        partials.check()
        state.update(ALL)

    monkeypatch.setattr("huggingface_hub.snapshot_download", fake_download)
    assert diarizer_cmd.main(["download"]) == 0
    partials.check()


def test_a_partial_file_that_cannot_be_deleted_does_not_stop_the_download(
    hub, monkeypatch, capsys
):
    PartialFiles(hub, dm.REPO_ID)
    _cache(monkeypatch, ALL)

    def refused(path):
        raise PermissionError(13, "not permitted", path)

    asked: list[str] = []
    monkeypatch.setattr("huggingface_hub.snapshot_download", asked.append)
    monkeypatch.setattr("onoats.stt.hf_hub.os.unlink", refused)
    assert diarizer_cmd.main(["download"]) == 0
    assert asked == [dm.REPO_ID]
    assert capsys.readouterr() == ("cached\n", "")


def test_a_failed_download_is_one_redacted_line_and_not_cached(monkeypatch, capsys):
    _cache(monkeypatch, {})

    def boom(*a, **k):
        raise OSError(
            "401 for https://user:hf-password-sentinel@hf.co/api/models/x?"
            "token=hf-token-sentinel\nsecond line"
        )

    monkeypatch.setattr("huggingface_hub.snapshot_download", boom)
    assert diarizer_cmd.main(["download"]) == 1
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert "hf-password-sentinel" not in err and "hf-token-sentinel" not in err
    assert "OSError" in err
    # The cache is still a miss, so the app writes nothing.
    assert dm.weights_cached() is False


def test_a_download_that_leaves_the_model_partial_fails(monkeypatch, capsys):
    _cache(monkeypatch, {"config.json": "/c/snap/config.json"})
    monkeypatch.setattr("huggingface_hub.snapshot_download", lambda *a, **k: None)
    assert diarizer_cmd.main(["download"]) == 1
    assert "not complete" in capsys.readouterr().err


def test_a_cancelled_download_leaves_no_complete_file(monkeypatch, capsys):
    """Ctrl+C is one line and exit 130, and the cache stays a miss."""
    _cache(monkeypatch, {})

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr("huggingface_hub.snapshot_download", interrupted)
    assert diarizer_cmd.main(["download"]) == 130
    assert capsys.readouterr() == ("", "diarizer: download stopped\n")
    assert dm.weights_cached() is False


@pytest.mark.parametrize("while_", ["the settings are read", "it works"])
@pytest.mark.parametrize("action", [["status"], ["status", "--json"], ["download"]])
def test_ctrl_c_at_any_time_is_one_line(monkeypatch, tmp_path, capsys, action, while_):
    def interrupted(*_a):
        raise KeyboardInterrupt

    monkeypatch.setattr("onoats.config._DEV_ENV_PATH", tmp_path / "none")
    if while_ == "it works":
        monkeypatch.setattr(dm, "weights_cached", interrupted)
        monkeypatch.setattr(dm, "download", interrupted)
    else:
        monkeypatch.setattr("onoats.config.load_dev_env", interrupted)
    try:
        rc = cli.main(["diarizer", *action])
    except KeyboardInterrupt:  # it would end pytest
        pytest.fail("the interrupt got out of the command")
    assert rc == 130
    assert capsys.readouterr() == ("", f"diarizer: {action[0]} stopped\n")


def test_the_download_hint_names_the_command_and_the_loader_uses_it(monkeypatch):
    assert dm.DOWNLOAD_HINT == "onoats diarizer download"
    _cache(monkeypatch, {})
    with pytest.raises(RuntimeError, match="onoats diarizer download"):
        dm.cached_snapshot_dir()


def test_the_command_is_wired_into_the_cli(monkeypatch, capsys):
    _cache(monkeypatch, ALL)
    assert cli.main(["diarizer", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cached"] is True


def test_an_unknown_action_is_a_usage_error_not_a_crash():
    with pytest.raises(SystemExit) as exc:
        diarizer_cmd.main(["frobnicate"])
    assert exc.value.code == 2


def test_the_status_path_imports_no_mlx_pipecat_or_runtime():
    code = (
        "import sys, onoats.cli, onoats.config;"
        "onoats.config._DEV_ENV_PATH = '/nonexistent';"
        "from onoats import diarizer_cmd;"
        "diarizer_cmd.main(['status', '--json']);"
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('mlx', 'mlx_audio', 'mlx_whisper', 'pipecat', 'aiohttp')]; "
        "assert not bad, bad; "
        "assert 'onoats.runtime' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


# Like the real one, it fetches in a pool, whose threads Python waits for at its exit.
_SLOW_DOWNLOAD = """
import os, sys, time
from concurrent.futures import ThreadPoolExecutor
import huggingface_hub
import onoats.config

onoats.config._DEV_ENV_PATH = "/nonexistent"

def fetch(_file):
    os.write(1, b"fetching")
    time.sleep(60)

def snapshot_download(_repo_id):
    with ThreadPoolExecutor() as pool:
        list(pool.map(fetch, ["model.safetensors"]))

huggingface_hub.snapshot_download = snapshot_download
from onoats import cli
sys.exit(cli.main(["diarizer", "download"]))
"""


def test_ctrl_c_ends_a_download_that_is_still_fetching(tmp_path):
    command = subprocess.Popen(
        [sys.executable, "-c", _SLOW_DOWNLOAD],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert select.select([command.stdout], [], [], 60)[0], "it did not start"
        assert command.stdout.read(8) == b"fetching"
        command.send_signal(signal.SIGINT)
        out, err = command.communicate(timeout=20)
    finally:
        command.kill()
        command.wait()
    assert (command.returncode, out) == (130, b"")
    assert err == b"diarizer: download stopped\n"


@pytest.mark.parametrize("action", [["status"], ["status", "--json"], ["download"]])
def test_a_checkouts_env_file_is_read_before_the_cache(
    monkeypatch, tmp_path, capsys, action
):
    """It can name another cache, and the recorder reads it."""
    env = tmp_path / ".env"
    env.write_text("ONOATS_TEST_CACHE=/elsewhere\nnot a line\n")
    monkeypatch.setattr("onoats.config._DEV_ENV_PATH", env)
    monkeypatch.setenv("ONOATS_TEST_CACHE", "x")  # so that teardown removes it
    monkeypatch.delenv("ONOATS_TEST_CACHE")
    seen = []

    def cached(*_a):
        seen.append(os.environ.get("ONOATS_TEST_CACHE"))
        return True

    monkeypatch.setattr(dm, "weights_cached", cached)
    monkeypatch.setattr(dm, "download", cached)
    assert diarizer_cmd.main(action) == 0
    assert set(seen) == {"/elsewhere"}
    assert capsys.readouterr().err == ""


def test_an_env_file_that_cannot_be_read_is_one_line(monkeypatch, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_bytes(b"HF_TOKEN=\xff\xfe")
    monkeypatch.setattr("onoats.config._DEV_ENV_PATH", env)
    assert diarizer_cmd.main(["status", "--json"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "diarizer: src/.env cannot be read (UnicodeDecodeError)\n"
