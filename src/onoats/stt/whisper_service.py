"""Whisper for a recorder: say when a line could not be transcribed.

pipecat's Whisper services turn a failed decode into an error frame and go on to
the next segment, so without this a model that stopped working showed only in the
run log. Each decode is independent: a failure is reported as failed, and the next
decode that works as ready. CPU Whisper loads its model when it is built. MLX Whisper
would load on the first spoken line, so here it loads when the session starts.

It imports pipecat's Whisper services, so import it only when Whisper is the
chosen service.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable

import numpy as np
from loguru import logger
from pipecat.frames.frames import ErrorFrame, Frame, StartFrame
from pipecat.services.whisper.stt import WhisperSTTService, WhisperSTTServiceMLX

from onoats._event_loop import run_in_own_thread
from onoats._redact import safe_exc_text
from onoats.stt.connection_events import SttConnectionEvent, SttConnectionState
from onoats.stt.segment_spans import SegmentSpanMixin


class _ReportsDecodes:
    """Mixin: ``on_connection_event`` gets the outcome of each decode."""

    def __init__(
        self,
        *,
        on_connection_event: Callable[[SttConnectionEvent], None] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._on_connection_event = on_connection_event
        self._reported = False

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        failed = False
        try:
            async for frame in super().run_stt(audio):
                failed = failed or isinstance(frame, ErrorFrame)
                yield frame
        except Exception:
            # CPU Whisper raises; pipecat's segment task logs it and goes on.
            self._report(SttConnectionState.FAILED)
            raise
        # A cancelled decode gets here through neither path: it says nothing.
        self._report(SttConnectionState.FAILED if failed else SttConnectionState.READY)

    def _report(self, state: SttConnectionState) -> None:
        self._reported = True
        if self._on_connection_event is not None:
            self._on_connection_event(SttConnectionEvent(state))


class RecorderWhisperSTTServiceMLX(
    SegmentSpanMixin, _ReportsDecodes, WhisperSTTServiceMLX
):
    """MLX Whisper that loads its model at the start and reports each decode.

    With ``stamp_segment_samples`` each transcript carries its VAD span.
    """

    _load_task: asyncio.Task | None = None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        self._load_task = self.create_task(self._load_model(), "load_model")

    async def cleanup(self):
        if self._load_task is not None:
            await self.cancel_task(self._load_task)
            self._load_task = None
        await super().cleanup()

    async def _load_model(self) -> None:
        """Decode half a second of silence; mlx_whisper keeps the model it loads."""
        import mlx_whisper

        try:
            # Not asyncio.to_thread: a Stop during a load must not read as a
            # failed exit (see run_in_own_thread).
            await run_in_own_thread(
                mlx_whisper.transcribe,
                np.zeros(8000, dtype=np.float32),
                path_or_hf_repo=self._settings.model,
                temperature=0.0,
                language="en",
            )
        except Exception as exc:
            logger.error(
                f"{self}: the Whisper model did not load: {safe_exc_text(exc)}"
            )
            state = SttConnectionState.FAILED
        else:
            state = SttConnectionState.READY
        # A spoken line can be decoded first, and its outcome is the newer one.
        if not self._reported:
            self._report(state)


class RecorderWhisperSTTService(_ReportsDecodes, WhisperSTTService):
    """CPU Whisper that reports each decode."""
