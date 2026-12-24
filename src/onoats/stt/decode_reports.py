"""Report the outcome of each decode, for STT services that work per segment.

A leaf module (pipecat frames and ``onoats.stt.connection_events`` only), shared
by the Whisper services and the segmented Deepgram service without either
importing the other's packages.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable

from pipecat.frames.frames import ErrorFrame, Frame

from onoats.stt.connection_events import SttConnectionEvent, SttConnectionState


class ReportsDecodes:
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
        error: ErrorFrame | None = None
        try:
            async for frame in super().run_stt(audio):
                if isinstance(frame, ErrorFrame):
                    error = frame
                yield frame
        except Exception:
            # CPU Whisper raises; pipecat's segment task logs it and goes on.
            self._report(self._failure_event(None))
            raise
        # A cancelled decode gets here through neither path: it says nothing.
        self._report(
            SttConnectionEvent(SttConnectionState.READY)
            if error is None
            else self._failure_event(error)
        )

    def _failure_event(self, error: ErrorFrame | None) -> SttConnectionEvent:
        """The event for a failed decode; ``error`` is None if the decode raised."""
        return SttConnectionEvent(SttConnectionState.FAILED)

    def _report(self, event: SttConnectionEvent) -> None:
        self._reported = True
        if self._on_connection_event is not None:
            self._on_connection_event(event)
