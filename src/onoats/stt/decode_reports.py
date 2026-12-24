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
            self._report_failure(None)
            raise
        # A cancelled decode gets here through neither path: it says nothing.
        if error is None:
            self._report(SttConnectionEvent(SttConnectionState.READY))
        else:
            self._report_failure(error)

    def _report_failure(self, error: ErrorFrame | None) -> None:
        event = self._failure_event(error)
        if event is not None:
            self._report(event)

    def _failure_event(self, error: ErrorFrame | None) -> SttConnectionEvent | None:
        """The event for a failed decode, or None to report nothing.

        ``error`` is None if the decode raised.
        """
        return SttConnectionEvent(SttConnectionState.FAILED)

    def _report(self, event: SttConnectionEvent) -> None:
        self._reported = True
        if self._on_connection_event is not None:
            self._on_connection_event(event)
