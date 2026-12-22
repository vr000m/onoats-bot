"""One MLX Whisper call at a time in this process.

The recorder builds two ``WhisperSTTServiceMLX`` (mic and system audio), and
pipecat runs each decode as ``asyncio.to_thread(mlx_whisper.transcribe, ...)``.
Two decodes at once are not safe: when both threads made the first call, which
also loads the shared model, the process crashed in MLX or every later line of
the session came back as the same wrong text.

The lock is taken inside the worker thread, not around ``run_stt``: cancelling
``run_stt`` does not stop its thread, so an asyncio lock would be released while
that decode is still running.

A leaf: no ``onoats`` imports, and ``mlx_whisper`` is imported only when called.
"""

from __future__ import annotations

import functools
import threading

_LOCK = threading.Lock()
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
        with _LOCK:
            return transcribe(*args, **kwargs)

    setattr(serialized, _MARK, True)
    mlx_whisper.transcribe = serialized
