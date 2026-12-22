"""One MLX Whisper call at a time in this process.

The recorder builds two ``WhisperSTTServiceMLX`` (mic and system audio), and
pipecat runs each decode as ``asyncio.to_thread(mlx_whisper.transcribe, ...)``.
Two decodes at once are not safe: when both threads made the first call, which
also loads the shared model, the process crashed in MLX or every later line of
the session came back as the same wrong text.

The lock is taken inside the worker thread, not around ``run_stt``: cancelling
``run_stt`` does not stop its thread, so an asyncio lock would be released while
that decode is still running.

For the same reason a cancelled decode that is still waiting for the lock would
start once the running one ends, for a result nobody reads, and keep a shutdown
waiting. ``abandon_on_cancel`` tells the waiting thread that its caller is gone;
a decode that has started always runs to its end.

A leaf: no ``onoats`` imports, and ``mlx_whisper`` is imported only when called.
"""

from __future__ import annotations

import contextvars
import functools
import threading

_LOCK = threading.Lock()
# Set per ``run_stt`` call; ``asyncio.to_thread`` copies it into the worker thread.
_CALLER_GONE: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "onoats_mlx_whisper_caller_gone", default=None
)
_MARK = "_onoats_serialized"


def serialize_mlx_whisper() -> None:
    """Make ``mlx_whisper.transcribe`` run one call at a time. Safe to repeat.

    pipecat looks the function up on the module at each decode, so replacing the
    attribute covers every service in the process.
    """
    import mlx_whisper

    transcribe = mlx_whisper.transcribe
    if getattr(transcribe, _MARK, False):
        return

    @functools.wraps(transcribe)
    def serialized(*args, **kwargs):
        caller_gone = _CALLER_GONE.get()
        with _LOCK:
            if caller_gone is not None and caller_gone.is_set():
                raise RuntimeError("MLX Whisper decode dropped: run_stt was cancelled")
            return transcribe(*args, **kwargs)

    setattr(serialized, _MARK, True)
    mlx_whisper.transcribe = serialized


def abandon_on_cancel(run_stt):
    """Wrap one service's ``run_stt`` so cancelling it drops its waiting decode."""

    @functools.wraps(run_stt)
    async def wrapped(audio):
        caller_gone = threading.Event()
        _CALLER_GONE.set(caller_gone)
        try:
            async for frame in run_stt(audio):
                yield frame
        finally:
            caller_gone.set()

    return wrapped
