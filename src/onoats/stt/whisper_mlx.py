"""The recorder's MLX Whisper service: one decode at a time, none after a give-up.

The recorder builds two Whisper services (mic and system audio), and pipecat runs
each decode as ``asyncio.to_thread(mlx_whisper.transcribe, ...)``. Two decodes at
once are not safe: when both threads made the first call, which also loads the
shared model, the process crashed in MLX or every later line of the session came
back as the same wrong text. So one lock covers every decode in the process.

The lock is taken inside the worker thread, not around ``run_stt``: cancelling
``run_stt`` does not stop its thread, so an asyncio lock would be released while
that decode is still running.

Once the session has given up, a decode that has not started is dropped with a
WARNING; it would hold up the exit for text nobody reads. The recorder's task says
when, through ``abandon_waiting_decodes`` (see ``onoats.recorder_task``). That ends
the service, which belongs to one recording and is not used again.

Python cannot stop a decode that has started. It runs to its end, unless the
recorder runs out of time to exit and ends the process, which can also cut off the
WARNING for a dropped one.

A leaf: no ``onoats`` imports. Import it only where MLX is available.
"""

from __future__ import annotations

import contextvars
import functools
import threading

from loguru import logger
from pipecat.services.whisper.stt import WhisperSTTServiceMLX

_LOCK = threading.Lock()
# The service a decode is for. asyncio.to_thread copies the context, which makes
# this the only thing pipecat's worker thread gets from us.
_SERVICE: contextvars.ContextVar[SerialWhisperSTTServiceMLX | None] = (
    contextvars.ContextVar("onoats_mlx_whisper_service", default=None)
)
_MARK = "_onoats_serialized"


def _serialize_transcribe() -> None:
    """Put the lock around ``mlx_whisper.transcribe``, once per process.

    pipecat looks the function up on the module at each decode, so replacing the
    attribute covers every service.
    """
    import mlx_whisper

    transcribe = mlx_whisper.transcribe
    if getattr(transcribe, _MARK, False):
        return

    @functools.wraps(transcribe)
    def serialized(*args, **kwargs):
        service = _SERVICE.get()
        with _LOCK:
            if service is None or not service.abandoned:
                return transcribe(*args, **kwargs)
        logger.warning(
            "STT: dropped a segment still waiting for MLX Whisper because the "
            "recorder stopped before its turn; it is missing from the transcript"
        )
        # An exception would reach pipecat as a transcription error.
        return {"text": "", "segments": [], "language": None}

    setattr(serialized, _MARK, True)
    mlx_whisper.transcribe = serialized


class SerialWhisperSTTServiceMLX(WhisperSTTServiceMLX):
    """``WhisperSTTServiceMLX`` that is safe next to another one in the process."""

    def __init__(self, **kwargs):
        _serialize_transcribe()
        super().__init__(**kwargs)
        self.abandoned = False

    def abandon_waiting_decodes(self) -> None:
        """Start no further decode, queued segments included. Not reversible."""
        self.abandoned = True

    async def run_stt(self, audio: bytes):
        frames = super().run_stt(audio)
        while True:
            # Not held across the yield: a caller may close this generator from
            # another context, where the token cannot be reset.
            token = _SERVICE.set(self)
            try:
                frame = await anext(frames)
            except StopAsyncIteration:
                return
            finally:
                _SERVICE.reset(token)
            yield frame
