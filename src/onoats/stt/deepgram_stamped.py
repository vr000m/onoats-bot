"""Segmented Deepgram for the diarized arm: one request per VAD segment.

Speaker labels need each transcript matched to its VAD span, which the streaming
service cannot do. pipecat's pre-recorded service hands segments to the decode in
VAD-stop order, so :class:`SegmentSpanMixin` can stamp them.

It imports pipecat's Deepgram service, so import it only when Deepgram is the
chosen service and diarization is on.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import urllib.request
from urllib.parse import urlsplit

import aiohttp
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame, ErrorFrame
from pipecat.services.deepgram.stt import DeepgramSegmentedSTTService
from pipecat.utils.errors import ErrorCategory, classify_http_exception
from yarl import URL

from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)
from onoats.stt.decode_reports import ReportsDecodes
from onoats.stt.deepgram_models import UnsupportedPipecatError
from onoats.stt.segment_spans import SegmentSpanMixin

# An override of this private method holds the time limits and keeps the proxy
# password out of errors. If pipecat stopped calling it, both would silently go.
if not (
    hasattr(DeepgramSegmentedSTTService, "_transcribe")
    and "_transcribe"
    in inspect.unwrap(DeepgramSegmentedSTTService.run_stt).__code__.co_names
):
    raise UnsupportedPipecatError(
        "the installed pipecat-ai does not send Deepgram requests through "
        "DeepgramSegmentedSTTService._transcribe, so onoats cannot limit them"
    )

API_URL = "https://api.deepgram.com"

# The time limit for one segment's request, pipecat's one re-send included. A
# 6-minute segment (11.5 MB) fits on an uplink of about 1 Mbit/s.
REQUEST_TIMEOUT_BASE_SEC = 10.0
REQUEST_TIMEOUT_PER_AUDIO_SEC = 0.25


class _OnlySocksProxy(ConnectionError):
    """No proxy but a SOCKS one is set, so the request must not be sent."""


class _InvalidProxy(ConnectionError):
    """The proxy that is set has no usable address, so the request must not be sent."""


def _env_proxy(url: str) -> str | None:
    """The proxy the environment, or macOS, sets for ``url``, or None.

    The order is that of the live stream's lookup (``websockets``' ``get_proxy``),
    with two differences. aiohttp cannot use a SOCKS proxy, so an HTTP one goes
    before it. ``all_proxy`` comes last, because these requests must never bypass a
    proxy that is set for them. ``http_proxy`` is not: it is for ``http://`` addresses.

    The one rule for a usable proxy, for the check before recording and for every
    request: ``http://`` or ``https://`` with a host name. aiohttp has no such rule.
    It takes ``http://`` for no proxy, and sends the password unencrypted to a proxy
    whose scheme it does not know. Raises :class:`_InvalidProxy` if the first proxy
    that is not SOCKS breaks the rule, without a look at the next one, and
    :class:`_OnlySocksProxy` if only SOCKS is set.
    """
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    # Both forms: an entry in no_proxy can name a port, and the exceptions set in
    # macOS are compared with the whole string.
    hosts = (f"{parts.hostname}", f"{parts.hostname}:{port}")
    if any(urllib.request.proxy_bypass(host) for host in hosts):
        return None
    proxies = urllib.request.getproxies()
    socks = False
    for key in ("wss", "socks", parts.scheme, "all"):
        if key not in proxies:
            continue
        proxy = proxies[key]
        # macOS gives its SOCKS proxy as an http:// address.
        if key == "socks" or re.match(r"socks\w*://", proxy, re.I):
            socks = True
            continue
        try:
            # aiohttp's parser: urlsplit reads some addresses differently.
            parsed = URL(proxy)
            usable = parsed.scheme in ("http", "https") and bool(parsed.host)
        except ValueError:
            usable = False
        if usable:
            return proxy
        # Not in the except: yarl's error can quote a part of the password.
        raise _InvalidProxy(
            "the audio was not sent, because the proxy that is set is not an http:// "
            "or https:// address with a host name"
        )
    if socks:
        raise _OnlySocksProxy(
            "the audio was not sent, because the only proxy set is a SOCKS proxy, "
            "which diarization with Deepgram does not support"
        )
    return None


def _proxy_failure(exc: Exception) -> str | None:
    """Fixed text for a request through a proxy that failed on the way, else None.

    None if Deepgram answered it or it ran out of time. Any other error can hold the
    proxy's URL, with the password spelled in a way the log mask does not know. With
    a proxy's HTTP status, pipecat would take a 403 for a refused key and drop every
    later segment.
    """
    if isinstance(exc, aiohttp.ClientHttpProxyError):
        return f"the HTTP proxy refused the connection (HTTP {exc.status})"
    if isinstance(exc, aiohttp.ClientResponseError):
        # CONNECT: the proxy's own answer, and not an HTTP one.
        answered = exc.request_info.method != "CONNECT"
    else:
        answered = isinstance(exc, TimeoutError)
    if answered:
        return None
    return f"the request through the HTTP proxy failed ({type(exc).__name__})"


def _without_request(exc: Exception) -> Exception:
    """``exc`` for the error frame, without the request it came from.

    aiohttp's error for an HTTP status holds the request's headers, API key included,
    and so do the frames of its traceback. pipecat's re-send chains the first error
    to the second.

    The message stays, and it is Deepgram's own text. If that repeats the key, only
    the log mask takes it out.
    """
    if isinstance(exc, aiohttp.ClientResponseError):
        return aiohttp.ClientResponseError(
            exc.request_info._replace(headers={}),
            (),
            status=exc.status,
            message=exc.message,
        )
    exc.__cause__ = exc.__context__ = None
    return exc.with_traceback(None)


class _CutOffByStop(TimeoutError):
    """The Stop limit ended this segment's request, or kept it from being sent.

    It says nothing about Deepgram, so it is not reported.
    """


class _EnvProxySession:
    """What pipecat uses of a ``ClientSession``, with the proxy looked up here.

    Not aiohttp's ``trust_env``. That also reads ``~/.netrc``, and an entry there
    for the host, or a ``default`` one, fails every request, because the request
    has its own ``Authorization`` header. It also ignores an ``https://`` proxy and
    sends the audio directly.

    Every request goes through :meth:`request`. There is no other way to the
    session, so that a method pipecat starts to use fails instead of bypassing the
    proxy.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        #: Whether the last request was given a proxy.
        self.proxied = False

    def request(self, method: str, url: str, **kwargs):
        self.proxied = False
        # Looked up each time: the network can change during a recording.
        proxy = _env_proxy(url)
        self.proxied = proxy is not None
        # A 307 or 308 would send the audio on to whatever host it names.
        kwargs.update(proxy=proxy, allow_redirects=False)
        return self._session.request(method, url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)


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
        # No total timeout: each segment has its own limit.
        # A new connection for each: Deepgram closes one after 5 s idle, about the
        # length of a sentence, and a request sent as it closes can hang to its limit.
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(force_close=True),
            timeout=aiohttp.ClientTimeout(total=None),
        )
        self._proxy_session = _EnvProxySession(session)
        kwargs.setdefault("base_url", API_URL)
        super().__init__(aiohttp_session=self._proxy_session, **kwargs)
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
                raise self._cut_off_by_stop()
            deadline = min(deadline, self._stop_deadline)
        # Stays set through a cancellation, so that the segment is counted.
        self._in_flight = True
        try:
            async with asyncio.timeout_at(deadline) as self._request:
                result = await super()._transcribe(audio)
        except Exception as exc:
            error = self._error_to_raise(exc, own_deadline)
        else:
            error = None
        finally:
            self._request = None
        self._in_flight = False
        if error is None:
            return result
        # Not in the except, where Python would chain the original error to it.
        try:
            raise error
        finally:
            # Or the error and this frame, with its audio, keep each other alive.
            del error

    def _error_to_raise(self, exc: Exception, own_deadline: float) -> Exception:
        if (
            self._request.expired()
            and self._stop_deadline is not None
            and self._stop_deadline <= own_deadline
        ):
            return self._cut_off_by_stop()
        failure = _proxy_failure(exc) if self._proxy_session.proxied else None
        if failure is not None:
            return ConnectionError(failure)
        return _without_request(exc)

    def _cut_off_by_stop(self) -> _CutOffByStop:
        self._cut_off += 1
        return _CutOffByStop()

    def _failure_event(self, error: ErrorFrame | None) -> SttConnectionEvent | None:
        if error is not None and error.exception is not None:
            if isinstance(error.exception, _CutOffByStop):
                return None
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
        dropped = self._drop_pending_spans() + self._in_flight + self._cut_off
        self._in_flight = False
        self._cut_off = 0
        if dropped:
            logger.warning(f"{self}: {dropped} segment(s) were not transcribed")

    def _end_requests_within(self, seconds: float) -> None:
        deadline = asyncio.get_running_loop().time() + seconds
        # A second stop must not extend the first one's time.
        if self._stop_deadline is None or deadline < self._stop_deadline:
            self._stop_deadline = deadline
        request = self._request
        if request is not None and not request.expired():
            request.reschedule(min(request.when(), self._stop_deadline))

    def end_requests_now(self) -> None:
        """For a force exit: end the request in flight and send no queued segment.

        They count as cut off by Stop. The pipeline then ends in its normal order, so
        the lines that Deepgram already answered are still written.
        """
        self._end_requests_within(0)

    async def stop(self, frame: EndFrame):
        self._end_requests_within(self._stop_drain_sec)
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
