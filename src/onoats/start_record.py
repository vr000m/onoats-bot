"""One Start, from its instance lock until its recorder records.

All three entrypoints (the socket supervisor in ``cli``, ``dual`` and ``__main__``)
run their Start through :func:`run_start`, the one owner of two things in that time:

* the stop signals: SIGINT and SIGTERM end the Start cleanly (exit code 0), until the
  recorder installs handlers of its own;
* the status file: every write goes through :class:`StartRecord`.

What a Start leaves in the status file, whether or not it had to wait first:

=======================  =========================================================
how the Start ends       the status file
=======================  =========================================================
lock not obtained        untouched: it belongs to the recorder that has the lock
failure                  a stopped record of this Start, with the reason
stop, after a wait       a stopped record, ``graceful``
stop, without a wait     untouched: nothing went wrong, so the record of the last
                         session stays the last word
after the recorder's     the recorder's record, stopped; only the supervisor's own
own record               verdict (``add_verdict``) changes the reason. That the
                         capturer could not be stopped changes only ``graceful``
=======================  =========================================================

If the recorder's running record could not be written, the recording went on without
a status file, and none is made up afterwards. The record of a wait is still ended, but
as ``recording-failed``: only a Start that never recorded is a ``start-failed``.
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
from onoats.config import ConfigTableError
from onoats.config.audio_devices import PortAudioMissingError

_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_CLEAN_REASON = "graceful"


async def run_start(
    start: Callable[[StartRecord], Awaitable[int]],
    data_dir: Path,
    *,
    audio_source: str,
    acquire_lock: Callable[[], None],
) -> int:
    """Take the lock and run ``start``; 0 if a stop ended it before it recorded."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    stopped = False

    def stop() -> None:
        nonlocal stopped
        if not stopped:
            stopped = True
            runtime._mark_graceful_shutdown_requested()
            task.cancel()

    previous = {}
    if (
        sys.platform != "win32"
        and threading.current_thread() is threading.main_thread()
    ):
        for sig in _STOP_SIGNALS:
            previous[sig] = signal.getsignal(sig)
            loop.add_signal_handler(sig, stop)
    try:
        acquire_lock()
        record = StartRecord(data_dir, audio_source=audio_source)
        try:
            rc = await start(record)
        except BaseException as exc:
            record.settle_exception(exc)
            raise
        record.settle(rc)
        return rc
    except asyncio.CancelledError:
        if not stopped:
            raise
        logger.info("Stopped before recording started")
        return 0
    finally:
        for sig, handler in previous.items():
            loop.remove_signal_handler(sig)
            signal.signal(sig, handler or signal.SIG_DFL)


class StartRecord:
    """The status record of one Start. See the table in the module docstring."""

    def __init__(self, data_dir: Path, *, audio_source: str):
        self._data_dir = data_dir
        self.audio_source = audio_source
        # No record this Start writes is older; an older one is another session's.
        self.floor = time.time()

    async def check_stt(self, cfg) -> None:
        """Run the check at Start, with a note in the status file while it waits."""
        await runtime.check_stt_at_start(cfg, on_wait=self.wait)
        self.wait_is_over()

    def wait(self, note: str) -> None:
        self._write(
            status.write_prestart_waiting, audio_source=self.audio_source, note=note
        )

    def wait_is_over(self) -> None:
        """Take the note away: what it says is no longer true."""
        record = self._own()
        if not _is_waiting(record):
            return
        # A capture warning can have replaced the note already; that one stays. No
        # note reads as one (see status.write_prestart_waiting).
        left = status.branch_warnings(record.warning)
        if left != record.warning:
            self._write(status.write_status, replace(record, warning=left))

    def settle(
        self, rc: int, *, exit_reason: str | None = None, error: str | None = None
    ) -> None:
        """Leave the record the table names. The first reason given is the one kept."""
        record = self._own()
        recorded = self._recorded(record)
        if not exit_reason:
            failed = "recording-failed" if recorded else "start-failed"
            exit_reason = failed if rc else _CLEAN_REASON
        if rc and not error:
            error = "the run log has the reason"
        if record is None:
            fresh = rc != 0 and not recorded
        else:
            fresh = _is_waiting(record)
        if fresh:
            self._write(
                status.write_prestart_failure,
                audio_source=self.audio_source,
                exit_reason=exit_reason,
                last_error=error,
                supervisor_rc=rc,
            )
        elif record is not None and record.running:
            # The recorder ended without a stopped record.
            self._stamp(rc, exit_reason, None)

    def settle_exception(self, exc: BaseException) -> None:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            self.settle(0)
        elif isinstance(exc, runtime.RecorderAlreadyRunningError):
            # The lock was lost after all: only this Start's own note may go.
            if self._own() is not None:
                self.settle(1, error=str(exc))
        elif isinstance(exc, runtime.SttStartCheckError):
            self.settle(1, exit_reason="stt-check-failed", error=str(exc))
        elif isinstance(exc, (runtime.SttPreflightError, ConfigTableError)):
            self.settle(1, error=str(exc))
        elif isinstance(exc, PortAudioMissingError):
            # Fixed text: the import error's own text is a library's.
            self.settle(1, error=PortAudioMissingError.STATUS_TEXT)
        else:
            # The type only: the text of a library's error can quote a URL with
            # a password in it.
            recorded = self._recorded(self._own())
            what = "recording failed" if recorded else "recording did not start"
            self.settle(
                1,
                error=(f"{what} ({type(exc).__name__}); the run log has the reason"),
            )

    def add_verdict(
        self,
        rc: int,
        *,
        exit_reason: str,
        error: str | None = None,
        keep_failure: bool = False,
    ) -> None:
        """What the supervisor knows about the end of its recorder.

        It says more than the recorder's own stopped record, so it goes on top. With
        ``keep_failure``, only on top of a clean end.
        """
        self.wait_is_over()
        record = self._own()
        if record is None:
            self.settle(rc, exit_reason=exit_reason, error=error)
        elif not (keep_failure and _has_failed(record)):
            self._stamp(rc, exit_reason, error)

    def _recorded(self, record: status.StatusRecord | None) -> bool:
        """Whether this Start got as far as its recorder's running record."""
        return runtime.recorder_wrote_status_since(self.floor) or (
            record is not None and bool(record.stt_label)
        )

    def _own(self) -> status.StatusRecord | None:
        """This Start's record (its recorder's too), if the file holds one."""
        # Read back, not remembered: a write can fail, and the recorder writes too.
        record = status.read_status(self._data_dir)
        if (
            record is not None
            and record.pid == os.getpid()
            and record.start_time >= self.floor
        ):
            return record
        return None

    def _stamp(self, rc: int, exit_reason: str, error: str | None) -> None:
        self._write(
            status.stamp_supervisor_failure,
            exit_reason=exit_reason,
            supervisor_rc=rc,
            last_error=error,
            not_before=self.floor,
        )

    def _write(self, write, *args, **fields) -> None:
        # A key or a password can be in any text: pasted into another setting.
        fields = {
            name: runtime._mask_log_text(value) if isinstance(value, str) else value
            for name, value in fields.items()
        }
        try:
            write(self._data_dir, *args, **fields)
        except OSError as exc:
            logger.warning(f"Start: could not write the status file ({exc})")


def _has_failed(record: status.StatusRecord) -> bool:
    return not record.running and record.exit_reason != _CLEAN_REASON


def _is_waiting(record: status.StatusRecord | None) -> bool:
    # Only a record from before a recorder has an empty STT label.
    return record is not None and record.running and not record.stt_label
