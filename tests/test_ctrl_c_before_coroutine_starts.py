"""Ctrl+C that lands while ``asyncio.run`` sets up or closes its loop.

The first window is about 0.1 ms at the start of ``onoats model download`` (measured with
a real SIGINT sent at random moments). An interrupt there used to add lines to the
command's one stop line: "coroutine ... was never awaited", a traceback from the
half-built event loop, "Task was destroyed", or it ended with a CancelledError.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import linecache
import os
import signal
import subprocess
import sys
import warnings
from asyncio import base_events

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
import asyncio, os, signal, socket, sys
from asyncio import base_events, selector_events
from pathlib import Path
import onoats.config
from onoats import cli
from onoats.stt import diarization_model, whisper_download, whisper_model

onoats.config._DEV_ENV_PATH = Path("/nonexistent")
whisper_model.mlx_installed = lambda: True
# Not print(): quiet_hub holds sys.stdout back.
whisper_download.model_folder = lambda model, *, mlx: os.write(1, b"it started")
diarization_model.download = lambda: os.write(1, b"it started")

def no_descriptor_left(*args, **kwargs):
    raise OSError(24, "Too many open files")

if sys.argv[2] == "the loop cannot be built":
    socket.socketpair = no_descriptor_left
owner, name, after = {
    "the loop is built": (selector_events.BaseSelectorEventLoop, "_make_self_pipe", 0),
    "the loop cannot be built": (socket, "socketpair", 0),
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
    "while_",
    [
        "the loop is built",
        "the loop cannot be built",
        "the task is made",
        "the handler is set",
    ],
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


@pytest.fixture
def leftovers(monkeypatch, caplog):
    """What Python and asyncio would print besides the command's own line."""
    seen = []
    monkeypatch.setattr(sys, "unraisablehook", lambda u: seen.append(repr(u)))

    def collect() -> list[str]:
        gc.collect()
        found = seen + [str(w.message) for w in caught]
        found += [r.getMessage() for r in caplog.records if r.levelname != "DEBUG"]
        seen.clear()
        caught.clear()
        caplog.clear()
        return found

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gc.collect()
        # Keeps each collection short, and no other test's garbage is freed in here.
        gc.freeze()
        gc.disable()
        try:
            yield collect
        finally:
            gc.enable()
            gc.unfreeze()


def test_an_interrupt_just_before_the_handler_is_given_back(monkeypatch):
    real = signal.signal

    def interrupted(number, handler):
        if handler is signal.default_int_handler:
            monkeypatch.setattr(signal, "signal", real)
            signal.raise_signal(signal.SIGINT)
        return real(number, handler)

    async def work():
        return 1

    monkeypatch.setattr(signal, "signal", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            _event_loop.run_command_coroutine(work)
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        real(signal.SIGINT, signal.default_int_handler)


def test_a_second_interrupt_ends_a_setup_that_hangs(monkeypatch):
    went_on_after = []

    def hangs():
        for number in (1, 2):
            signal.raise_signal(signal.SIGINT)
            went_on_after.append(number)
        raise AssertionError("still hangs")

    async def work():
        raise AssertionError("it started")

    monkeypatch.setattr(asyncio.events, "new_event_loop", hangs)
    try:
        with pytest.raises(KeyboardInterrupt):
            _event_loop.run_command_coroutine(work)
        assert went_on_after == [1]
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)


def test_a_second_interrupt_ends_a_cleanup_that_hangs():
    steps = []

    async def work():
        loop = asyncio.get_running_loop()
        loop.call_soon(signal.raise_signal, signal.SIGINT)
        try:
            await asyncio.sleep(60)
        finally:
            steps.append("cleanup")
            loop.call_soon(signal.raise_signal, signal.SIGINT)
            await asyncio.sleep(1)
            steps.append("waited to its end")

    try:
        with pytest.raises(KeyboardInterrupt):
            _event_loop.run_command_coroutine(work)
        assert steps == ["cleanup"]
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)


def test_the_handler_is_given_back_when_the_coroutine_cannot_be_made():
    failed = []

    def trace(frame, event, _arg):
        if frame.f_code is not _event_loop.run_command_coroutine.__code__:
            return None
        line = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
        if event == "line" and line.strip() == "coroutine = started()":
            failed.append(signal.getsignal(signal.SIGINT))
            raise MemoryError
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        with pytest.raises(MemoryError):
            _event_loop.run_command_coroutine(_returns)
        assert len(failed) == 1
        assert failed[0] is not signal.default_int_handler
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        sys.settrace(before)
        signal.signal(signal.SIGINT, signal.default_int_handler)


def test_the_handler_is_given_back_when_the_close_is_cancelled(monkeypatch):
    async def work():
        try:
            await asyncio.sleep(60)
        finally:
            raise asyncio.CancelledError

    def run(coroutine):
        loop = asyncio.new_event_loop()
        task = loop.create_task(coroutine)
        task._log_destroy_pending = False
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        raise OSError

    monkeypatch.setattr(asyncio, "run", run)
    try:
        with pytest.raises(asyncio.CancelledError):
            _event_loop.run_command_coroutine(work)
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)


@pytest.mark.parametrize("interrupts", [1, 2])
def test_an_interrupt_while_asyncio_closes_its_loop(monkeypatch, leftovers, interrupts):
    """The first lets asyncio finish. The second ends a close that hangs."""
    real = base_events.BaseEventLoop.shutdown_default_executor
    went_on_after = []

    async def interrupted(self, *args):
        for number in range(1, interrupts + 1):
            signal.raise_signal(signal.SIGINT)
            went_on_after.append(number)
        await real(self, *args)

    async def work():
        return 1

    monkeypatch.setattr(
        base_events.BaseEventLoop, "shutdown_default_executor", interrupted
    )
    try:
        with pytest.raises(KeyboardInterrupt):
            _event_loop.run_command_coroutine(work)
        assert went_on_after == [1]
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        if interrupts == 1:
            assert leftovers() == []
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)


async def _returns():
    await asyncio.sleep(0)
    return 1


async def _raises():
    await asyncio.sleep(0)
    raise ValueError("no")


async def _ignores_the_cancel():
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.sleep(0)
    return 1


def _interrupted_at_line(
    number: int, make, *, interrupts: int = 1, below: bool = True
) -> tuple[str, str | None]:
    """How the helper ends with SIGINTs at its ``number``-th line, and that line.

    Every line counts that runs in the helper or below it: asyncio, ``signal``, ``make``.
    With ``below=False`` only the helper's own lines count.
    The line is None if the helper ended before it.
    """
    lines = 0
    where = None
    own = _event_loop.__file__

    def trace(frame, event, _arg):
        nonlocal lines, where
        if event == "line" and (below or frame.f_code.co_filename == own):
            lines += 1
            if lines == number:
                where = f"{frame.f_code.co_filename}:{frame.f_lineno}"
                for _ in range(interrupts):
                    signal.raise_signal(signal.SIGINT)
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        _event_loop.run_command_coroutine(make)
        ended = "returned"
    except BaseException as exc:
        ended = type(exc).__name__
    finally:
        sys.settrace(before)
    return ended, where


@pytest.mark.skipif(sys.platform == "win32", reason="traces the Unix event loop")
@pytest.mark.parametrize("make", [_returns, _raises, _ignores_the_cancel])
def test_one_interrupt_at_any_line_is_one_clean_keyboard_interrupt(make, leftovers):
    """Python's own handler has the lines before ours is set and after it is given back.

    The same holds there: no coroutine exists yet, or it is closed.
    """
    wrong = []
    number = 0
    try:
        # A few are enough, and a failure can leave asyncio with more lines each time.
        while len(wrong) < 5:
            number += 1
            ended, where = _interrupted_at_line(number, make)
            if where is None:
                break
            restored = signal.getsignal(signal.SIGINT) is signal.default_int_handler
            signal.signal(signal.SIGINT, signal.default_int_handler)
            left = leftovers()
            if ended != "KeyboardInterrupt" or not restored or left:
                wrong.append((where, ended, restored, left))
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    assert wrong == []
    assert number > 100  # it did trace asyncio


@pytest.mark.skipif(sys.platform == "win32", reason="traces the Unix event loop")
def test_two_interrupts_at_any_line_of_the_helper_give_the_handler_back(leftovers):
    """The second can cut asyncio off, so what that leaves behind is not checked."""
    wrong = []
    number = 0
    try:
        while len(wrong) < 5:
            number += 1
            ended, where = _interrupted_at_line(
                number, _returns, interrupts=2, below=False
            )
            if where is None:
                break
            restored = signal.getsignal(signal.SIGINT) is signal.default_int_handler
            signal.signal(signal.SIGINT, signal.default_int_handler)
            if ended != "KeyboardInterrupt" or not restored:
                wrong.append((where, ended, restored))
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    assert wrong == []
    assert number > 20
