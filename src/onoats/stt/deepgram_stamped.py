"""Segmented Deepgram for the diarized arm: one request per VAD segment.

Speaker labels need each transcript matched to its VAD span, which the streaming
service cannot do. pipecat's pre-recorded service hands segments to the decode in
VAD-stop order, so :class:`SegmentSpanMixin` can stamp them.

It imports pipecat's Deepgram service, so import it only when Deepgram is the
chosen service and diarization is on.
"""

from __future__ import annotations

import asyncio

import aiohttp
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame, ErrorFrame
from pipecat.services.deepgram.stt import DeepgramSegmentedSTTService
from pipecat.utils.errors import ErrorCategory, classify_http_exception

from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)
from onoats.stt.decode_reports import ReportsDecodes
from onoats.stt.segment_spans import SegmentSpanMixin

# The time limit for one segment's request, pipecat's one re-send included. A
# 6-minute segment (11.5 MB) fits on an uplink of about 1 Mbit/s.
REQUEST_TIMEOUT_BASE_SEC = 10.0
REQUEST_TIMEOUT_PER_AUDIO_SEC = 0.25


class RecorderDeepgramSegmentedSTTService(
    SegmentSpanMixin, ReportsDecodes, DeepgramSegmentedSTTService
):
    """``DeepgramSegmentedSTTService`` that stamps spans and reports each request.

    It owns its HTTP session, and closes it only after a stop has drained the
    queued segments. ``stop_drain_sec`` is the time all requests together get once
    :meth:`stop` is entered; the recorder's own drain limit cannot bound them,
    because its cancel waits behind the unfinished stop.
    """

    def __init__(self, *, stop_drain_sec: float = 8.0, **kwargs):
        # trust_env: use the proxy in https_proxy, as the streaming connection does.
        # (That one also reads wss_proxy, which has no meaning for these requests.)
        # No total timeout: each segment has its own limit.
        # A new connection for each: Deepgram closes one after 5 s idle, about the
        # length of a sentence, and a request sent as it closes can hang to its limit.
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(force_close=True),
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=None),
        )
        super().__init__(aiohttp_session=session, **kwargs)
        self._http_session = session
        self._stop_drain_sec = stop_drain_sec
        self._stop_deadline: float | None = None
        self._request: asyncio.Timeout | None = None
        self._in_flight = False
        self._cut_off = 0

    async def _transcribe(self, audio: bytes) -> dict:
        seconds = len(audio) / (2 * (self.segment_sample_rate or 16000))
        limit = REQUEST_TIMEOUT_BASE_SEC + REQUEST_TIMEOUT_PER_AUDIO_SEC * seconds
        loop = asyncio.get_running_loop()
        now = loop.time()
        own_deadline = now + limit
        deadline = own_deadline
        if self._stop_deadline is not None:
            if now >= self._stop_deadline:
                self._cut_off += 1
                raise TimeoutError
            deadline = min(deadline, self._stop_deadline)
        # Stays set through a cancellation, so that the segment is counted.
        self._in_flight = True
        try:
            async with asyncio.timeout_at(deadline) as self._request:
                result = await super()._transcribe(audio)
        except Exception as exc:
            self._in_flight = False
            if (
                self._request.expired()
                and self._stop_deadline is not None
                and self._stop_deadline <= own_deadline
            ):
                self._cut_off += 1
            if isinstance(exc, aiohttp.ClientHttpProxyError):
                # Not Deepgram's answer. With its status, pipecat would take a
                # 403 for a refused key and drop every later segment.
                raise ConnectionError(
                    f"the HTTP proxy refused the connection (HTTP {exc.status})"
                ) from None
            raise
        finally:
            self._request = None
        self._in_flight = False
        return result

    def _failure_event(self, error: ErrorFrame | None) -> SttConnectionEvent:
        if error is not None and error.exception is not None:
            category = classify_http_exception(error.exception)
            if category is ErrorCategory.QUOTA:
                return SttConnectionEvent(
                    SttConnectionState.RECOVERING,
                    reason=SttConnectionReason.NO_CREDIT,
                )
            if category.is_permanent:
                return SttConnectionEvent(SttConnectionState.FAILED)
        return SttConnectionEvent(SttConnectionState.RECOVERING)

    def _report(self, event: SttConnectionEvent) -> None:
        # A segment queued before the service became unusable must not replace or
        # clear the failed warning.
        if self.is_usable or event.state is SttConnectionState.FAILED:
            super()._report(event)

    def _log_dropped(self) -> None:
        dropped = len(self._span_queue) + self._in_flight + self._cut_off
        self._span_queue.clear()
        self._in_flight = False
        self._cut_off = 0
        if dropped:
            logger.warning(f"{self}: {dropped} segment(s) were not transcribed")

    async def stop(self, frame: EndFrame):
        # A second stop must not extend the first one's time.
        if self._stop_deadline is None:
            now = asyncio.get_running_loop().time()
            self._stop_deadline = now + self._stop_drain_sec
            request = self._request
            if request is not None and not request.expired():
                request.reschedule(min(request.when(), self._stop_deadline))
        try:
            await super().stop(frame)
        finally:
            self._log_dropped()
            await self._http_session.close()

    async def cancel(self, frame: CancelFrame):
        self._log_dropped()
        try:
            await super().cancel(frame)
        finally:
            await self._http_session.close()

    async def cleanup(self):
        self._log_dropped()
        try:
            await super().cleanup()
        finally:
            await self._http_session.close()
