"""Ctrl+C that lands before ``asyncio.run`` has started its coroutine.

The window is about 10 ms at the start of ``onoats model download`` (measured with a
real SIGINT sent at 1-2 ms steps). The coroutine then exists but never runs, and
Python adds "coroutine ... was never awaited" to the command's one stop line. The
tests put the interrupt in that window by making ``asyncio.run`` raise at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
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
