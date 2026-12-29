"""Ctrl+C that lands before ``asyncio.run`` has started its coroutine.

The window is about 0.1 ms at the start of ``onoats model download`` (measured with a
real SIGINT sent at random moments). An interrupt there used to add lines to the
command's one stop line: "coroutine ... was never awaited", a traceback from the
half-built event loop, "Task was destroyed", or it ended with a CancelledError.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import signal
import subprocess
import sys
import warnings

import pytest

from onoats import _event_loop, cli, diarizer_cmd


def _never_awaited(call) -> list[str]:
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        with pytest.raises(KeyboardInterrupt):
            call()
        gc.collect()
    return [str(w.message) for w in seen if "never awaited" in str(w.message)]


@pytest.fixture
def interrupt_run(monkeypatch):
    def run(coroutine):
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", run)


def test_the_helper_leaves_no_unawaited_coroutine(interrupt_run):
    async def work():
        return 1

    assert _never_awaited(lambda: _event_loop.run_command_coroutine(work)) == []


def test_the_helper_still_returns_the_result_and_the_error(monkeypatch):
    async def work(value):
        if value:
            return value
        raise ValueError("no")

    assert _event_loop.run_command_coroutine(lambda: work(7)) == 7
    with pytest.raises(ValueError):
        _event_loop.run_command_coroutine(lambda: work(0))


def test_a_cleanup_that_needs_the_loop_does_not_replace_the_interrupt(monkeypatch):
    """Three quick interrupts leave ``asyncio.run`` while the coroutine still waits."""
    cleaned = []

    async def work():
        try:
            await asyncio.sleep(60)
        finally:
            cleaned.append(True)  # as whisper_download._end kills the child
            async with asyncio.timeout(1):
                pass

    def run(coroutine):
        loop = asyncio.new_event_loop()
        # The task would log that it was destroyed while pending.
        task = loop.create_task(coroutine)
        task._log_destroy_pending = False
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", run)
    with pytest.raises(KeyboardInterrupt):
        _event_loop.run_command_coroutine(work)
    assert cleaned == [True]


def test_model_download_leaves_no_unawaited_coroutine(interrupt_run, monkeypatch):
    from onoats.stt import hf_hub

    monkeypatch.setattr(hf_hub, "remove_old_partials", lambda repo_id: None)
    monkeypatch.setattr(hf_hub, "quiet_hub", contextlib.nullcontext)

    class Download:
        WhisperModelError = RuntimeError

        @staticmethod
        async def ensure_whisper_model(model, *, mlx, on_download):
            return None

    assert (
        _never_awaited(lambda: cli._model_download(Download, "base", "repo", False, ""))
        == []
    )


def test_diarizer_download_leaves_no_unawaited_coroutine(interrupt_run, monkeypatch):
    monkeypatch.setattr(diarizer_cmd, "remove_old_partials", lambda repo_id: None)
    monkeypatch.setattr(diarizer_cmd, "quiet_hub", contextlib.nullcontext)
    assert _never_awaited(lambda: diarizer_cmd._download(None)) == []


# A real SIGINT at one step of asyncio's own setup, in the whole command.
_INTERRUPTED_SETUP = """
import asyncio, signal, sys
from asyncio import base_events, selector_events
from pathlib import Path
import onoats.config
from onoats import cli
from onoats.stt import diarization_model, whisper_download, whisper_model

onoats.config._DEV_ENV_PATH = Path("/nonexistent")
whisper_model.mlx_installed = lambda: True
whisper_download.model_folder = lambda model, *, mlx: print("it started")
diarization_model.download = lambda: print("it started")

owner, name, after = {
    "the loop is built": (selector_events.BaseSelectorEventLoop, "_make_self_pipe", 0),
    "the task is made": (base_events.BaseEventLoop, "call_soon", 1),
    "the handler is set": (signal, "signal", 1),
}[sys.argv[2]]
real = getattr(owner, name)

def interrupted(*args, **kwargs):
    setattr(owner, name, real)
    if not after:
        signal.raise_signal(signal.SIGINT)
    result = real(*args, **kwargs)
    if after:
        signal.raise_signal(signal.SIGINT)
    return result

setattr(owner, name, interrupted)
sys.exit(cli.main([sys.argv[1], "download"]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="patches the Unix event loop")
@pytest.mark.parametrize(
    "while_", ["the loop is built", "the task is made", "the handler is set"]
)
@pytest.mark.parametrize(
    ("command", "prefix"), [("model", "onoats model"), ("diarizer", "diarizer")]
)
def test_an_interrupt_in_asyncios_setup_is_one_line(tmp_path, command, prefix, while_):
    run = subprocess.run(
        [sys.executable, "-c", _INTERRUPTED_SETUP, command, while_],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (run.returncode, run.stdout) == (130, ""), run.stderr
    assert run.stderr == f"{prefix}: download stopped\n"


def test_the_helper_gives_the_interrupt_handler_back():
    before = signal.getsignal(signal.SIGINT)

    async def work():
        assert signal.getsignal(signal.SIGINT) is not before
        return 1

    assert before is signal.default_int_handler
    assert _event_loop.run_command_coroutine(work) == 1
    assert signal.getsignal(signal.SIGINT) is before
