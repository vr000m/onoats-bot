"""The recorder's MLX Whisper service: one decode at a time, none after a give-up.

The recorder builds two Whisper services (mic and system audio), and pipecat runs
each decode as ``asyncio.to_thread(mlx_whisper.transcribe, ...)``. Two decodes at
once are not safe: when both threads made the first call, which also loads the
shared model, the process crashed in MLX or every later line of the session came
back as the same wrong text. So one lock covers every decode in the process.

The lock is taken inside the worker thread, not around ``run_stt``: cancelling
``run_stt`` does not stop its thread, so an asyncio lock would be released while
that decode is still running.

A decode waiting for the lock is dropped, with a WARNING, once nobody wants its
text. Otherwise it would start during a shutdown and hold it up. The recorder
stops wanting it in two ways, and neither implies the other:

- ``run_stt`` is cancelled: a CancelFrame with no EndFrame ahead of it (a fatal
  error), or a task the event loop cancels at exit. This ends that one call.
- ``abandon_waiting_decodes``: ``stop_pipeline_for_shutdown`` gives up on the
  drain. pipecat holds the CancelFrame back until the EndFrame is through, so
  ``run_stt`` stays alive and would go on to decode every queued segment. This
  ends the service, which belongs to one recording and is not used again.

A decode that has started always runs to its end; Python cannot stop it.

A leaf: no ``onoats`` imports. Import it only where MLX is available.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Callable

from loguru import logger
from pipecat.services.whisper.stt import WhisperSTTServiceMLX

_LOCK = threading.Lock()
# Whether the calling run_stt still wants its text. asyncio.to_thread copies the
# context, which makes this the only thing pipecat's worker thread gets from us.
_WANTED: contextvars.ContextVar[Callable[[], bool]] = contextvars.ContextVar(
    "onoats_mlx_whisper_wanted", default=lambda: True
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
        wanted = _WANTED.get()
        with _LOCK:
            if wanted():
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
        self._abandoned = False

    def abandon_waiting_decodes(self) -> None:
        """Start no further decode, queued segments included. Not reversible."""
        self._abandoned = True

    async def run_stt(self, audio: bytes):
        cancelled = False

        def wanted() -> bool:
            return not (cancelled or self._abandoned)

        frames = super().run_stt(audio)
        while True:
            # Not held across the yield: a caller may close this generator from
            # another context, where the token cannot be reset.
            token = _WANTED.set(wanted)
            try:
                frame = await anext(frames)
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                _WANTED.reset(token)
            yield frame
