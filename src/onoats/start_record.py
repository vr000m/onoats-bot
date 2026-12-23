"""What a Start does before its recorder has a status record of its own.

The check of the speech-to-text service can take minutes (it may download a Whisper
model), so a Start can show a waiting record first. The rule: from the first waiting
record until the recorder's own running record, every exit leaves a truthful stopped
record. A Start that wrote no waiting record leaves the status file alone, except
that a refusal always writes its reason.

The socket supervisor (``cli``) uses :class:`StartRecord` directly, because it owns
the capturer and the stop signals for the whole Start. The direct recorders
(``dual`` and ``__main__``) use :func:`run_checked_recorder`.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from loguru import logger

from onoats import runtime, status


class StartRecord:
    """The status record of one Start, until its recorder writes its own."""

    def __init__(self, data_dir: Path, *, audio_source: str):
        self._data_dir = data_dir
        self._audio_source = audio_source
        # No record this Start writes is older; an older one is another session's.
        self.floor = time.time()

    async def check_stt(self, cfg) -> None:
        """Run the check at Start, with its waiting note and its refusal on record."""
        try:
            await runtime.check_stt_at_start(cfg, on_wait=self.wait)
        except runtime.SttStartCheckError as exc:
            # No recorder will write a record, so an older session's would show.
            self._write(
                status.write_prestart_failure,
                exit_reason="stt-check-failed",
                last_error=str(exc),
            )
            raise
        self.wait_is_over()

    def wait(self, note: str) -> None:
        self._write(status.write_prestart_waiting, note=note)

    def wait_is_over(self) -> None:
        """Take the note away: what it says is no longer true."""
        record = self._waiting()
        # A capture warning can have replaced the note already; that one stays.
        if record is not None and status.unparsed_warning_text(record.warning):
            try:
                status.write_status(self._data_dir, replace(record, warning=None))
            except OSError as exc:
                self._not_written(exc)

    def settle(
        self, rc: int, *, exit_reason: str | None = None, error: str | None = None
    ) -> None:
        """Replace a waiting record that is still there with a stopped one.

        A no-op once anything else was written: the recorder's own record, or a
        stop with a more specific reason.
        """
        if self._waiting() is not None:
            self._write(
                status.write_prestart_failure,
                exit_reason=exit_reason or ("start-failed" if rc else "graceful"),
                last_error=error,
                supervisor_rc=rc,
            )

    def settle_exception(self, exc: BaseException) -> None:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            self.settle(0)
        elif isinstance(exc, runtime.SttPreflightError):
            self.settle(1, error=str(exc))
        else:
            # The type only: the text of a library's error can quote a URL with
            # a password in it.
            self.settle(
                1,
                error=(
                    f"recording did not start ({type(exc).__name__}); "
                    "the run log has the reason"
                ),
            )

    def _waiting(self) -> status.StatusRecord | None:
        """This Start's waiting record, if that is still what the file holds."""
        # Read back, not remembered: a write can fail, and the recorder writes too.
        # Only a record from before a recorder has an empty STT label.
        record = status.read_status(self._data_dir)
        if (
            record is not None
            and record.running
            and record.pid == os.getpid()
            and record.start_time >= self.floor
            and not record.stt_label
        ):
            return record
        return None

    def _write(self, write, **fields) -> None:
        try:
            write(self._data_dir, audio_source=self._audio_source, **fields)
        except OSError as exc:
            self._not_written(exc)

    @staticmethod
    def _not_written(exc: OSError) -> None:
        logger.warning(f"Start: could not write the status file ({exc})")


async def run_checked_recorder(
    cfg,
    data_dir: Path,
    *,
    audio_source: str,
    recorder: Callable[[], Awaitable[int]],
) -> int:
    """Check the STT service, then run ``recorder``; 0 if a stop ended the check."""
    record = StartRecord(data_dir, audio_source=audio_source)
    try:
        if not await _run_unless_stopped(record.check_stt(cfg)):
            logger.info("Stopped before recording started")
            record.settle(0)
            return 0
        rc = await recorder()
    except BaseException as exc:
        record.settle_exception(exc)
        raise
    record.settle(rc)
    return rc


async def _run_unless_stopped(awaitable: Awaitable[None]) -> bool:
    """Run ``awaitable``; False if SIGINT or SIGTERM came before it was over.

    Plain ``signal.signal`` handlers, not ``loop.add_signal_handler``: the loop drops
    a signal it has received but not yet handled when its handler is removed.
    """
    loop = asyncio.get_running_loop()
    # A task of its own: a cancellation that lands as the check ends must not stay
    # pending on the caller's task.
    task = asyncio.ensure_future(awaitable)
    stopped = False

    def stop(_signum, _frame) -> None:
        nonlocal stopped
        if not stopped:
            stopped = True
            task.cancel()
            loop.call_soon_threadsafe(lambda: None)  # wake the loop

    previous = {}
    if (
        sys.platform != "win32"
        and threading.current_thread() is threading.main_thread()
    ):
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, stop)
    try:
        await task
    except asyncio.CancelledError:
        if not stopped:
            raise
    finally:
        if previous:
            # Blocked for the swap, so that a signal in the middle of it waits for
            # the handler that comes next.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, previous)
            for sig, handler in previous.items():
                signal.signal(sig, handler or signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    # Read after the swap: up to then a signal is a stop.
    return not stopped
