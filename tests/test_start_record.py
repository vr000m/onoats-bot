"""From a Start's first waiting record to its recorder's own, the status is true.

The socket supervisor and both direct recorders share ``onoats.start_record``.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from onoats import cli, runtime, start_record, status

NOTE = "Downloading the Whisper model org/model before recording starts"
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

# --- The record --------------------------------------------------------------


def _write_nothing(data_dir):
    pass


def _write_waiting(data_dir):
    status.write_prestart_waiting(data_dir, audio_source="socket", note=NOTE)


def _write_other_process(data_dir):
    _write_waiting(data_dir)
    _edit(data_dir, pid=os.getpid() + 1)


def _write_older(data_dir):
    _write_waiting(data_dir)
    _edit(data_dir, start_time=time.time() - 60)


def _write_recorder(data_dir):
    status.write_running(
        data_dir, pid=os.getpid(), audio_source="socket", stt_label="whisper"
    )


def _write_specific(data_dir):
    status.write_prestart_failure(
        data_dir, audio_source="socket", exit_reason="mic-denied", last_error="no mic"
    )


def _edit(data_dir, **changes):
    from dataclasses import replace

    status.write_status(data_dir, replace(status.read_status(data_dir), **changes))


@pytest.mark.parametrize(
    "write",
    [
        _write_nothing,
        _write_waiting,
        _write_other_process,
        _write_older,
        _write_recorder,
        _write_specific,
    ],
)
@pytest.mark.parametrize(
    ("end", "expected"),
    [
        (lambda r: r.settle(0), ("graceful", None, 0)),
        (lambda r: r.settle(1), ("start-failed", None, 1)),
        (lambda r: r.settle(1, exit_reason="why", error="text"), ("why", "text", 1)),
        (lambda r: r.settle_exception(asyncio.CancelledError()), ("graceful", None, 0)),
        (
            lambda r: r.settle_exception(runtime.SttPreflightError("no server")),
            ("start-failed", "no server", 1),
        ),
        (
            lambda r: r.settle_exception(OSError("http://user:SECRET@host")),
            ("start-failed", "OSError", 1),
        ),
    ],
)
def test_only_this_starts_waiting_record_is_replaced(tmp_path, write, end, expected):
    """Whatever else the file holds is another session's, or says more."""
    record = start_record.StartRecord(tmp_path, audio_source="socket")
    write(tmp_path)
    before = status.read_status(tmp_path)
    end(record)
    after = status.read_status(tmp_path)
    if write is not _write_waiting:
        assert after == before
        return
    reason, error, rc = expected
    assert (after.running, after.warning) == (False, None)
    assert (after.exit_reason, after.supervisor_rc) == (reason, rc)
    assert after.last_error == error or error in after.last_error
    assert "SECRET" not in (after.last_error or "")


@pytest.mark.parametrize(
    ("warning", "left"), [(NOTE, None), ("system: no signal", "system: no signal")]
)
def test_the_end_of_a_wait_removes_only_its_note(tmp_path, warning, left):
    record = start_record.StartRecord(tmp_path, audio_source="socket")
    _write_waiting(tmp_path)
    _edit(tmp_path, warning=warning)
    record.wait_is_over()
    after = status.read_status(tmp_path)
    assert (after.running, after.warning) == (True, left)


def test_an_unwritable_status_never_stops_the_start(tmp_path, monkeypatch):
    def full(*_a, **_k):
        raise OSError("disk full")

    record = start_record.StartRecord(tmp_path, audio_source="socket")
    _write_waiting(tmp_path)
    monkeypatch.setattr(status, "write_status", full)
    monkeypatch.setattr(status, "write_prestart_waiting", full)
    monkeypatch.setattr(status, "write_prestart_failure", full)
    record.wait(NOTE)
    record.wait_is_over()
    record.settle(1)


# --- Every way out of a Start ------------------------------------------------


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Start a recorder whose check, and what follows it, a test decides.

    ``seen`` gets the status record at each step.
    """
    from onoats import __main__ as single
    from onoats import dual

    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/nonexistent")
    seen = []

    def read():
        return status.read_status(tmp_path / "data")

    def run(mode, *, check, recorder=None):
        monkeypatch.setenv(
            "AUDIO_SOURCE", "socket" if mode == "supervisor" else "portaudio"
        )

        async def checked(cfg, *, on_wait=None):
            on_wait(NOTE)
            seen.append(read())
            await check()

        async def record(*_a, **_k):
            seen.append(read())
            return await recorder()

        monkeypatch.setattr(runtime, "check_stt_at_start", checked)
        monkeypatch.setattr(dual, "_record_dual", record)
        monkeypatch.setattr(single, "_record_single", record)
        if mode == "supervisor":
            return cli._run_socket_supervisor([])
        return dual.main([]) if mode == "dual" else single.main([])

    run.seen, run.read = seen, read
    return run


MODES = ("supervisor", "dual", "single")


async def _passes():
    pass


async def _refuses():
    raise runtime.SttStartCheckError("no model")


def _signals(sig):
    async def check():
        os.kill(os.getpid(), sig)
        await asyncio.wait_for(asyncio.Event().wait(), 20)

    return check


@pytest.mark.parametrize("mode", MODES)
def test_a_refusal_is_on_record(start, mode, capsys):
    assert start(mode, check=_refuses) == 1
    assert start.seen[0].running and start.seen[0].warning == NOTE
    record = start.read()
    assert (record.running, record.exit_reason) == (False, "stt-check-failed")
    assert record.last_error == "no model"
    assert "no model" in capsys.readouterr().err


@posix
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("mode", MODES)
def test_a_stop_during_the_check_is_clean(start, mode, sig):
    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    assert start(mode, check=_signals(sig)) == 0
    assert len(start.seen) == 1  # no recorder ran
    record = start.read()
    assert (record.running, record.warning, record.last_error) == (False, None, None)
    assert (record.exit_reason, record.supervisor_rc) == ("graceful", 0)
    assert [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)] == before


@pytest.mark.parametrize("ends", ["returns 0", "returns 1", "raises"])
@pytest.mark.parametrize("mode", ["dual", "single"])
def test_a_direct_recorder_that_ends_before_its_own_record(start, mode, ends):
    async def recorder():
        if ends == "raises":
            raise LookupError("no device: http://user:SECRET@host")
        return int(ends[-1])

    if ends == "raises":
        with pytest.raises(LookupError):
            start(mode, check=_passes, recorder=recorder)
    else:
        assert start(mode, check=_passes, recorder=recorder) == int(ends[-1])
    # The note went when the download was over, not when the recorder ran.
    assert start.seen[1].running and start.seen[1].warning is None
    record = start.read()
    clean = ends == "returns 0"
    assert not record.running
    assert record.exit_reason == ("graceful" if clean else "start-failed")
    assert record.supervisor_rc == (0 if clean else 1)
    assert "SECRET" not in (record.last_error or "")


@pytest.mark.parametrize("mode", ["dual", "single"])
def test_a_recorders_own_record_is_left_alone(start, mode):
    data_dir = Path(os.environ["ONOATS_DATA_DIR"])

    async def recorder():
        _write_recorder(data_dir)
        return 1

    start(mode, check=_passes, recorder=recorder)
    assert start.read().running and start.read().stt_label == "whisper"


SUPERVISOR_EXITS = {
    "spawn fails": ("capturer-start-failed", 1),
    "stop during spawn": ("graceful", 0),
    "stop while waiting for sockets": ("graceful", 0),
    "wait for sockets raises": ("start-failed", 1),
    "recorder raises": ("start-failed", 1),
    "recorder returns 1": ("start-failed", 1),
    "recorder returns 0": ("graceful", 0),
    "stop, then the teardown fails": ("capturer-teardown-failed", 1),
}


@posix
@pytest.mark.parametrize("way", SUPERVISOR_EXITS)
def test_every_way_out_of_the_supervisor_after_a_download(
    start, monkeypatch, tmp_path, way
):
    reason, rc = SUPERVISOR_EXITS[way]
    capturer = tmp_path / "capturer"
    capturer.write_text("#!/bin/sh\nexec sleep 60\n")
    capturer.chmod(0o755 if way != "spawn fails" else 0o644)
    notes = []

    async def stop():
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(asyncio.Event().wait(), 20)

    if way == "stop during spawn":
        real_spawn = asyncio.create_subprocess_exec

        async def spawn(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0)  # the supervisor's handler runs
            return await real_spawn(*args, **kwargs)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def sockets(*_a, **_k):
        notes.append(start.read())
        if way.startswith("stop"):
            await stop()
        if way == "wait for sockets raises":
            raise ValueError("http://user:SECRET@host")
        return True

    async def recorder(*_a, **_k):
        notes.append(start.read())
        if way == "recorder raises":
            raise ValueError("http://user:SECRET@host")
        return int(way[-1])

    monkeypatch.setattr(cli, "_wait_for_sockets", sockets)
    monkeypatch.setattr(cli, "_run_recorder_with_capturer", recorder)
    if way == "stop, then the teardown fails":
        real = cli._stop_capturer

        async def survives(*args, **kwargs):
            await real(*args, **kwargs)
            raise OSError("still there")

        monkeypatch.setattr(cli, "_stop_capturer", survives)

    monkeypatch.setenv("ONOATS_CAPTURER_BIN", str(capturer))
    assert start("supervisor", check=_passes) == rc
    assert all(note.running and note.warning is None for note in notes)
    record = start.read()
    assert (record.running, record.warning) == (False, None)
    assert (record.exit_reason, record.supervisor_rc) == (reason, rc)
    assert (record.last_error is None) == (reason == "graceful" or "returns" in way)
    assert "SECRET" not in (record.last_error or "")


# --- Signals around the check ------------------------------------------------


@posix
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize(
    "when", ["during", "as it ends", "in the swap", "after", "never"]
)
def test_a_signal_stops_the_check_or_reaches_the_previous_handler(
    monkeypatch, sig, when
):
    """Never both, never neither, wherever it lands."""
    reached = []
    old = {s: signal.signal(s, lambda n, f: reached.append(n)) for s in (2, 15)}
    swaps = []
    real_signal = signal.signal

    def swap(number, handler):
        swaps.append(number)
        if when == "in the swap" and len(swaps) == 4:  # one of the two is restored
            os.kill(os.getpid(), sig)
        return real_signal(number, handler)

    async def check():
        if when in ("during", "as it ends"):
            signal.raise_signal(sig)
        if when == "during":
            await asyncio.wait_for(asyncio.Event().wait(), 20)

    async def main():
        with monkeypatch.context() as patch:
            patch.setattr(start_record.signal, "signal", swap)
            passed = await start_record._run_unless_stopped(check())
        if when == "after":
            signal.raise_signal(sig)
        await asyncio.sleep(0)  # a cancellation left on this task would end it
        return passed

    try:
        passed = asyncio.run(main())
    finally:
        for number, handler in old.items():
            real_signal(number, handler)
    assert passed == (when in ("in the swap", "after", "never"))
    assert reached == ([sig] if when in ("in the swap", "after") else [])


@posix
def test_a_refusal_beats_a_stop_that_came_with_it():
    async def check():
        signal.raise_signal(signal.SIGTERM)
        raise runtime.SttStartCheckError("no")

    with pytest.raises(runtime.SttStartCheckError):
        asyncio.run(start_record._run_unless_stopped(check()))


def test_a_cancellation_that_is_no_signal_is_not_swallowed():
    async def main():
        task = asyncio.create_task(
            start_record._run_unless_stopped(asyncio.Event().wait())
        )
        await asyncio.sleep(0)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main())


def test_the_check_runs_outside_the_main_thread():
    """Only the main thread can own signals."""
    box = []
    thread = threading.Thread(
        target=lambda: box.append(
            asyncio.run(start_record._run_unless_stopped(_passes()))
        )
    )
    thread.start()
    thread.join(20)
    assert box == [True]


# --- The end of the process --------------------------------------------------


def _python(script, *argv, env=None):
    return subprocess.Popen(
        [sys.executable, "-c", script, *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ | (env or {}),
    )


ENDS = ("0", "3", "raises", "exits")


@pytest.mark.parametrize(
    ("call", "end"), list(itertools.product(("none", "short", "stuck"), ENDS))
)
def test_a_call_left_running_changes_neither_the_code_nor_the_output(call, end):
    """``sleep`` from libc: native code that no exception can interrupt."""
    if end == "exits" and call == "stuck":
        pytest.skip("argparse exits before any call can start")
    process = _python(
        """
import asyncio, ctypes, sys, threading
from loguru import logger
from onoats import _event_loop
call, end = sys.argv[1:]
libc = ctypes.CDLL(None)
over = threading.Event()
async def leave(function, *args):
    task = asyncio.ensure_future(_event_loop.run_in_own_thread(function, *args))
    await asyncio.sleep(0)
    task.cancel()
def entrypoint():
    if call == "short":
        asyncio.run(leave(over.wait))
    if call == "stuck":
        asyncio.run(leave(libc.sleep, 60))
    over.set()
    print("printed", end="")
    logger.info("logged")
    if end == "raises":
        raise LookupError("boom")
    if end == "exits":
        sys.exit(2)
    return int(end)
code = _event_loop.exit_code_of(entrypoint)
print(" returned", end="")
sys.exit(code)
""",
        call,
        end,
    )
    try:
        out, err = process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == {"0": 0, "3": 3, "raises": 1, "exits": 2}[end]
    normal = call != "stuck" and end in ("0", "3")
    assert out == ("printed returned" if normal else "printed")
    assert "logged" in err and ("LookupError: boom" in err) == (end == "raises")


@posix
@pytest.mark.parametrize("entry", ["bot socket", "bot portaudio", "bot-single", "-m"])
def test_a_stop_during_a_stuck_native_call_ends_the_process(tmp_path, entry):
    """The interpreter would wait for the call; the app gives up on Quit at 15 s."""
    process = _python(
        """
import ctypes, runpy, sys
from onoats import cli, runtime
from onoats.stt import whisper_download
libc = ctypes.CDLL(None)
def stuck(model, *, mlx):
    print("in the call", flush=True)
    libc.sleep(60)
whisper_download.model_folder = stuck
runtime._whisper_packages_missing = lambda: None
runtime._whisper_model = lambda cfg: ("org/model", True)
entry = sys.argv[1]
if entry == "-m":
    sys.argv = ["onoats"]
    runpy.run_module("onoats", run_name="__main__")
else:
    sys.exit(cli.main([entry.split()[0]]))
""",
        entry,
        env={
            "AUDIO_SOURCE": "socket" if entry == "bot socket" else "portaudio",
            "STT_SERVICE": "whisper",
            "ONOATS_DIARIZATION": "0",
            "ONOATS_DATA_DIR": str(tmp_path / "data"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "ONOATS_CAPTURER_BIN": "/nonexistent",
        },
    )
    try:
        assert process.stdout.readline() == "in the call\n"
        began = time.monotonic()
        process.send_signal(signal.SIGTERM)
        _, err = process.communicate(timeout=30)
        took = time.monotonic() - began
    finally:
        process.kill()
    assert process.returncode == 0, err
    # One second of grace, and room for a loaded machine.
    assert took < 8, err
