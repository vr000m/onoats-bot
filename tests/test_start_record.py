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
from _deepgram import require_own_websocket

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


def _write_graceful(data_dir):
    _write_recorder(data_dir)
    status.write_stopped(data_dir)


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
        (lambda r: r.settle(1), ("start-failed", "the run log has the reason", 1)),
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
def test_a_start_ends_with_a_stopped_record_of_its_own(tmp_path, write, end, expected):
    """Another session's record is never changed, and the first reason stays."""
    record = start_record.StartRecord(tmp_path, audio_source="socket")
    write(tmp_path)
    before = status.read_status(tmp_path)
    end(record)
    after = status.read_status(tmp_path)
    reason, error, rc = expected
    not_ours = write in (_write_nothing, _write_other_process, _write_older)
    if write is _write_specific or (not_ours and rc == 0):
        assert after == before
        return
    assert after.stt_label == ("whisper" if write is _write_recorder else "")
    if write is _write_recorder:  # the reason is in its log; the text is not ours
        # It recorded, so it is no Start that failed.
        reason = reason.replace("start-failed", "recording-failed")
        assert (after.running, after.exit_reason) == (False, reason)
        return
    assert (after.running, after.warning) == (False, None)
    assert (after.exit_reason, after.supervisor_rc) == (reason, rc)
    assert after.last_error == error or error in after.last_error
    assert "SECRET" not in (after.last_error or "")


NOTES = {
    "plain": NOTE,
    "word and colon": "Downloading the Whisper model /m/Meeting: English before",
    "semicolon": "Downloading the Whisper model /m/a; b before",
    "both, twice": "Downloading /m/a: b; c: d;; e:: f before",
    "newline": "Downloading the Whisper model /m/a\nb: c before",
    "very long": "Downloading the Whisper model /m/" + "x: y; " * 2000,
    "with a secret": "Downloading the Whisper model org/SECRETKEY: a before",
}
CAPTURE = "system: no signal"


@pytest.mark.parametrize("note", NOTES)
@pytest.mark.parametrize(
    "now", ["the note", "a capture warning", "both", "nothing", "another session"]
)
def test_the_end_of_a_wait_removes_only_its_note(tmp_path, monkeypatch, note, now):
    """Whatever the note says: a folder's name can look like a capture warning."""
    monkeypatch.setattr(runtime, "_log_secrets", {"SECRETKEY"})
    record = start_record.StartRecord(tmp_path, audio_source="socket")
    record.wait(NOTES[note])
    shown = status.read_status(tmp_path).warning
    assert shown.startswith("Downloading") and "SECRETKEY" not in shown
    assert status.parse_warning_branches(shown) == {}
    if now == "a capture warning":  # as the supervisor writes it
        status.set_warning_branch(tmp_path, "system", "no signal")
    elif now != "the note":
        warning = {"both": f"{shown}; {CAPTURE}", "nothing": None}.get(now, shown)
        _edit(tmp_path, warning=warning)
    if now == "another session":
        _edit(tmp_path, pid=os.getpid() + 1)
    record.wait_is_over()
    after = status.read_status(tmp_path)
    left = {"a capture warning": CAPTURE, "both": CAPTURE, "another session": shown}
    assert (after.running, after.warning) == (True, left.get(now))
    if now == "a capture warning":
        assert list(after.warning_at) == ["system"]


@pytest.mark.parametrize("note", NOTES)
def test_a_note_never_reaches_the_recording(tmp_path, note):
    """Also when the write that takes it away failed."""
    record = start_record.StartRecord(tmp_path, audio_source="socket")
    record.wait(NOTES[note])
    _write_recorder(tmp_path)
    assert status.read_status(tmp_path).warning is None


@pytest.mark.parametrize(
    "write",
    [
        lambda r, text: r.wait(text),
        lambda r, text: r.settle(1, error=text),
        lambda r, text: r.settle_exception(runtime.SttPreflightError(text)),
        lambda r, text: r.add_verdict(1, exit_reason="why", error=text),
        lambda r, text: (
            _write_recorder(r._data_dir),
            r.add_verdict(1, exit_reason="why", error=text),
        ),
    ],
)
def test_every_text_of_a_start_is_masked(tmp_path, monkeypatch, write):
    monkeypatch.setattr(runtime, "_log_secrets", {"SECRETKEY"})
    write(start_record.StartRecord(tmp_path, audio_source="socket"), "a SECRETKEY b")
    text = status.status_path(tmp_path).read_text()
    assert "a [REDACTED] b" in text and "SECRETKEY" not in text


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
#
# Rows: entrypoint x phase x whether the Start had waited x outcome. A cell that is
# not in ``_cells`` cannot happen:
#   bot-single        has no diarization to refuse
#   dual, bot-single  have no capturer: no spawn, no socket wait, no capturer death
#   diarization       comes before the check, the first thing that can wait

PHASES = {
    "supervisor": ("diarization", "check", "spawn", "sockets", "recorder", "recording"),
    "dual": ("diarization", "check", "recorder", "recording"),
    "single": ("check", "recorder", "recording"),
}
MODES = tuple(PHASES)
REASONS = {
    ("check", "refused"): "stt-check-failed",
    ("spawn", "refused"): "capturer-start-failed",
    ("sockets", "refused"): "capturer-start-timeout",
}


def _cells():
    for mode, phases in PHASES.items():
        for phase, waited in itertools.product(phases, (False, True)):
            if phase == "diarization" and waited:
                continue
            outcomes = ["refused", "error", "stop"]
            if mode == "supervisor" and phase in ("recorder", "recording"):
                outcomes.append("capturer dies")
            if phase == "recording":
                outcomes.append("no record of its own")
            for outcome in outcomes:
                yield pytest.param(
                    mode,
                    phase,
                    waited,
                    outcome,
                    id=f"{mode}-{phase}-{waited}-{outcome}",
                )


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Run one cell of the table. Returns the exit code, or the error's type.

    ``steps`` gets the phases that ran, ``older`` is the record of an older session.
    """
    from onoats import __main__ as single
    from onoats import dual

    data_dir = tmp_path / "data"
    capturer = tmp_path / "capturer"
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("ONOATS_DIARIZATION", "1")
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", str(capturer))
    monkeypatch.setattr(cli, "_RECORDER_DRAIN_GRACE_SEC", 0.2)
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    real_spawn = asyncio.create_subprocess_exec
    real_running = status.write_running
    status.write_running(
        data_dir, pid=os.getpid() + 1, audio_source="socket", stt_label="other"
    )
    _edit(data_dir, running=False, exit_reason="graceful", start_time=1.0)

    def run(mode, phase, waited, outcome, argv=()):
        capturer.write_text(
            "#!/bin/sh\nexec sleep 60\n"
            if outcome != "capturer dies"
            else "#!/bin/sh\nsleep 0.3\nexit 10\n"
        )
        capturer.chmod(0o755)
        monkeypatch.setenv(
            "AUDIO_SOURCE", "socket" if mode == "supervisor" else "portaudio"
        )

        def here(name):
            run.steps.append(name)
            if name != phase:
                return False
            if outcome == "error":
                raise LookupError("http://user:SECRET@host")
            if outcome == "stop":
                os.kill(os.getpid(), signal.SIGTERM)
            return True

        async def diarization(cfg):
            if here("diarization") and outcome == "refused":
                raise runtime.DiarizationPreflightError("no weights")
            await asyncio.sleep(0.05)  # a signal is handled here

        async def check(cfg, *, on_wait=None):
            await asyncio.sleep(0.05)  # a signal is handled here
            if waited:
                on_wait(NOTE)
            if here("check") and outcome == "refused":
                raise runtime.SttStartCheckError("no model")
            await asyncio.sleep(0.05)

        async def spawn(*args, **kwargs):
            if here("spawn") and outcome == "refused":
                raise FileNotFoundError(2, "No such file")
            await asyncio.sleep(0.05)
            return await real_spawn(*args, **kwargs)

        async def sockets(*_a, **_k):
            if here("sockets") and outcome == "refused":
                return False
            await asyncio.sleep(0.05)
            return True

        async def record(*_a, **_k):
            if here("recorder"):
                if outcome == "refused":
                    raise runtime.SttPreflightError("no server")
                await asyncio.sleep(20)
            run.at_recorder = status.read_status(data_dir)
            stop = asyncio.Event()
            runtime._install_signal_handlers(
                stop, asyncio.Event(), None, None, asyncio.get_running_loop()
            )
            with monkeypatch.context() as patch:
                if outcome == "no record of its own":
                    patch.setattr(status, "write_running", _full)
                runtime._write_status_running(
                    data_dir,
                    audio_source="socket",
                    stt_label="whisper",
                    start_epoch=time.time(),
                )
            assert status.write_running is real_running
            if outcome == "no record of its own":
                here("recording")
                return 1
            reason = "fatal_error_frame"
            try:
                if here("recording") and outcome == "stop":
                    await asyncio.wait_for(stop.wait(), 20)
                    reason = "graceful"
                elif outcome == "capturer dies":
                    await asyncio.sleep(0.4)  # its sockets close
            finally:
                status.write_stopped(data_dir, exit_reason=reason)
            return 0 if reason == "graceful" else 1

        monkeypatch.setattr(runtime, "_preflight_diarization", diarization)
        monkeypatch.setattr(runtime, "check_stt_at_start", check)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(cli, "_wait_for_sockets", sockets)
        monkeypatch.setattr(dual, "_record_dual", record)
        monkeypatch.setattr(single, "_record_single", record)
        entry = {
            "supervisor": cli._run_socket_supervisor,
            "dual": dual.main,
            "single": single.main,
        }[mode]
        try:
            return entry(list(argv))
        except LookupError as exc:
            return type(exc)

    run.steps, run.older = [], status.read_status(data_dir)
    run.read = lambda: status.read_status(data_dir)
    return run


def _full(*_a, **_k):
    raise OSError("disk full")


@posix
@pytest.mark.parametrize(("mode", "phase", "waited", "outcome"), _cells())
def test_every_way_out_of_a_start(start, mode, phase, waited, outcome):
    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    began = time.time()
    ended = start(mode, phase, waited, outcome)
    record = start.read()
    # Refusals that cost nothing come first, and nothing runs after the end.
    assert start.steps == list(PHASES[mode][: PHASES[mode].index(phase) + 1])
    assert [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)] == before
    if phase == "recording" and waited:
        assert start.at_recorder.warning is None  # the wait was over by then

    if outcome == "stop":
        assert ended == 0
        if not waited and phase != "recording":  # nothing went wrong, nothing to say
            assert record == start.older
            return
        assert (record.running, record.warning) == (False, None)
        assert (record.exit_reason, record.last_error) == ("graceful", None)
        assert record.start_time >= began
        return

    assert ended == (LookupError if outcome == "error" else 1)
    if outcome == "no record of its own":
        # The recorder ran without a status file: its log and exit code say it all.
        # The record of the wait is ended, but not as a Start that failed.
        if waited:
            assert (record.running, record.pid) == (False, os.getpid())
            assert record.exit_reason == (
                "fatal_error_frame" if mode == "supervisor" else "recording-failed"
            )
        else:
            assert record == start.older
        return
    assert (record.running, record.pid) == (False, os.getpid())
    assert record.start_time >= began and "SECRET" not in str(record)
    if phase == "recording":  # the recorder's own reason stays
        # ... unless the supervisor knows more.
        dies = outcome == "capturer dies"
        assert record.exit_reason == ("mic-denied" if dies else "fatal_error_frame")
        assert record.stt_label == "whisper"
        return
    assert record.supervisor_rc == 1
    if outcome == "capturer dies":
        assert record.exit_reason == "mic-denied"
        return
    assert record.exit_reason == REASONS.get((phase, outcome), "start-failed")
    says = {
        "diarization": "no weights",
        "check": "no model",
        "spawn": "No such file",
        "sockets": "did not create its sockets",
        "recorder": "no server",
    }[phase]
    assert ("LookupError" if outcome == "error" else says) in record.last_error


@posix
@pytest.mark.parametrize("mode", MODES)
def test_every_recorder_keeps_what_is_said_out_of_the_log(start, monkeypatch, mode):
    from loguru import logger

    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    logger.configure(patcher=lambda record: None)
    try:
        assert start(mode, "recording", False, "stop") == 0
        seen: list[str] = []
        sink = logger.add(lambda message: seen.append(str(message)), level=0)
        logger.debug("Transcription: [hello there]")
        logger.remove(sink)
    finally:
        logger.configure(patcher=lambda record: None)
    assert seen[0].endswith("Transcription: [11 chars]\n")


@posix
@pytest.mark.parametrize("mode", MODES)
def test_a_start_without_the_lock_writes_nothing(start, mode):
    import fcntl

    active = Path(os.environ["ONOATS_DATA_DIR"]) / ".active"
    fd = os.open(active / "onoats.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert start(mode, "check", True, "refused") == 1
    finally:
        os.close(fd)
    assert start.steps == [] and start.read() == start.older


@pytest.mark.parametrize("mode", MODES)
def test_a_start_that_loses_the_lock_later_writes_nothing(start, monkeypatch, mode):
    """Another recorder can own the status file by then."""

    def lost(cfg, *, on_wait=None):
        raise runtime.RecorderAlreadyRunningError("lost")

    monkeypatch.setattr(runtime, "SttStartCheckError", lambda text: lost(None))
    try:
        start(mode, "check", False, "refused")
    except runtime.RecorderAlreadyRunningError:
        pass
    assert start.read() == start.older


# What the file holds when the capturer cannot be stopped -> the reason it then gives.
TEARDOWN = {
    "none": (_write_nothing, "capturer-teardown-failed"),
    "another session": (_write_older, None),
    "waiting": (_write_waiting, "capturer-teardown-failed"),
    "running": (_write_recorder, "capturer-teardown-failed"),
    "graceful": (_write_graceful, "capturer-teardown-failed"),
    "failed": (_write_specific, "mic-denied"),
}


@pytest.mark.parametrize("before", ["rc 0", "rc 1", "cancelled", "raised"])
@pytest.mark.parametrize("held", TEARDOWN)
def test_a_failed_teardown_is_the_reason_unless_there_is_one(
    start, monkeypatch, held, before
):
    """In the file for the app, and always in the exit code."""
    data_dir = Path(os.environ["ONOATS_DATA_DIR"])
    write, reason = TEARDOWN[held]
    real = cli._stop_capturer

    async def survives(*args, **kwargs):
        await real(*args, **kwargs)
        return False

    async def recorded(*_a, **_k):
        write(data_dir)
        if before == "cancelled":
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(20)
        if before == "raised":
            raise LookupError("boom")
        return int(before == "rc 1")

    monkeypatch.setattr(cli, "_stop_capturer", survives)
    monkeypatch.setattr(cli, "_run_recorder_with_capturer", recorded)
    monkeypatch.setattr(runtime, "_running_status_tried_at", float("-inf"))
    ended = start("supervisor", None, False, None)
    record = start.read()
    assert ended == (LookupError if before == "raised" else 1)
    if before == "raised":  # its own reason, as before; the teardown is in the log
        reason = {
            "graceful": "graceful",
            "failed": "mic-denied",
            "running": "recording-failed",
        }.get(held, "start-failed")
    assert (record.running, record.exit_reason) == (
        False,
        reason or "capturer-teardown-failed",
    )
    assert record.pid == os.getpid() and record.warning is None
    if reason == "capturer-teardown-failed":
        assert record.supervisor_rc == 1
        assert record.last_error == "the capturer could not be stopped"


@posix
@pytest.mark.parametrize("phase", ["sockets", "recording"])
@pytest.mark.parametrize("waited", [False, True])
def test_a_stop_whose_teardown_fails_is_on_record(start, monkeypatch, phase, waited):
    real = cli._stop_capturer

    async def survives(*args, **kwargs):
        await real(*args, **kwargs)
        raise OSError("still there")

    monkeypatch.setattr(cli, "_stop_capturer", survives)
    assert start("supervisor", phase, waited, "stop") == 1
    record = start.read()
    assert (record.running, record.exit_reason) == (False, "capturer-teardown-failed")
    assert record.supervisor_rc == 1 and record.last_error
    assert record.stt_label == ("whisper" if phase == "recording" else "")


@posix
def test_a_stop_while_a_failed_capturer_is_stopped_hides_no_failure(start, monkeypatch):
    real = cli._stop_capturer

    async def slow(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)  # the signal is handled here
        return await real(*args, **kwargs)

    monkeypatch.setattr(cli, "_stop_capturer", slow)
    assert start("supervisor", "sockets", False, "refused") == 1
    assert start.read().exit_reason == "capturer-start-timeout"


@posix
def test_a_stop_after_the_capturer_died_hides_no_failure(start, monkeypatch):
    """The recorder has no signal handlers yet, so the stop cancels the Start."""
    real = cli._drain_recorder_bounded

    async def stopped(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return await real(*args, **kwargs)

    monkeypatch.setattr(cli, "_drain_recorder_bounded", stopped)
    monkeypatch.setattr(cli, "_RECORDER_DRAIN_GRACE_SEC", 5)
    assert start("supervisor", "recorder", False, "capturer dies") == 1
    assert start.read().exit_reason == "mic-denied"


def test_a_missing_capturer_is_refused_before_a_download(start, monkeypatch):
    monkeypatch.delenv("ONOATS_CAPTURER_BIN")
    assert start("supervisor", "check", True, "refused") == 1
    record = start.read()
    assert start.steps == []
    assert (record.pid, record.running) == (os.getpid(), False)
    assert "ONOATS_CAPTURER_BIN" in record.last_error


@pytest.mark.parametrize("mode", MODES)
def test_a_bad_category_is_refused_before_the_start(start, mode):
    """Before the lock, in every entrypoint: nothing ran and nothing is written."""
    assert start(mode, "check", True, "refused", argv=["--category", "n/a!"]) == 1
    assert start.steps == [] and start.read() == start.older


# --- The stop signals ---------------------------------------------------------


def _run_start(data_dir, start, lock=lambda: None):
    return start_record.run_start(
        start, data_dir, audio_source="socket", acquire_lock=lock
    )


@posix
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("when", ["in the lock", "during", "as it ends", "twice"])
def test_a_signal_ends_a_start_that_does_not_record_yet(tmp_path, sig, when):
    async def start(_record):
        if when != "in the lock":
            signal.raise_signal(sig)
        if when == "twice":
            signal.raise_signal(sig)
        if when != "as it ends":
            await asyncio.wait_for(asyncio.Event().wait(), 20)
        await asyncio.sleep(0.05)
        return 1

    def lock():
        if when == "in the lock":
            signal.raise_signal(sig)

    old = [signal.getsignal(s) for s in (2, 15)]
    assert asyncio.run(_run_start(tmp_path, start, lock)) == 0
    assert [signal.getsignal(s) for s in (2, 15)] == old
    assert status.read_status(tmp_path) is None


@posix
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("when", ["as the recorder takes over", "later"])
def test_a_signal_reaches_a_recorder_that_took_over(tmp_path, sig, when):
    async def start(_record):
        stop = asyncio.Event()
        if when != "later":
            signal.raise_signal(sig)
        runtime._install_signal_handlers(
            stop, asyncio.Event(), None, None, asyncio.get_running_loop()
        )
        if when == "later":
            signal.raise_signal(sig)
        await asyncio.wait_for(stop.wait(), 20)
        return 7

    assert asyncio.run(_run_start(tmp_path, start)) == 7


@posix
def test_a_refusal_beats_a_stop_that_came_with_it(tmp_path):
    async def start(_record):
        signal.raise_signal(signal.SIGTERM)
        raise runtime.SttStartCheckError("no")

    with pytest.raises(runtime.SttStartCheckError):
        asyncio.run(_run_start(tmp_path, start))
    assert status.read_status(tmp_path).exit_reason == "stt-check-failed"


def test_a_cancellation_that_is_no_signal_is_not_swallowed(tmp_path):
    async def main():
        task = asyncio.create_task(
            _run_start(tmp_path, lambda _record: asyncio.Event().wait())
        )
        await asyncio.sleep(0)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main())


def test_a_start_runs_outside_the_main_thread(tmp_path):
    """Only the main thread can own signals."""

    async def start(_record):
        return 7

    box = []
    thread = threading.Thread(
        target=lambda: box.append(asyncio.run(_run_start(tmp_path, start)))
    )
    thread.start()
    thread.join(20)
    assert box == [7]


# --- The end of the process --------------------------------------------------


def _python(script, *argv, env=None):
    return subprocess.Popen(
        [sys.executable, "-c", script, *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        | (env or {}),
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
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("end", ["0", "3", "raises"])
def test_a_stop_in_the_grace_changes_no_exit_code(sig, end):
    """A second Ctrl+C right after the first."""
    process = _python(
        """
import asyncio, ctypes, sys
from onoats import _event_loop
async def leave():
    call = _event_loop.run_in_own_thread(ctypes.CDLL(None).sleep, 60)
    task = asyncio.ensure_future(call)
    await asyncio.sleep(0)
    task.cancel()
real = _event_loop._own_calls_still_run
def still_run():
    print("in the grace", flush=True)
    return real()
_event_loop._own_calls_still_run = still_run
def entrypoint():
    asyncio.run(leave())
    if sys.argv[1] == "raises":
        raise LookupError("boom")
    return int(sys.argv[1])
sys.exit(_event_loop.exit_code_of(entrypoint))
""",
        end,
    )
    try:
        assert process.stdout.readline() == "in the grace\n"
        process.send_signal(sig)
        _, err = process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == {"0": 0, "3": 3, "raises": 1}[end], err
    assert "KeyboardInterrupt" not in err
    assert err.count("LookupError: boom") == (end == "raises")


@posix
@pytest.mark.parametrize("entry", ["bot socket", "bot portaudio", "bot-single", "-m"])
@pytest.mark.parametrize(
    "call",
    ["packages", "cache", "cache again", "lookup", "devices", "load", "kickstart"],
)
def test_a_stop_during_a_stuck_native_call_ends_the_process(tmp_path, entry, call):
    """The interpreter would wait for the call; the app gives up on Quit at 15 s.

    packages: the import of Whisper. cache: is its model here, asked by the check at
    Start and again for the service. lookup: the address of Deepgram. devices: the
    question which microphone to use. load: a CPU Whisper model. kickstart: launchctl.
    """
    if entry == "bot socket" and call not in ("packages", "cache", "lookup"):
        pytest.skip("needs a capturer; the recorder is the one of `bot portaudio`")
    if call == "lookup":
        require_own_websocket()
    process = _python(
        """
import ctypes, runpy, socket, sys, types
from onoats import cli, dual, runtime
from onoats.config import audio_devices
from onoats.stt import whisper_download
libc = ctypes.CDLL(None)
def stuck(*args, **kwargs):
    print("in the call", flush=True)
    while True:  # a signal ends one sleep in the main thread
        libc.sleep(60)
entry, call = sys.argv[1:]
answers = iter(["/m"] if call == "cache again" else [])
def model_folder(*args, **kwargs):
    if call.startswith("cache"):
        return next(answers, None) or stuck()
    return "/m"
whisper_download.model_folder = model_folder
runtime._whisper_packages_missing = stuck if call == "packages" else lambda: None
runtime._whisper_model = lambda cfg: ("org/model", False)
runtime._mlx_available = lambda: False
# No audio is opened, so this needs no PyAudio.
audio_devices.require_portaudio = lambda: None
local_audio = types.ModuleType("pipecat.transports.local.audio")
local_audio.LocalAudioTransport = local_audio.LocalAudioTransportParams = None
sys.modules[local_audio.__name__] = local_audio
if call == "lookup":
    socket.getaddrinfo = stuck
if call == "devices":
    dual._build_portaudio_transports = audio_devices.select_input_device = stuck
if call == "load":
    import faster_whisper
    faster_whisper.WhisperModel = stuck
if call == "kickstart":
    from onoats.stt import launchd
    launchd.kickstart_stt_server = stuck
if call in ("cache again", "load", "kickstart"):
    dual._build_portaudio_transports = lambda cfg: (None, None, 0, 0)
    audio_devices.select_input_device = lambda **k: 0
if entry == "-m":
    sys.argv = ["onoats"]
    runpy.run_module("onoats", run_name="__main__")
else:
    sys.exit(cli.main([entry.split()[0]]))
""",
        entry,
        call,
        env={
            "AUDIO_SOURCE": "socket" if entry == "bot socket" else "portaudio",
            "STT_SERVICE": {"lookup": "deepgram", "kickstart": "websocket"}.get(
                call, "whisper"
            ),
            "STT_WS_HOST": "127.0.0.1",
            "STT_WS_PORT": "9",  # nothing listens there
            "STT_LAUNCHD_LABEL": "onoats.test",
            "DEEPGRAM_API_KEY": "k" * 40,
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
