"""Stamped, one-request-per-segment Deepgram for the them channel.

pipecat's real segmented service talks to an aiohttp server on 127.0.0.1. Each
segment's speech has its own sample value, so a request can be matched to the
span its transcript carries.
"""

from __future__ import annotations

import array
import asyncio
import functools
import importlib.util
import inspect
import io
import itertools
import os
import re
import socket
import subprocess
import sys
import time
import traceback
import types
import wave
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.services.deepgram.stt import DeepgramSegmentedSTTService
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.tests.utils import SleepFrame, run_test

from onoats import runtime, status
from onoats.config import OnoatsConfig
from onoats.stt import whisper_mlx
from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)
from onoats.stt.diarization_timeline import segmented_stt_orders_spans
from onoats.stt.segment_spans import (
    SEGMENT_END_ATTR,
    SEGMENT_START_ATTR,
    SegmentSpanMixin,
)

RATE = 16000
CHUNK = 1600
TRAILING = RATE // 2
_KEY = "dummykey" * 5
_MODULE = "onoats.stt.deepgram_stamped"

_READY = (SttConnectionState.READY, None)
_DOWN = (SttConnectionState.RECOVERING, None)
_NO_CREDIT = (SttConnectionState.RECOVERING, SttConnectionReason.NO_CREDIT)
_FAILED = (SttConnectionState.FAILED, None)


def _cls():
    from onoats.stt.deepgram_stamped import RecorderDeepgramSegmentedSTTService

    return RecorderDeepgramSegmentedSTTService


@pytest.fixture(autouse=True)
def _no_ambient_proxy(monkeypatch):
    for scheme in ("http", "https", "ws", "wss", "socks", "all", "no"):
        name = f"{scheme}_proxy"
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture(autouse=True)
def _restore_log_masking(monkeypatch):
    monkeypatch.setattr(runtime, "_log_secrets", set())
    yield
    logger.configure(patcher=lambda record: None)


@pytest.fixture
def records():
    seen: list[dict] = []
    sink = logger.add(lambda m: seen.append(m.record), level=0)
    yield seen
    logger.remove(sink)


class _Server:
    """Answers each request with the next ``script`` item.

    A string is a transcript (``""`` for no speech), an int an HTTP error,
    ``"hang"`` no answer, ``"drop"`` a closed connection; ``(seconds, item)``
    waits first. ``echo`` goes into every error body.
    """

    def __init__(self, *script):
        self.script = list(script)
        self.requests: list[dict] = []
        self.echo = ""
        self.release = asyncio.Event()

    async def handle(self, request):
        body = await request.read()
        self.requests.append(
            {
                "body": body,
                "query": list(request.query.items()),
                "headers": dict(request.headers),
                "url": str(request.url),
                "peer": request.transport.get_extra_info("peername"),
            }
        )
        item = self.script.pop(0) if self.script else "extra"
        if isinstance(item, tuple):
            await asyncio.sleep(item[0])
            item = item[1]
        if item == "hang":
            await self.release.wait()
            item = 503
        if item == "drop":
            request.transport.close()
            return web.Response()
        if isinstance(item, int):
            return web.json_response(
                {"err_code": "X", "err_msg": f"refused {self.echo}"}, status=item
            )
        alternative = {"transcript": item}
        return web.json_response(
            {"results": {"channels": [{"alternatives": [alternative]}]}}
        )


@asynccontextmanager
async def _serving(server):
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_post("/{tail:.*}", server.handle)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        server.release.set()
        await runner.cleanup()


def _build(url, events, *, stamp=True, **kwargs):
    cls = _cls()
    return cls(
        api_key=_KEY,
        base_url=url,
        settings=cls.Settings(model="nova-3", language="en"),
        on_connection_event=events.append,
        stamp_segment_samples=stamp,
        **kwargs,
    )


def _kinds(events):
    return [(e.state, e.reason) for e in events]


def _audio(value=0) -> InputAudioRawFrame:
    return InputAudioRawFrame(
        audio=array.array("h", [value] * CHUNK).tobytes(),
        sample_rate=RATE,
        num_channels=1,
    )


def _segments(count, *, gap=None):
    """``count`` segments, segment n being n+1 chunks of the value n+1."""
    frames: list = []
    spans: list[tuple[int, int]] = []
    chunks = 0
    for n in range(count):
        frames.append(_audio())
        chunks += 1
        frames.append(VADUserStartedSpeakingFrame(start_secs=0.0, timestamp=0.0))
        start = chunks * CHUNK
        frames.extend(_audio(n + 1) for _ in range(n + 1))
        chunks += n + 1
        frames.append(VADUserStoppedSpeakingFrame(stop_secs=0.0, timestamp=0.0))
        spans.append((start, chunks * CHUNK))
        if gap is not None:
            frames.append(SleepFrame(gap))
    return frames, spans


def _samples(body: bytes) -> array.array:
    with wave.open(io.BytesIO(body)) as wav:
        return array.array("h", wav.readframes(wav.getnframes()))


def _span(frame) -> tuple:
    return (
        getattr(frame, SEGMENT_START_ATTR, None),
        getattr(frame, SEGMENT_END_ATTR, None),
    )


async def _run(service, frames):
    try:
        from pipecat.utils.prewarm import warm_deferred_imports
    except ImportError:
        pass
    else:
        warm_deferred_imports()
    down, up = await asyncio.wait_for(
        run_test(service, frames_to_send=frames, send_end_frame=True), 30
    )
    return (
        [f for f in down if isinstance(f, TranscriptionFrame)],
        [f for f in up if isinstance(f, ErrorFrame)],
    )


async def _until(condition, what):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def _session_of(service):
    return service._http_session


# --- the class --------------------------------------------------------------


def test_the_class_stamps_reports_and_passes_the_order_check():
    from onoats.stt.decode_reports import ReportsDecodes

    cls = _cls()
    assert cls.__bases__ == (
        SegmentSpanMixin,
        ReportsDecodes,
        DeepgramSegmentedSTTService,
    )
    assert segmented_stt_orders_spans(cls)


async def _transcribe(audio):  # pragma: no cover - never run
    return {}


class _HookCalled(SegmentedSTTService):
    async def _transcribe(self, audio):  # pragma: no cover - never run
        return {}

    async def run_stt(self, audio):  # pragma: no cover - never run
        yield await self._transcribe(audio)


class _HookCalledUnderADecorator(_HookCalled):
    @functools.wraps(_HookCalled.run_stt)
    def run_stt(self, audio):  # pragma: no cover - never run
        return _HookCalled.run_stt(self, audio)


class _HookRenamed(SegmentedSTTService):
    async def _send(self, audio):  # pragma: no cover - never run
        return {}

    async def run_stt(self, audio):  # pragma: no cover - never run
        yield await self._send(audio)


class _HookLeftUncalled(_HookRenamed):
    async def _transcribe(self, audio):  # pragma: no cover - never run
        return {}


class _HookNowAFunction(SegmentedSTTService):
    async def run_stt(self, audio):  # pragma: no cover - never run
        yield await _transcribe(audio)


@pytest.mark.parametrize(
    ("parent", "accepted"),
    [
        (DeepgramSegmentedSTTService, True),
        (_HookCalled, True),
        (_HookCalledUnderADecorator, True),
        (_HookRenamed, False),
        (_HookLeftUncalled, False),
        (_HookNowAFunction, False),
    ],
)
def test_a_pipecat_that_does_not_call_the_overridden_hook_is_refused(
    monkeypatch, parent, accepted
):
    """The time limits and the proxy-error text live in that override."""
    from onoats.stt.deepgram_models import UnsupportedPipecatError

    monkeypatch.setattr(
        "pipecat.services.deepgram.stt.DeepgramSegmentedSTTService", parent
    )
    # A second copy, so that the real module stays as the other tests know it.
    spec = importlib.util.spec_from_file_location(
        "stamped_under_test", importlib.util.find_spec(_MODULE).origin
    )
    module = importlib.util.module_from_spec(spec)
    if accepted:
        spec.loader.exec_module(module)
        assert module.RecorderDeepgramSegmentedSTTService.__bases__[-1] is parent
    else:
        with pytest.raises(UnsupportedPipecatError, match="_transcribe"):
            spec.loader.exec_module(module)


def test_the_preflight_says_that_onoats_does_not_support_this_pipecat(monkeypatch):
    monkeypatch.setattr(
        "pipecat.services.deepgram.stt.DeepgramSegmentedSTTService", _HookRenamed
    )
    monkeypatch.delitem(sys.modules, _MODULE, raising=False)
    monkeypatch.delenv("STT_SERVICE", raising=False)
    for name in ("_diarization_extra_installed", "_diarization_weights_cached"):
        monkeypatch.setattr(runtime, name, lambda *a: pytest.fail("not refused first"))
    cfg = OnoatsConfig(raw={"stt": {"service": "deepgram", "diarization": True}})

    with pytest.raises(runtime.DiarizationPreflightError) as ei:
        asyncio.run(runtime._preflight_diarization(cfg))

    message = str(ei.value)
    assert "STT_SERVICE=deepgram" in message
    assert "pipecat-ai" in message and "_transcribe" in message
    assert "Upgrade onoats" in message
    # That would bring the same pipecat back.
    assert "reinstall" not in message and "Install onoats again" not in message


def test_the_time_limit_constants():
    from onoats.stt import deepgram_stamped

    assert deepgram_stamped.REQUEST_TIMEOUT_BASE_SEC == 10.0
    assert deepgram_stamped.REQUEST_TIMEOUT_PER_AUDIO_SEC == 0.25


def test_the_session_reads_no_netrc_and_has_no_total_limit():
    async def _main():
        service = _build("http://127.0.0.1:1", [])
        session = _session_of(service)
        try:
            assert session.trust_env is False
            assert session.timeout.total is None
            assert not session.closed
            assert service._stamp_segment_samples is True
        finally:
            await service.cleanup()

    asyncio.run(_main())


# --- spans ------------------------------------------------------------------


@pytest.mark.parametrize("stamp", [True, False])
def test_each_transcript_carries_the_span_of_the_audio_it_was_made_from(stamp):
    server = _Server("one", "", 500, "four")
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events, stamp=stamp)
            frames, spans = _segments(4, gap=0.3)
            out, errors = await _run(service, frames)
            return service, spans, out, errors

    service, spans, out, errors = asyncio.run(_main())

    assert [f.text for f in out] == ["one", "four"]
    expected = [spans[0], spans[3]] if stamp else [(None, None)] * 2
    assert [_span(f) for f in out] == expected
    assert len(errors) == 1
    assert not service._span_queue
    assert len(server.requests) == 4
    for n, (request, (start, end)) in enumerate(zip(server.requests, spans)):
        samples = _samples(request["body"])
        assert max(samples) == n + 1
        assert samples.count(n + 1) == end - start
        assert len(samples) >= end - start + TRAILING
    assert _kinds(events) == [_READY, _READY, _DOWN, _READY]
    assert not any("diarize" in name for r in server.requests for name, _ in r["query"])


def test_a_run_stt_that_raises_consumes_its_span(monkeypatch):
    calls: list[bytes] = []

    async def run_stt(self, audio):
        calls.append(audio)
        if len(calls) == 1:
            raise RuntimeError("scripted failure")
        yield TranscriptionFrame("second", "", "t")

    monkeypatch.setattr(DeepgramSegmentedSTTService, "run_stt", run_stt)

    async def _main():
        service = _build("http://127.0.0.1:1", [])
        frames, spans = _segments(2, gap=0.2)
        out, _ = await _run(service, frames)
        return service, spans, out

    service, spans, out = asyncio.run(_main())

    assert [_span(f) for f in out] == [spans[1]]
    assert not service._span_queue


# --- the three failure cases ------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "kind", "usable"),
    [
        (400, _FAILED, False),
        (401, _FAILED, False),
        (403, _FAILED, False),
        (404, _FAILED, False),
        (422, _FAILED, False),
        (402, _NO_CREDIT, True),
        (429, _DOWN, True),
        (500, _DOWN, True),
        (503, _DOWN, True),
        ("hang", _DOWN, True),
    ],
)
def test_each_failure_is_reported_as_what_pipecat_does_with_it(
    monkeypatch, failure, kind, usable
):
    from onoats.stt import deepgram_stamped

    if failure == "hang":
        monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.2)
        monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.0)
    server = _Server(failure, "next")
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events)
            frames, spans = _segments(2, gap=0.6)
            out, errors = await _run(service, frames)
            return service, spans, out, errors

    service, spans, out, errors = asyncio.run(_main())

    assert bool(service.is_usable) is usable
    assert len(errors) == 1
    assert not service._span_queue
    if usable:
        assert _kinds(events) == [kind, _READY]
        assert [(f.text, _span(f)) for f in out] == [("next", spans[1])]
    else:
        assert _kinds(events) == [kind]
        assert not out
        assert len(server.requests) == 1


def test_a_refused_connection_is_recoverable():
    events: list = []

    async def _main():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        service = _build(f"http://127.0.0.1:{port}", events)
        frames, _ = _segments(2, gap=0.4)
        await _run(service, frames)
        return service

    service = asyncio.run(_main())

    assert _kinds(events) == [_DOWN, _DOWN]
    assert service.is_usable


@pytest.mark.parametrize("refusal", [403, 407])
def test_a_proxy_that_refuses_is_not_deepgrams_refusal(monkeypatch, refusal):
    connects: list[bytes] = []
    events: list = []

    async def _proxy(reader, writer):
        connects.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            f"HTTP/1.1 {refusal} No\r\nContent-Length: 0\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        await writer.drain()
        writer.close()

    async def _main():
        proxy = await asyncio.start_server(_proxy, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
        async with proxy:
            service = _build("https://deepgram.invalid", events)
            frames, _ = _segments(2, gap=0.4)
            await _run(service, frames)
        return service

    service = asyncio.run(_main())

    assert len(connects) == 2
    assert all(c.startswith(b"CONNECT deepgram.invalid:443") for c in connects)
    assert _kinds(events) == [_DOWN, _DOWN]
    assert service.is_usable


@pytest.mark.parametrize("queued", ["late", 500], ids=["answered", "failed"])
def test_a_queued_segment_cannot_replace_the_failed_warning(queued):
    """The second segment is queued while the first is being refused."""
    server = _Server((0.3, 401), queued)
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events)
            frames, _ = _segments(2)
            await _run(service, [*frames, SleepFrame(0.8)])
            return service

    service = asyncio.run(_main())

    assert not service.is_usable
    assert len(server.requests) == 2
    assert _kinds(events) and set(_kinds(events)) == {_FAILED}


def test_an_error_frame_without_an_exception_is_recoverable():
    async def _main():
        service = _build("http://127.0.0.1:1", [])
        try:
            return service._failure_event(ErrorFrame(error="x"))
        finally:
            await service.cleanup()

    event = asyncio.run(_main())

    assert (event.state, event.reason) == _DOWN


# --- the shared reporting mixin ---------------------------------------------


@pytest.mark.parametrize("outcome", ["ok", "error-frame", "raise"])
def test_reports_decodes_lets_a_service_name_its_failure(outcome):
    from onoats.stt.decode_reports import ReportsDecodes

    class _Parent:
        async def run_stt(self, audio):
            if outcome == "raise":
                raise RuntimeError("scripted")
            if outcome == "error-frame":
                yield ErrorFrame(error="scripted")

    seen: list = []

    class _Own(ReportsDecodes, _Parent):
        def _failure_event(self, error):
            seen.append(error)
            return SttConnectionEvent(SttConnectionState.RECOVERING)

    events: list = []

    async def _decode(cls):
        service = cls(on_connection_event=events.append)
        return [f async for f in service.run_stt(b"")]

    class _Silent(_Own):
        def _failure_event(self, error):
            return None

    for cls in (_Own, type("_Plain", (ReportsDecodes, _Parent), {}), _Silent):
        if outcome == "raise":
            with pytest.raises(RuntimeError, match="scripted"):
                asyncio.run(_decode(cls))
        else:
            asyncio.run(_decode(cls))

    if outcome == "ok":
        assert _kinds(events) == [_READY] * 3
        assert not seen
    else:
        assert _kinds(events) == [_DOWN, _FAILED]
        assert [type(e) for e in seen] == [
            type(None) if outcome == "raise" else ErrorFrame
        ]


# --- the time limit ---------------------------------------------------------


def test_a_stuck_request_times_out_and_the_next_keeps_its_own_span(monkeypatch):
    from onoats.stt import deepgram_stamped

    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.3)
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.0)
    server = _Server("hang", "second")
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events)
            # No gap: the second segment waits behind the stuck one.
            frames, spans = _segments(2)
            out, errors = await _run(service, [*frames, SleepFrame(1.0)])
            return service, spans, out, errors

    service, spans, out, errors = asyncio.run(_main())

    assert [(f.text, _span(f)) for f in out] == [("second", spans[1])]
    assert len(errors) == 1
    assert _kinds(events) == [_DOWN, _READY]
    assert not service._span_queue


def test_one_time_limit_covers_the_request_and_its_resend(monkeypatch):
    """Each attempt alone is inside the limit; the two together are not."""
    from onoats.stt import deepgram_stamped

    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.6)
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.0)
    server = _Server((0.4, "drop"), (0.4, "too late"))
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events)
            frames, _ = _segments(1)
            return await _run(service, [*frames, SleepFrame(1.2)])

    out, errors = asyncio.run(_main())

    assert len(server.requests) == 2
    assert not out
    assert len(errors) == 1
    assert _kinds(events) == [_DOWN]


@pytest.mark.parametrize(("per_audio", "transcribed"), [(0.0, False), (5.0, True)])
def test_the_time_limit_grows_with_the_segments_length(
    monkeypatch, per_audio, transcribed
):
    from onoats.stt import deepgram_stamped

    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.1)
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", per_audio)
    server = _Server((0.5, "slow"))

    async def _main():
        async with _serving(server) as url:
            service = _build(url, [])
            frames, _ = _segments(1)
            return await _run(service, [*frames, SleepFrame(1.0)])

    out, _ = asyncio.run(_main())

    assert [f.text for f in out] == (["slow"] if transcribed else [])


def test_a_longer_segment_gets_a_longer_limit(monkeypatch):
    from onoats.stt import deepgram_stamped

    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.1)
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.5)
    server = _Server((0.9, "short"), (0.9, "long"))

    def segment(chunks):
        return [
            _audio(),
            VADUserStartedSpeakingFrame(start_secs=0.0, timestamp=0.0),
            *(_audio(1) for _ in range(chunks)),
            VADUserStoppedSpeakingFrame(stop_secs=0.0, timestamp=0.0),
            SleepFrame(1.2),
        ]

    async def _main():
        async with _serving(server) as url:
            service = _build(url, [])
            return await _run(service, [*segment(1), *segment(40)])

    out, errors = asyncio.run(_main())

    assert [f.text for f in out] == ["long"]
    assert len(errors) == 1


# --- shutdown ---------------------------------------------------------------


def test_each_request_opens_its_own_connection():
    """Deepgram closes a connection after 5 s idle. A request sent on one that is
    closing is dropped, or hangs to its time limit and the line is lost."""

    async def scenario():
        server = _Server("one", "two", "three")
        async with _serving(server) as url:
            frames, _ = _segments(3, gap=0.1)
            lines, _ = await _run(_build(url, []), frames)
        assert [f.text for f in lines] == ["one", "two", "three"]
        assert len({r["peer"] for r in server.requests}) == 3

    asyncio.run(scenario())


def test_queued_segments_are_transcribed_before_the_session_closes():
    server = _Server((0.3, "one"), (0.3, "two"), (0.3, "three"))
    closed_at_request: list[bool] = []
    real_handle = server.handle

    async def _main():
        service = None

        async def handle(request):
            response = await real_handle(request)
            closed_at_request.append(_session_of(service).closed)
            return response

        server.handle = handle
        async with _serving(server) as url:
            service = _build(url, [])
            frames, spans = _segments(3)
            out, _ = await _run(service, frames)
            return service, spans, out

    service, spans, out = asyncio.run(_main())

    assert [(f.text, _span(f)) for f in out] == list(
        zip(["one", "two", "three"], spans)
    )
    assert closed_at_request == [False] * 3
    assert _session_of(service).closed


@pytest.mark.parametrize("how", ["raises", "cancelled"])
def test_the_session_closes_when_the_parent_stop_does_not_finish(monkeypatch, how):
    async def _main():
        entered = asyncio.Event()

        async def stop(self, frame):
            entered.set()
            assert not _session_of(self).closed
            if how == "raises":
                raise RuntimeError("scripted stop failure")
            await asyncio.Event().wait()

        monkeypatch.setattr(SegmentedSTTService, "stop", stop)
        service = _build("http://127.0.0.1:1", [])
        task = asyncio.create_task(service.stop(EndFrame()))
        await entered.wait()
        if how == "cancelled":
            task.cancel()
        with pytest.raises(RuntimeError if how == "raises" else asyncio.CancelledError):
            await task
        assert _session_of(service).closed

    asyncio.run(_main())


@pytest.mark.parametrize("first", ["stop", "cancel", "cleanup"])
def test_each_way_out_closes_the_session_and_a_second_close_does_nothing(
    monkeypatch, first
):
    async def _nothing(self, *args):
        return None

    for name in ("stop", "cancel", "cleanup"):
        monkeypatch.setattr(SegmentedSTTService, name, _nothing)

    async def _main():
        service = _build("http://127.0.0.1:1", [])
        calls = {
            "stop": lambda: service.stop(EndFrame()),
            "cancel": lambda: service.cancel(CancelFrame()),
            "cleanup": service.cleanup,
        }
        await calls[first]()
        assert _session_of(service).closed
        for call in calls.values():
            await call()
        assert _session_of(service).closed

    asyncio.run(_main())


def _own_warnings(records):
    """This module's warnings, without the processor name and its number."""
    return [
        re.sub(r"\S+#\d+", "", r["message"])
        for r in records
        if r["name"] == _MODULE and r["level"].name == "WARNING"
    ]


@pytest.mark.parametrize("unsent", [0, 1, 3])
def test_a_cancel_logs_once_how_many_segments_were_not_transcribed(records, unsent):
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineTask

    server = _Server("private words", *["hang"] * 3)
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events)
            task = PipelineTask(Pipeline([service]), idle_timeout_secs=None)
            run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
            frames, _ = _segments(1 + unsent)
            await task.queue_frames(frames)
            await _until(
                lambda: (
                    len(server.requests) == 1 + min(unsent, 1)
                    and len(service._span_queue) == max(unsent - 1, 0)
                    and events
                ),
                "the segments to queue",
            )
            await asyncio.sleep(0.1)
            await task.cancel()
            await asyncio.wait_for(run, 10)
            assert _session_of(service).closed

    asyncio.run(_main())

    warnings = _own_warnings(records)
    assert len(warnings) == (1 if unsent else 0), warnings
    if unsent:
        assert re.search(rf"\b{unsent}\b", warnings[0]), warnings
        assert "private words" not in warnings[0]
        assert "http" not in warnings[0] and "127.0.0.1" not in warnings[0]
    # A cancelled request says nothing about Deepgram.
    assert _kinds(events) == [_READY]


# --- one time limit for everything left at Stop -----------------------------


@asynccontextmanager
async def _pipeline(service):
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineTask
    from pipecat.processors.frame_processor import FrameProcessor

    lines: list[TranscriptionFrame] = []

    class _Sink(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, TranscriptionFrame):
                lines.append(frame)
            await self.push_frame(frame, direction)

    task = PipelineTask(Pipeline([service, _Sink()]), idle_timeout_secs=None)
    run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))

    async def stop() -> float:
        """Seconds from the EndFrame to the end of the pipeline."""
        began = time.monotonic()
        await task.queue_frames([EndFrame()])
        await asyncio.wait_for(asyncio.shield(run), 20)
        return time.monotonic() - began

    try:
        yield task, stop, lines
    finally:
        if not run.done():
            await task.cancel()
            await asyncio.wait_for(run, 10)


def _assert_one_count(records, count):
    warnings = _own_warnings(records)
    assert len(warnings) == (1 if count else 0), warnings
    if count:
        assert re.search(rf"\b{count}\b", warnings[0]), warnings
        assert "http" not in warnings[0] and "127.0.0.1" not in warnings[0]
        assert "one" not in warnings[0].split()


def _stop_with_three_queued(monkeypatch, script, drain):
    """Stop while the first of three segments is in flight."""
    from onoats.stt import deepgram_stamped

    # Far above ``drain``: a limit per request would show as a slow stop.
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 5.0)
    server = _Server(*script)

    async def _main():
        async with _serving(server) as url:
            service = _build(url, [], stop_drain_sec=drain)
            async with _pipeline(service) as (task, stop, lines):
                frames, spans = _segments(3)
                await task.queue_frames(frames)
                await _until(
                    lambda: server.requests and len(service._span_queue) == 2,
                    "the segments to queue",
                )
                elapsed = await stop()
                sent = len(server.requests)
                assert _session_of(service).closed
                await service.cleanup()
                await asyncio.sleep(0.2)
                assert len(server.requests) == sent
            return [(f.text, _span(f)) for f in lines], spans, sent, elapsed

    return asyncio.run(_main())


def test_a_hanging_server_cannot_hold_the_stop_past_its_one_limit(monkeypatch, records):
    out, _, sent, elapsed = _stop_with_three_queued(monkeypatch, ["hang"] * 3, 0.5)

    assert not out
    assert sent == 1
    assert 0.4 <= elapsed < 3
    _assert_one_count(records, 3)


def test_a_fast_server_answers_everything_queued_at_stop(monkeypatch, records):
    script = [(0.1, "one"), (0.1, "two"), (0.1, "three")]
    out, spans, sent, _ = _stop_with_three_queued(monkeypatch, script, 5.0)

    assert out == list(zip(["one", "two", "three"], spans))
    assert sent == 3
    _assert_one_count(records, 0)


@pytest.mark.parametrize(
    ("script", "drain"),
    [
        ([(0.2, "one"), "hang", "three"], 0.8),
        # Each answer fits the limit alone; two of them do not.
        ([(0.4, "one"), (0.6, "two"), "three"], 0.7),
    ],
    ids=["second-hangs", "the-limit-is-shared"],
)
def test_lines_answered_in_time_are_kept_and_the_rest_counted(
    monkeypatch, records, script, drain
):
    out, spans, sent, elapsed = _stop_with_three_queued(monkeypatch, script, drain)

    assert out == [("one", spans[0])]
    assert sent == 2
    assert elapsed < 3
    _assert_one_count(records, 2)


def test_no_drain_time_sends_nothing_more(monkeypatch, records):
    out, _, sent, elapsed = _stop_with_three_queued(monkeypatch, ["hang"] * 3, 0)

    assert not out
    assert sent == 1
    assert elapsed < 2
    _assert_one_count(records, 3)


@pytest.mark.parametrize("left", [0, 2])
def test_a_request_that_timed_out_before_stop_is_not_counted(
    monkeypatch, records, left
):
    from onoats.stt import deepgram_stamped

    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.2)
    monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.0)
    server = _Server("hang", "hang", "hang")
    events: list = []

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events, stop_drain_sec=0.3)
            async with _pipeline(service) as (task, stop, _lines):
                frames, _ = _segments(1 + left)
                first = 4  # the frames of the first segment
                await task.queue_frames(frames[:first])
                await _until(lambda: events, "the first request to time out")
                monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 5.0)
                if left:
                    await task.queue_frames(frames[first:])
                    await _until(
                        lambda: (
                            len(server.requests) == 2
                            and len(service._span_queue) == left - 1
                        ),
                        "the rest to queue",
                    )
                await stop()

    asyncio.run(_main())

    _assert_one_count(records, left)


_STOP_LIMITS = ("stop-limit-unsent", "stop-limit-sent-before", "stop-limit-sent-after")
_OUTCOMES = {
    # outcome: (the server's answer, the event, whether the segment is counted)
    "answered": ("a line", _READY, False),
    "empty-answer": ("", _READY, False),
    "server-error": (503, _DOWN, False),
    "no-credit": (402, _NO_CREDIT, False),
    "refused-key": (401, _FAILED, False),
    "network-error": ("drop", _DOWN, False),
    "own-limit": ("hang", _DOWN, False),
    "cancelled": ("hang", None, True),
    **dict.fromkeys(_STOP_LIMITS, ("hang", None, True)),
}


@pytest.mark.parametrize("earlier", [False, True], ids=["no-warning", "warning"])
@pytest.mark.parametrize(
    ("outcome", "stopping"),
    [
        (outcome, stopping)
        for outcome in _OUTCOMES
        for stopping in (False, True)
        # The Stop limit exists only during Stop.
        if stopping or outcome not in _STOP_LIMITS
    ],
    ids=lambda v: v if isinstance(v, str) else ("stopping" if v else "recording"),
)
def test_a_segment_that_stop_cut_off_reports_nothing(
    monkeypatch, records, outcome, stopping, earlier
):
    """Every outcome of a segment, while recording and during Stop."""
    from onoats.stt import deepgram_stamped

    answer, event, counted = _OUTCOMES[outcome]
    own_limit = 0.3 if outcome == "own-limit" else 10.0
    drain = {"stop-limit-unsent": 0.0}.get(
        outcome, 0.3 if outcome in _STOP_LIMITS else 10.0
    )
    events: list = []

    async def _main():
        drained = asyncio.Event()

        # Stop waits here while the segment below is decoded.
        async def _drain(self, frame):
            await drained.wait()

        monkeypatch.setattr(DeepgramSegmentedSTTService, "stop", _drain)
        # pipecat sends a dropped request once more.
        script = [answer, answer] if answer == "drop" else [answer]
        server = _Server(*([402] if earlier else []), *script)

        async def decode():
            return [f async for f in service.run_stt(b"\0\0" * 160)]

        async with _serving(server) as url:
            service = _build(url, events, stop_drain_sec=drain)
            if earlier:
                await decode()
            before = len(server.requests)
            monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", own_limit)

            stop = decoding = None
            if outcome == "stop-limit-sent-before":
                decoding = asyncio.create_task(decode())
                await _until(lambda: len(server.requests) > before, "the request")
            if stopping:
                stop = asyncio.create_task(service.stop(EndFrame()))
                await _until(lambda: service._stop_deadline is not None, "the stop")
            if decoding is None:
                decoding = asyncio.create_task(decode())
            if outcome == "cancelled":
                await _until(lambda: len(server.requests) > before, "the request")
                decoding.cancel()
            await asyncio.wait([decoding], timeout=5)
            assert decoding.done()
            assert decoding.cancelled() is (outcome == "cancelled")

            drained.set()
            await (stop or service.stop(EndFrame()))
            await service.cleanup()
        return len(server.requests) - before

    sent = asyncio.run(_main())

    expected = [_NO_CREDIT] if earlier else []
    assert _kinds(events) == expected + ([] if event is None else [event])
    assert sent == {"stop-limit-unsent": 0, "network-error": 2}.get(outcome, 1)
    _assert_one_count(records, 1 if counted else 0)


@pytest.mark.parametrize("drain", [0, 0.3])
@pytest.mark.parametrize("earlier", [False, True], ids=["no-warning", "warning"])
def test_a_clean_stop_leaves_no_warning_for_the_lines_it_cut_off(
    monkeypatch, tmp_path, records, earlier, drain
):
    """One request in flight and one segment queued at Stop, up to the record the
    stopped session leaves."""
    monkeypatch.setattr(runtime, "SHUTDOWN_DRAIN_TIMEOUT_SEC", drain)
    pid = os.getpid()
    status.write_running(tmp_path, pid=pid, audio_source="socket", stt_label="deepgram")
    shown: list[str] = []
    server = _Server(*([503] if earlier else []), "hang", "hang")

    def _warning():
        warning = status.read_status(tmp_path).warning
        return status.parse_warning_branches(warning).get("stt-system")

    async def _main():
        async with _serving(server) as url:
            service = await _from_runtime(
                monkeypatch,
                data_dir=tmp_path,
                branch_instance="system",
                on_recovering=lambda: shown.append("recovering"),
            )
            service._base_url = url
            async with _pipeline(service) as (task, stop, _lines):
                frames, _ = _segments(2 + earlier)
                await task.queue_frames(frames)
                await _until(
                    lambda: (
                        len(server.requests) == 1 + earlier
                        and len(service._span_queue) == 1
                    ),
                    "the last segment to queue",
                )
                assert _warning() == (_text(_DOWN) if earlier else None)
                await stop()

    asyncio.run(_main())
    status.write_stopped(tmp_path, exit_reason="graceful")

    assert _warning() == (_text(_DOWN) if earlier else None)
    assert shown == (["recovering"] if earlier else [])
    _assert_one_count(records, 2)


@pytest.mark.parametrize("queued", [0, 2])
@pytest.mark.parametrize("when", ["draining", "drain-timed-out"])
def test_a_force_exit_ends_every_request_and_keeps_the_lines_that_arrived(
    tmp_path, records, when, queued
):
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineTask

    from onoats.processors.diarization_labeler import DiarizationLabeler
    from onoats.processors.transcript_buffer import TranscriptBuffer
    from onoats.stt.diarization_timeline import DiarizationTimeline

    server = _Server("the first words", *["hang"] * 3)
    events: list = []
    timeline = DiarizationTimeline()

    async def _main():
        async with _serving(server) as url:
            service = _build(url, events, stop_drain_sec=20)
            # Holds the line that arrived, until the diarizer is done.
            labeler = DiarizationLabeler(timeline, hold_sec=20)
            task = PipelineTask(
                Pipeline([service, labeler, TranscriptBuffer(data_dir=tmp_path)]),
                idle_timeout_secs=None,
            )
            run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
            frames, _ = _segments(2 + queued)
            await task.queue_frames(frames)
            await _until(
                lambda: (
                    len(server.requests) == 2 and len(service._span_queue) == queued
                ),
                "the segments to queue",
            )
            force = asyncio.Event()
            stopping = asyncio.create_task(
                runtime.stop_pipeline_for_shutdown(
                    task,
                    force,
                    drain_timeout_sec=0.1 if when == "drain-timed-out" else 20,
                    on_force=service.end_requests_now,
                )
            )
            await _until(lambda: service._stop_deadline is not None, "the stop")
            await asyncio.sleep(0.3)
            assert not run.done()
            timed_out = any("drain timed out" in r["message"] for r in records)
            assert timed_out is (when == "drain-timed-out")
            timeline.mark_flushed()

            began = time.monotonic()
            force.set()
            await asyncio.wait_for(run, 10)
            elapsed = time.monotonic() - began
            await asyncio.wait_for(stopping, 1)
            await service.cleanup()
        return elapsed

    elapsed = asyncio.run(_main())

    assert elapsed < 0.7
    assert len(server.requests) == 2
    assert _kinds(events) == [_READY]
    _assert_one_count(records, 1 + queued)
    (session,) = (tmp_path / ".active").glob("*.jsonl")
    assert "the first words" in session.read_text()


@pytest.mark.parametrize("first", ["stop", "force"])
def test_a_later_stop_does_not_give_the_requests_more_time(first):
    async def _main():
        service = _build("http://127.0.0.1:9", [], stop_drain_sec=5)
        if first == "stop":
            await service.stop(EndFrame())
        else:
            service.end_requests_now()
        deadline = service._stop_deadline
        await asyncio.sleep(0.01)
        await service.stop(EndFrame())
        assert service._stop_deadline == deadline
        await service.cleanup()

    asyncio.run(_main())


def test_the_stop_limit_defaults_to_eight_seconds():
    parameter = inspect.signature(_cls().__init__).parameters["stop_drain_sec"]
    assert parameter.default == 8.0


@pytest.mark.parametrize("stamp", [False, True], ids=["streaming", "segmented"])
def test_the_recorders_drain_limit_reaches_only_the_segmented_class(monkeypatch, stamp):
    from onoats.stt import deepgram_service, deepgram_stamped

    module, name = (
        (deepgram_stamped, "RecorderDeepgramSegmentedSTTService")
        if stamp
        else (deepgram_service, "RecorderDeepgramSTTService")
    )
    built: list[dict] = []

    class _Wired(getattr(module, name)):
        def __init__(self, **kwargs):
            built.append(dict(kwargs))
            super().__init__(**kwargs)

    monkeypatch.setattr(module, name, _Wired)
    monkeypatch.setattr(runtime, "SHUTDOWN_DRAIN_TIMEOUT_SEC", 3.5)
    monkeypatch.setenv("DEEPGRAM_API_KEY", _KEY)
    monkeypatch.delenv("STT_SERVICE", raising=False)

    async def _main():
        result = await runtime._create_stt_service(
            config=OnoatsConfig(raw={"stt": {"service": "deepgram"}}),
            stamp_segment_samples=stamp,
        )
        await result.service.cleanup()

    asyncio.run(_main())

    (kwargs,) = built
    assert kwargs.get("stop_drain_sec") == (3.5 if stamp else None)


# --- proxy and log masking --------------------------------------------------


async def _from_runtime(monkeypatch, **kwargs):
    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", _KEY)
    monkeypatch.setattr(runtime, "_vocabulary_bias", list)
    result = await runtime._create_stt_service(
        config=OnoatsConfig(raw={"stt": {"service": "deepgram"}}),
        stamp_segment_samples=True,
        **kwargs,
    )
    return result.service


@pytest.mark.parametrize("host", ["default", "machine 127.0.0.1"])
def test_a_netrc_entry_does_not_fail_the_requests(monkeypatch, tmp_path, host):
    """aiohttp's trust_env refuses a request with both netrc and a key header."""
    netrc = tmp_path / "netrc"
    netrc.write_text(f"{host} login someone password else\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    server = _Server("one", "two")

    async def _main():
        async with _serving(server) as url:
            frames, _ = _segments(2, gap=0.2)
            return await _run(_build(url, []), frames)

    out, errors = asyncio.run(_main())

    assert not errors
    assert [f.text for f in out] == ["one", "two"]
    assert {r["headers"]["Authorization"] for r in server.requests} == {f"Token {_KEY}"}


def test_an_https_proxy_is_used_and_not_passed_by(monkeypatch):
    """aiohttp's trust_env ignores an https:// proxy and connects directly."""
    first_bytes: list[bytes] = []
    events: list = []

    async def _proxy(reader, writer):
        first_bytes.append(await reader.read(1))
        writer.close()

    async def _main():
        proxy = await asyncio.start_server(_proxy, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        monkeypatch.setenv("https_proxy", f"https://127.0.0.1:{port}")
        async with proxy:
            frames, _ = _segments(1, gap=0.4)
            await _run(_build("https://deepgram.invalid", events), frames)

    asyncio.run(_main())

    assert first_bytes and set(first_bytes) == {b"\x16"}  # a TLS handshake
    assert _kinds(events) == [_DOWN]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"https_proxy": "http://p:1"}, "http://p:1"),
        ({"http_proxy": "http://p:1"}, None),
        ({"wss_proxy": "http://p:1", "https_proxy": "http://p:2"}, "http://p:1"),
        ({"https_proxy": "http://p:1", "no_proxy": "deepgram.com"}, None),
        ({"https_proxy": "http://p:1", "no_proxy": "api.deepgram.com:443"}, None),
        ({"https_proxy": "http://p:1", "no_proxy": "example.com"}, "http://p:1"),
    ],
)
def test_which_proxy_a_request_uses(monkeypatch, env, expected):
    import urllib.request

    from onoats.stt.deepgram_stamped import _env_proxy

    # Without the proxies set in macOS itself.
    monkeypatch.setattr(
        urllib.request, "getproxies", urllib.request.getproxies_environment
    )
    monkeypatch.setattr(
        urllib.request, "proxy_bypass", urllib.request.proxy_bypass_environment
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert _env_proxy("https://api.deepgram.com/v1/listen") == expected


@pytest.mark.parametrize(
    ("exception", "expected"),
    [("*.deepgram.com", None), ("*.example.com", "http://p:1")],
)
def test_an_exception_in_the_macos_proxy_settings_is_kept(
    monkeypatch, exception, expected
):
    import urllib.request

    from onoats.stt.deepgram_stamped import _env_proxy

    settings = {"exclude_simple": False, "exceptions": [exception]}
    matches = urllib.request._proxy_bypass_macosx_sysconf
    monkeypatch.setattr(
        urllib.request, "proxy_bypass", lambda host: matches(host, settings)
    )
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://p:1"})

    assert _env_proxy("https://api.deepgram.com/v1/listen") == expected


# What each proxy setting can hold. macOS gives its SOCKS proxy as an http:// address.
_PROXY_SETTINGS = {
    "wss": [None, "http://wss:1", "socks5h://wss:1"],
    "socks": [None, "http://socks:1", "socks5://socks:1"],
    "https": [None, "https://https:1", "socks5://https:1"],
    "all": [None, "HTTP://all:1", "SOCKS5H://all:1"],
    "http": [None, "http://http:1"],  # for http:// addresses, so for neither side
}
_REFUSED = "refused"


def _live_stream_proxy() -> str | None:
    from websockets.uri import parse_uri

    live = pytest.importorskip("websockets.proxy")
    return live.get_proxy(parse_uri("wss://api.deepgram.com/v1/listen"))


@pytest.mark.parametrize("moment", ["at-start", "while-recording"])
@pytest.mark.parametrize("bypass", ["none", "other", "host", "host-and-port"])
@pytest.mark.parametrize("source", ["environment", "macos"])
def test_no_request_bypasses_a_proxy_that_is_set(monkeypatch, source, bypass, moment):
    """Every set of proxies, compared with what the live stream would use."""
    import urllib.request

    from onoats.stt.deepgram_stamped import API_URL, _EnvProxySession

    current: dict[str, str] = {}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: dict(current))
    host = "deepgram.com" if bypass.startswith("host") else "example.com"
    if source == "macos":
        # The exceptions are compared with the whole string, port included.
        exception = "*.deepgram.com" if bypass == "host" else f"api.{host}:443"
        settings = {
            "exclude_simple": False,
            "exceptions": [] if bypass == "none" else [exception],
        }
        matches = urllib.request._proxy_bypass_macosx_sysconf
        monkeypatch.setattr(
            urllib.request, "proxy_bypass", lambda host: matches(host, settings)
        )
    else:
        no_proxy = {
            "none": {},
            "host-and-port": {"no": f"api.{host}:443"},
        }.get(bypass, {"no": host})
        matches = urllib.request.proxy_bypass_environment
        monkeypatch.setattr(
            urllib.request, "proxy_bypass", lambda host: matches(host, no_proxy)
        )
    for name in ("_diarization_extra_installed", "_diarization_weights_cached"):
        monkeypatch.setattr(runtime, name, lambda *a: True)
    monkeypatch.delenv("STT_SERVICE", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"service": "deepgram", "diarization": True}})

    def _expected() -> str | None:
        if bypass.startswith("host"):
            return None
        live = _live_stream_proxy()
        if live is not None and not live.lower().startswith("socks"):
            return live
        others = [current[k] for k in ("https", "all") if k in current]
        usable = [v for v in others if v.lower().startswith("http")]
        if usable:
            return usable[0]
        return _REFUSED if live or others else None

    outcomes = set()
    for values in itertools.product(*_PROXY_SETTINGS.values()):
        current.clear()
        current.update({k: v for k, v in zip(_PROXY_SETTINGS, values) if v})
        if source == "macos" and current.keys() - {"socks", "https", "http"}:
            continue
        expected = _expected()
        outcomes.add(expected)
        if moment == "at-start":
            if expected == _REFUSED:
                with pytest.raises(runtime.DiarizationPreflightError) as ei:
                    asyncio.run(runtime._preflight_diarization(cfg))
                message = str(ei.value)
                assert "SOCKS" in message and "https_proxy" in message, current
                assert "[stt].diarization" in message
                assert "://" not in message and ":1" not in message
            else:
                asyncio.run(runtime._preflight_diarization(cfg))
            continue
        inner = _RecordedSession()
        session = _EnvProxySession(inner)
        if expected == _REFUSED:
            with pytest.raises(ConnectionError, match="SOCKS") as ei:
                session.post(f"{API_URL}/v1/listen", data=b"a")
            assert "://" not in str(ei.value) and ":1" not in str(ei.value)
            assert not inner.calls, current
        else:
            session.post(f"{API_URL}/v1/listen", data=b"a")
            assert [call[2]["proxy"] for call in inner.calls] == [expected], current

    if bypass.startswith("host"):
        assert outcomes == {None}
    else:
        assert {None, _REFUSED, "https://https:1"} <= outcomes


def test_a_change_to_a_socks_proxy_while_recording_loses_only_those_lines(
    monkeypatch, records
):
    server = _Server("one", "three")
    events: list = []
    socks: list = []

    async def _proxy(reader, writer):  # pragma: no cover - must never be reached
        socks.append(1)
        writer.close()

    async def _main():
        proxy = await asyncio.start_server(_proxy, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        async with proxy, _serving(server) as url:
            service = _build(url, events)
            async with _pipeline(service) as (task, stop, lines):
                frames, _ = _segments(3)
                per_segment = [frames[:4], frames[4:9], frames[9:]]
                for n, segment in enumerate(per_segment):
                    for name in ("http_proxy", "all_proxy"):
                        monkeypatch.delenv(name, raising=False)
                    if n == 1:
                        monkeypatch.setenv(
                            "all_proxy", f"socks5h://alice:SECRET@127.0.0.1:{port}"
                        )
                    else:
                        monkeypatch.setenv("http_proxy", url)
                    await task.queue_frames(segment)
                    await _until(lambda: len(events) == n + 1, "the segment")
                await stop()
            return service, [f.text for f in lines]

    service, lines = asyncio.run(_main())

    assert lines == ["one", "three"]
    assert len(server.requests) == 2
    assert not socks
    assert _kinds(events) == [_READY, _DOWN, _READY]
    assert service.is_usable
    text = "".join(
        f"{r['message']} {r['extra']} {r['exception'] or ''}" for r in records
    )
    assert "the only proxy set is a SOCKS proxy" in text
    assert "SECRET" not in text and "alice" not in text


def test_requests_go_to_the_url_that_the_check_at_start_looks_up():
    from onoats.stt.deepgram_stamped import API_URL

    async def _main():
        service = _cls()(api_key=_KEY, settings=_cls().Settings(model="nova-3"))
        await service.cleanup()
        return service._base_url

    assert asyncio.run(_main()) == API_URL


# How yarl spells each differs from the raw text, or it cannot parse it.
_PROXY_PASSWORDS = ["SECRET%40x", "SECRET%21x", "SECRET|x", 'SECRET"x', "SECRETпароль"]

# What stands in for the proxy: {pw} is the password, {close} a port that hangs up,
# {junk} one that does not answer in HTTP, {refuse} one that answers 407.
_BAD_PROXIES = {
    "no-scheme": "alice:{pw}@127.0.0.1:{close}",
    "one-slash": "http:/alice:{pw}@127.0.0.1:{close}",
    "no-scheme-two-slashes": "//alice:{pw}@127.0.0.1:{close}",
    "socks": "socks5://alice:{pw}@127.0.0.1:{junk}",
    "socks-hangs-up": "socks5h://alice:{pw}@127.0.0.1:{close}",
    "unknown-scheme": "ftp://alice:{pw}@127.0.0.1:{close}",
    "mistyped-scheme": "htttps://alice:{pw}@127.0.0.1:{close}",
    "port-not-a-number": "http://alice:{pw}@127.0.0.1:port",
    "port-too-large": "http://alice:{pw}@127.0.0.1:99999",
    "no-host": "http://alice:{pw}@",
    "unparsable": "http://alice:{pw}@[::1",
    "host-not-encodable": "http://alice:{pw}@..:80",
    "slash-in-password": "http://alice:12/{pw}@127.0.0.1:{close}",
    "hash-in-password": "http://alice:12#{pw}@127.0.0.1:{close}",
    "at-and-slash-in-password": "http://alice:x@{pw}/y@127.0.0.1:{close}",
    "unknown-host": "http://alice:{pw}@proxy.invalid:80",
    "not-listening": "http://alice:{pw}@127.0.0.1:{dead}",
    "hangs-up": "http://alice:{pw}@127.0.0.1:{close}",
    "not-http": "http://alice:{pw}@127.0.0.1:{junk}",
    "refuses": "http://alice:{pw}@127.0.0.1:{refuse}",
    "tls-hangs-up": "https://alice:{pw}@127.0.0.1:{close}",
}


@pytest.mark.parametrize("password", _PROXY_PASSWORDS)
@pytest.mark.parametrize("shape", _BAD_PROXIES)
def test_an_unusable_proxy_loses_the_line_and_shows_no_password(
    monkeypatch, records, shape, password
):
    """Without the log mask, which knows only the raw spelling. Nothing goes direct."""
    monkeypatch.setattr(socket, "getaddrinfo", _only_loopback(socket.getaddrinfo))
    direct: list = []
    events: list = []

    async def _close(reader, writer):
        writer.close()

    async def _junk(reader, writer):
        await reader.read(1)
        writer.write(b"\x05\xff\r\n\r\n")
        await writer.drain()
        writer.close()

    async def _refuse(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 407 No\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        writer.close()

    async def _deepgram(reader, writer):
        direct.append(1)
        writer.close()

    async def _main():
        handlers = {
            "close": _close,
            "junk": _junk,
            "refuse": _refuse,
            "dead": _close,
            "deepgram": _deepgram,
        }
        servers = {
            name: await asyncio.start_server(handler, "127.0.0.1", 0)
            for name, handler in handlers.items()
        }
        ports = {n: s.sockets[0].getsockname()[1] for n, s in servers.items()}
        servers["dead"].close()
        proxy = _BAD_PROXIES[shape].format(pw=password, **ports)
        monkeypatch.setenv("https_proxy", proxy)
        service = _build(f"https://127.0.0.1:{ports['deepgram']}", events)
        frames, _ = _segments(2)
        _, errors = await _run(service, frames)
        for server in servers.values():
            server.close()
        return service, errors

    service, errors = asyncio.run(_main())

    assert not direct
    assert _kinds(events) == [_DOWN, _DOWN]
    assert service.is_usable
    assert len(errors) == 2
    texts = [e.error for e in errors]
    # An exception kept on the frame can be printed by whoever handles it.
    texts += [f"{e.exception} {e.exception!r}" for e in errors]
    texts += [f"{r['message']} {r['extra']} {r['exception'] or ''}" for r in records]
    for text in texts:
        assert "SECRET" not in text.upper()
        assert "alice" not in text


_NOT_SENT = (
    "the audio was not sent, because the proxy that is set is not an http:// or "
    "https:// address with a host name"
)
_NO_START = (
    "diarization is enabled but the proxy that is set has no valid address. It must "
    "begin with http:// or https:// and name a host. Correct it in wss_proxy, "
    "https_proxy or all_proxy, or in the macOS proxy settings, or disable "
    "ONOATS_DIARIZATION / [stt].diarization."
)
_LOGIN = "alice:PROXYSECRET@"
# A value, and what it is. {at} is a listener that notes who connects.
_PROXY_VALUES = {
    "unset": (None, None),
    "empty": ("", None),
    "http": ("http://{at}", "usable"),
    "http-upper-case": ("HTTP://{at}", "usable"),
    "http-login": (f"http://{_LOGIN}{{at}}", "usable"),
    "https": ("https://{at}", "usable"),
    "https-upper-case": (f"HTTPS://{_LOGIN}{{at}}", "usable"),
    "socks": ("socks5://{at}", "socks"),
    "socks-upper-case": (f"SOCKS5H://{_LOGIN}{{at}}", "socks"),
    "no-scheme": ("h:3128", "bad"),
    "no-scheme-address": ("{at}", "bad"),
    "no-scheme-login": (f"{_LOGIN}{{at}}", "bad"),
    "two-slashes": (f"//{_LOGIN}{{at}}", "bad"),
    "mistyped-scheme": (f"htttps://{_LOGIN}{{at}}", "bad"),
    "other-scheme": (f"ftp://{_LOGIN}{{at}}", "bad"),
    "only-a-scheme": ("http://", "bad"),
    "only-a-path": ("http:///", "bad"),
    "only-a-port": ("http://:8080", "bad"),
    "only-a-login": (f"http://{_LOGIN}", "bad"),
    "blank": (" ", "bad"),
    "only-a-fragment": ("#", "bad"),
    "port-out-of-range": (f"http://{_LOGIN}127.0.0.1:99999", "bad"),
    "open-bracket": (f"http://{_LOGIN}[::1", "bad"),
}
_SECOND = {
    "none": (None, None),
    "usable": ("http://{at}", "usable"),
    "socks": ("socks5h://{at}", "socks"),
}


@pytest.mark.parametrize("place", ["wss", "https", "all", "macos"])
@pytest.mark.parametrize("value", _PROXY_VALUES)
def test_one_rule_says_which_proxy_is_usable(monkeypatch, records, value, place):
    """The check before recording and each request agree, and nothing is sent to, or
    around, a proxy that is refused: value x place x second proxy and its place x
    exception."""
    import urllib.request

    import aiohttp
    from pipecat.utils.errors import classify_http_exception

    from onoats.stt.deepgram_stamped import _EnvProxySession

    for name in ("_diarization_extra_installed", "_diarization_weights_cached"):
        monkeypatch.setattr(runtime, name, lambda *a: True)
    # Compared per class elsewhere, and slow for this many cells.
    monkeypatch.setattr(
        "onoats.stt.diarization_timeline.segmented_stt_orders_spans", lambda *a: True
    )
    monkeypatch.delenv("STT_SERVICE", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"service": "deepgram", "diarization": True}})
    macos = place == "macos"
    first = "https" if macos else place
    others = {"https", "socks"} if macos else {"wss", "socks", "https", "all"}
    seconds = [("none", "all")]
    seconds += itertools.product(("usable", "socks"), sorted(others - {first}))
    reached: set[str] = set()

    def _note(who):
        async def _handler(reader, writer):
            reached.add(who)
            writer.close()

        return _handler

    def _set(found, excepted):
        if macos:
            monkeypatch.setattr(
                urllib.request, "getproxies", lambda: {k: v for k, v in found if v}
            )
            monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: excepted)
            return
        for name in ("wss", "socks", "https", "all"):
            monkeypatch.delenv(f"{name}_proxy", raising=False)
        for name, text in found:
            if text is not None:
                monkeypatch.setenv(f"{name}_proxy", text)
        # Never unset, so the settings of this Mac are not read.
        covered = "127.0.0.1,deepgram.com" if excepted else "example.com"
        monkeypatch.setenv("no_proxy", covered)

    async def _main():
        servers = {
            who: await asyncio.start_server(_note(who), "127.0.0.1", 0)
            for who in ("deepgram", "first", "second")
        }
        at = {
            who: "127.0.0.1:%d" % server.sockets[0].getsockname()[1]
            for who, server in servers.items()
        }
        async with aiohttp.ClientSession() as inner:
            session = _EnvProxySession(inner)
            for (second, key), excepted in itertools.product(seconds, (False, True)):
                cell = (second, key, excepted)
                found = {first: ("first", *_PROXY_VALUES[value])}
                if second != "none":
                    found[key] = ("second", *_SECOND[second])
                texts = [
                    (k, text and text.format(at=at[who]))
                    for k, (who, text, _) in found.items()
                ]
                _set(texts, excepted)

                # The rule, from what each value is and not from its text.
                kinds = {
                    k: (who, "socks" if k == "socks" else kind)
                    for k, (who, _, kind) in found.items()
                    if kind
                }
                order = [kinds[k] for k in ("wss", "https", "all") if k in kinds]
                who, kind = next((c for c in order if c[1] != "socks"), (None, None))
                if excepted or not kinds:
                    expected = "deepgram"
                elif kind == "usable":
                    expected = who
                else:
                    expected = kind or "socks"

                refusal = None
                try:
                    await runtime._preflight_diarization(cfg)
                except runtime.DiarizationPreflightError as exc:
                    refusal = str(exc)
                reached.clear()
                # No listener answers, so every request ends in an error.
                with pytest.raises((aiohttp.ClientError, OSError)) as ei:
                    async with session.post(f"https://{at['deepgram']}/", data=b"a"):
                        pass
                text = str(ei.value)
                if expected == "bad":
                    assert refusal == _NO_START, cell
                    assert (text, reached) == (_NOT_SENT, set()), cell
                elif expected == "socks":
                    assert "only proxy set is a SOCKS" in refusal, cell
                    assert "only proxy set is a SOCKS" in text, cell
                    assert not reached, cell
                else:
                    assert (refusal, reached) == (None, {expected}), cell
                if refusal is not None:
                    assert not classify_http_exception(ei.value).is_permanent
                    assert len(_chain(ei.value)) == 1, cell
        for server in servers.values():
            server.close()

    asyncio.run(_main())

    for r in records:
        text = f"{r['message']} {r['extra']} {r['exception'] or ''}"
        assert "PROXYSECRET" not in text and "alice" not in text


def _only_loopback(real):
    def getaddrinfo(host, *args, **kwargs):
        if host != "127.0.0.1":
            raise socket.gaierror(8, "not known")
        return real(host, *args, **kwargs)

    return getaddrinfo


class _RecordedSession:
    """Takes the place of the ``ClientSession`` inside the wrapper."""

    def __init__(self):
        self.calls: list[tuple] = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return "the response"

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def get(self, url, **kwargs):  # pragma: no cover - must never be reached
        return self.request("GET", url, **kwargs)


def test_every_request_gets_the_proxy_of_its_time_and_no_redirects(monkeypatch):
    from onoats.stt.deepgram_stamped import _EnvProxySession

    url = "https://api.deepgram.com/v1/listen"
    inner = _RecordedSession()
    session = _EnvProxySession(inner)

    def expected(method, proxy, **kwargs):
        return (method, url, {"proxy": proxy, "allow_redirects": False, **kwargs})

    monkeypatch.setenv("https_proxy", "http://p:1")
    assert session.post(url, data=b"a") == "the response"
    # The network can change during a recording.
    monkeypatch.setenv("https_proxy", "http://p:2")
    session.request("PUT", url, data=b"b")
    # A later pipecat could pass these itself.
    session.post(url, allow_redirects=True, proxy=None)

    assert inner.calls == [
        expected("POST", "http://p:1", data=b"a"),
        expected("PUT", "http://p:2", data=b"b"),
        expected("POST", "http://p:2"),
    ]


@pytest.mark.parametrize("name", ["get", "put", "ws_connect", "_request"])
def test_a_method_that_would_miss_the_proxy_is_not_there(name):
    from onoats.stt.deepgram_stamped import _EnvProxySession

    with pytest.raises(AttributeError):
        getattr(_EnvProxySession(_RecordedSession()), name)


def test_a_pipecat_that_calls_request_still_works(monkeypatch):
    async def _post_segment(self, audio):
        async with self._session.request(
            "POST", f"{self._base_url}/v1/listen", data=audio
        ) as response:
            return await response.json()

    monkeypatch.setattr(DeepgramSegmentedSTTService, "_post_segment", _post_segment)
    server = _Server("one")

    async def _main():
        async with _serving(server) as url:
            frames, _ = _segments(1)
            return await _run(_build(url, []), frames)

    out, errors = asyncio.run(_main())

    assert [f.text for f in out] == ["one"]
    assert not errors


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_a_redirect_is_a_lost_line_and_the_audio_goes_nowhere_else(status_code):
    elsewhere: list = []
    events: list = []
    server = _Server("next")

    async def _other(reader, writer):
        elsewhere.append(await reader.read(1))
        writer.close()

    async def _main():
        other = await asyncio.start_server(_other, "127.0.0.1", 0)
        target = f"http://127.0.0.1:{other.sockets[0].getsockname()[1]}/v1/listen"
        answer = server.handle
        seen: list = []

        async def handle(request):
            seen.append(1)
            if len(seen) > 1:
                return await answer(request)
            await request.read()
            return web.Response(status=status_code, headers={"Location": target})

        server.handle = handle
        async with other, _serving(server) as url:
            service = _build(url, events)
            frames, spans = _segments(2)
            out, errors = await _run(service, frames)
        return service, spans, out, errors

    service, spans, out, errors = asyncio.run(_main())

    assert not elsewhere
    assert _kinds(events) == [_DOWN, _READY]
    assert service.is_usable
    assert len(errors) == 1
    assert [(f.text, _span(f)) for f in out] == [("next", spans[1])]


def test_requests_use_the_proxy_and_a_failure_logs_no_secret(monkeypatch, records):
    server = _Server(500, "through")
    password = "PROXYSECRET"

    async def _main():
        async with _serving(server) as url:
            proxy = url.replace("http://", f"http://user:{password}@")
            monkeypatch.setenv("http_proxy", proxy)
            server.echo = f"Token {_KEY} via {proxy} {_KEY}"
            service = await _from_runtime(monkeypatch)
            service._base_url = "http://deepgram.invalid"
            frames, _ = _segments(2, gap=0.4)
            out, errors = await _run(service, frames)
            return out, errors

    out, errors = asyncio.run(_main())

    assert [f.text for f in out] == ["through"]
    assert len(errors) == 1
    assert server.requests[0]["url"].startswith("http://deepgram.invalid/v1/listen")
    assert "Proxy-Authorization" in server.requests[0]["headers"]
    text = "".join(
        f"{r['message']} {r['extra']} {r['exception'] or ''}" for r in records
    )
    assert "refused" in text
    assert _KEY not in text
    assert password not in text


def _chain(exc):
    """``exc`` and every error chained to it."""
    seen: list[BaseException] = []
    todo = [exc]
    while todo:
        exc = todo.pop()
        if exc is not None and exc not in seen:
            seen.append(exc)
            todo += [exc.__cause__, exc.__context__]
    return seen


def _all_that_an_error_shows(exc) -> str:
    texts = []
    for error in _chain(exc):
        info = getattr(error, "request_info", None)
        texts += [str(error), repr(error), repr(error.args), repr(vars(error))]
        texts += [repr(info), repr(getattr(info, "headers", None))]
        texts += [repr(getattr(error, "history", None))]
        texts += [repr(getattr(error, "headers", None))]
        texts += traceback.format_exception(error)
        frame = error.__traceback__
        while frame is not None:
            # The headers are a local variable where pipecat sends the request.
            texts.append(frame.tb_frame.f_code.co_name)
            frame = frame.tb_next
    return "\n".join(texts)


_NO_JSON = "not JSON"


@pytest.mark.parametrize("way", ["direct", "proxy"])
@pytest.mark.parametrize(
    "script",
    [
        *([code] for code in (302, 400, 401, 402, 403, 404, 422, 429, 500, 503)),
        [_NO_JSON],
        ["hang"],
        ["drop", "drop"],
        ["drop", 401],
        ["drop", 503],
        ["drop", _NO_JSON],
        ["drop", "hang"],
    ],
    ids=lambda script: "-".join(map(str, script)),
)
def test_no_error_that_leaves_the_service_holds_the_key(monkeypatch, script, way):
    """pipecat puts aiohttp's own error on the frame, and that one has the headers."""
    from pipecat.utils.errors import ErrorCategory, classify_http_exception

    from onoats.stt import deepgram_stamped

    if "hang" in script:
        monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_BASE_SEC", 0.3)
        monkeypatch.setattr(deepgram_stamped, "REQUEST_TIMEOUT_PER_AUDIO_SEC", 0.0)
    server = _Server(*script)
    answer = server.handle

    async def handle(request):
        if server.script[:1] == [_NO_JSON]:
            server.script.pop(0)
            await request.read()
            server.requests.append({})
            return web.Response(text="<html>")
        return await answer(request)

    server.handle = handle
    originals: list[tuple] = []
    send = DeepgramSegmentedSTTService._transcribe

    async def _record(self, audio):
        try:
            return await send(self, audio)
        except Exception as exc:
            shown = _all_that_an_error_shows(exc)
            about = (getattr(exc, "status", None), getattr(exc, "message", None))
            originals.append((shown, about, classify_http_exception(exc)))
            raise

    monkeypatch.setattr(DeepgramSegmentedSTTService, "_transcribe", _record)

    async def _main():
        async with _serving(server) as url:
            if way == "proxy":
                monkeypatch.setenv(
                    "http_proxy", url.replace("http://", "http://alice:PROXYSECRET@")
                )
            service = _build("http://deepgram.invalid" if way == "proxy" else url, [])
            frames, _ = _segments(1)
            return await _run(service, [*frames, SleepFrame(0.6)])

    _, (error,) = asyncio.run(_main())

    assert len(server.requests) == len(script)
    if script[-1] == "hang":  # the time limit is ours, not an error of pipecat's
        assert not originals
        originals.append(("", None, ErrorCategory.CONNECTIVITY))
    ((leaky, about, category),) = originals
    if script[-1] == _NO_JSON or isinstance(script[-1], int):
        assert _KEY in leaky
        shown = (error.exception.status, error.exception.message)
        assert shown == about
        assert f"{about[0]} {about[1]}" in error.error
    if script[-1] == "drop" and way == "proxy":  # fixed text, not aiohttp's error
        category = ErrorCategory.CONNECTIVITY
    assert error.category is category
    assert classify_http_exception(error.exception) is category
    text = _all_that_an_error_shows(error.exception)
    assert _KEY not in text
    assert "PROXYSECRET" not in text and "Proxy-Authorization" not in text
    assert "_post_segment" not in text
    assert len(_chain(error.exception)) == 1


@pytest.mark.parametrize("status_code", [403, 407])
def test_a_proxys_refusal_leaves_no_request_in_the_error(monkeypatch, status_code):
    """The error for a refused CONNECT has the headers with the proxy password."""

    async def _refuse(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(f"HTTP/1.1 {status_code} No\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    async def _main():
        proxy = await asyncio.start_server(_refuse, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        monkeypatch.setenv("https_proxy", f"http://alice:PROXYSECRET@127.0.0.1:{port}")
        async with proxy:
            frames, _ = _segments(1, gap=0.3)
            return await _run(_build("https://deepgram.invalid", []), frames)

    _, (error,) = asyncio.run(_main())

    text = _all_that_an_error_shows(error.exception)
    assert f"HTTP {status_code}" in text
    assert _KEY not in text and "Authorization" not in text
    assert "PROXYSECRET" not in text and "_post_segment" not in text
    assert len(_chain(error.exception)) == 1


# --- what the user is told --------------------------------------------------

_EVENTS = [_READY, _DOWN, _NO_CREDIT, _FAILED]


def _text(kind):
    return None if kind == _READY else runtime._DEEPGRAM_SEGMENT_WARNINGS[kind]


def test_the_segment_warnings_are_distinct_and_survive_the_status_grammar():
    warnings = runtime._DEEPGRAM_SEGMENT_WARNINGS
    assert set(warnings) == {_DOWN, _NO_CREDIT, _FAILED}
    assert len(set(warnings.values())) == 3
    assert not set(warnings.values()) & set(runtime._DEEPGRAM_WARNINGS.values())
    for message in warnings.values():
        entry = status.format_warning_branch("stt-system", message)
        assert status.parse_warning_branches(entry) == {"stt-system": message}


@pytest.mark.parametrize(
    "sequence",
    list(itertools.product(_EVENTS, repeat=3)),
    ids=lambda s: "-".join((r or st).value for st, r in s),
)
def test_the_warning_is_written_and_shown_only_on_a_change(
    monkeypatch, tmp_path, sequence
):
    from onoats.stt import deepgram_stamped

    wired: dict = {}

    class _Wired(_cls()):
        def __init__(self, *, on_connection_event, **kwargs):
            wired["send"] = on_connection_event
            super().__init__(on_connection_event=on_connection_event, **kwargs)

    monkeypatch.setattr(deepgram_stamped, "RecorderDeepgramSegmentedSTTService", _Wired)
    written: list = []
    real = status.set_warning_branch

    def _record(data_dir, branch, message):
        written.append((branch, message))
        return real(data_dir, branch, message)

    monkeypatch.setattr(status, "set_warning_branch", _record)
    status.write_running(
        tmp_path, pid=os.getpid(), audio_source="socket", stt_label="deepgram"
    )
    shown: list = []

    async def _main():
        service = await _from_runtime(
            monkeypatch,
            data_dir=tmp_path,
            branch_instance="system",
            on_ready=lambda: shown.append("ready"),
            on_recovering=lambda: shown.append("recovering"),
            on_failed=lambda detail: shown.append(detail),
        )
        for state, reason in sequence:
            wired["send"](SttConnectionEvent(state, "server text", reason))
        await service.cleanup()

    asyncio.run(_main())

    changes = [kind for kind, _ in itertools.groupby(sequence)]
    assert written == [("stt-system", _text(kind)) for kind in changes]
    assert shown == [
        _text(kind) if kind == _FAILED else kind[0].value for kind in changes
    ]
    record = status.read_status(tmp_path)
    last = _text(sequence[-1])
    assert status.parse_warning_branches(record.warning).get("stt-system") == last


def _wire(monkeypatch, service, wired):
    """The arguments that make the runtime build ``service``, with a stand-in class
    that keeps the callbacks it gets."""
    if service == "deepgram":
        from onoats.stt import deepgram_stamped as module

        name = "RecorderDeepgramSegmentedSTTService"
    elif service == "deepgram-live":
        from onoats.stt import deepgram_service as module

        name = "RecorderDeepgramSTTService"
    elif service == "websocket":
        from onoats.stt import websocket_stt_service as module

        name = "WebSocketSTTService"

        async def _recovered(*_args, on_recovery=None, **_kwargs):
            on_recovery("the preflight restarted the server")

        monkeypatch.setattr(runtime, "_preflight_stt_ws", _recovered)
    else:
        pytest.importorskip("faster_whisper")
        fake = types.ModuleType("mlx_whisper")
        monkeypatch.setitem(sys.modules, "mlx_whisper", fake)
        monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
        monkeypatch.setattr(whisper_mlx, "serialize_mlx_whisper", lambda: None)
        from onoats.stt import whisper_service as module

        name = "RecorderWhisperSTTServiceMLX"

    class _Wired:
        Settings = getattr(getattr(module, name), "Settings", None)

        def __init__(self, **kwargs):
            wired.update(kwargs)

    monkeypatch.setattr(module, name, _Wired)
    monkeypatch.setenv("DEEPGRAM_API_KEY", _KEY)
    for setting in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(setting, raising=False)
    monkeypatch.setattr(runtime, "_vocabulary_bias", list)
    chosen = service.partition("-")[0]
    return {
        "config": OnoatsConfig(raw={"stt": {"service": chosen}}),
        "stamp_segment_samples": service != "deepgram-live",
    }


_LIVE = runtime._DEEPGRAM_WARNINGS
# What each service can report, and the warning for it.
_SERVICE_WARNINGS = {
    "deepgram": {kind: _text(kind) for kind in _EVENTS},
    "deepgram-live": {kind: _LIVE.get(kind) for kind in _EVENTS},
    "whisper": {_READY: None, _FAILED: runtime._WHISPER_FAILED_WARNING},
    "websocket": {_READY: None, _DOWN: "server restarted"},
}


class _Timers:
    """Runs the timers set on the running loop by hand."""

    def __init__(self):
        self.pending: list = []
        asyncio.get_running_loop().call_later = self._call_later

    def _call_later(self, delay, callback, *args):
        assert delay == runtime.STATUS_RETRY_SEC
        handle = types.SimpleNamespace(run=lambda: callback(*args))
        handle.cancel = lambda: handle in self.pending and self.pending.remove(handle)
        self.pending.append(handle)
        return handle

    def tick(self):
        due, self.pending = self.pending, []
        for handle in due:
            handle.run()


class _StatusWrites:
    """The status file of one recording, and what becomes of each write to it."""

    def __init__(self, monkeypatch, data_dir):
        self.data_dir = data_dir
        self.path = status.status_path(data_dir)
        self.away = self.path.with_suffix(".away")
        self.outcome = "written"
        self.attempts: list = []
        self._real = status.set_warning_branch
        monkeypatch.setattr(status, "set_warning_branch", self._write)

    def _write(self, data_dir, branch, message, **kwargs):
        self.attempts.append(message)
        if self.outcome == "raised":
            raise OSError("disk full")
        return self._real(data_dir, branch, message, **kwargs)

    def become(self, outcome):
        if self.away.exists():
            self.away.rename(self.path)
        self.outcome = outcome
        if outcome == "no-record":
            self.path.rename(self.away)

    def warning(self, branch="stt-system"):
        warning = status.read_status(self.data_dir).warning
        return status.parse_warning_branches(warning).get(branch)


_WRITES = ["written", "raised", "disabled", "no-record"]


@pytest.mark.parametrize(
    "end", ["goes-on", "stopped", "successor", "stopped-successor"]
)
@pytest.mark.parametrize("service", list(_SERVICE_WARNINGS))
def test_a_warning_that_was_not_written_is_tried_again_by_itself(
    monkeypatch, tmp_path, service, end
):
    """Every sequence of two events x what becomes of each write x how it ends."""
    wired: dict = {}
    arguments = _wire(monkeypatch, service, wired)
    writes = _StatusWrites(monkeypatch, tmp_path)
    texts = _SERVICE_WARNINGS[service]

    def send(kind):
        if service == "websocket":
            wired["on_recovery"](texts[kind])
        else:
            event = SttConnectionEvent(kind[0], "server text", kind[1])
            wired["on_connection_event"](event)

    async def _main(sequence, outcomes):
        await runtime._create_stt_service(
            data_dir=tmp_path,
            branch_instance="system",
            status_publication_enabled=lambda: writes.outcome != "disabled",
            **arguments,
        )
        timers = _Timers()
        writes.become("written")
        status.write_running(
            tmp_path, pid=os.getpid(), audio_source="socket", stt_label=service
        )
        last = None
        waiting = False
        for kind, outcome in zip(sequence, outcomes):
            writes.become(outcome)
            writes.attempts.clear()
            send(kind)
            # These two report every line, and only a change is written.
            fresh = kind != last or service not in ("deepgram", "whisper")
            last = kind
            if fresh:
                waiting = outcome != "written"
            # Never more than one: a slow disk stalls the loop once.
            assert len(writes.attempts) == (fresh and outcome != "disabled")
            assert len(timers.pending) == waiting
            for _ in range(3):
                writes.attempts.clear()
                timers.tick()
                tried = waiting and outcome != "disabled"
                assert writes.attempts == [texts[kind]] * tried
                waiting = waiting and outcome != "written"
                assert len(timers.pending) == waiting
            if outcome == "written":
                assert writes.warning() == texts[kind]

        writes.become("written")
        if end == "stopped":
            status.write_stopped(tmp_path, exit_reason="graceful")
        elif "successor" in end:
            status.write_running(
                tmp_path, pid=os.getpid() + 1, audio_source="socket", stt_label="next"
            )
            if end == "stopped-successor":
                status.write_stopped(tmp_path, exit_reason="graceful")
        before = writes.path.read_bytes()
        for _ in range(3):
            timers.tick()
        if end == "goes-on":
            assert writes.warning() == texts[sequence[-1]]
            assert not timers.pending
        else:
            assert writes.path.read_bytes() == before

    for sequence in itertools.product(texts, repeat=2):
        for outcomes in itertools.product(_WRITES, repeat=2):
            asyncio.run(_main(sequence, outcomes))


def test_a_late_clear_does_not_remove_a_newer_warning_on_the_same_branch(
    monkeypatch, tmp_path
):
    """In bot-single the preflight's warning and the live one share a branch."""
    wired: dict = {}
    arguments = _wire(monkeypatch, "websocket", wired)
    writes = _StatusWrites(monkeypatch, tmp_path)

    async def _main():
        await runtime._create_stt_service(data_dir=tmp_path, **arguments)
        timers = _Timers()
        status.write_running(
            tmp_path, pid=os.getpid(), audio_source="portaudio", stt_label="websocket"
        )
        writes.become("raised")
        wired["on_preflight_confirmed"]()
        assert len(timers.pending) == 1
        writes.become("written")
        wired["on_recovery"]("server restarted")
        timers.tick()
        assert writes.warning("stt") == "server restarted"
        assert not timers.pending

    asyncio.run(_main())


def test_a_refusal_is_shown_although_its_first_writes_failed(
    monkeypatch, tmp_path, records
):
    """After a permanent refusal no further event comes that could write it."""
    monkeypatch.setattr(runtime, "STATUS_RETRY_SEC", 0.02)
    writes = _StatusWrites(monkeypatch, tmp_path)
    server = _Server(401)
    status.write_running(
        tmp_path, pid=os.getpid(), audio_source="socket", stt_label="deepgram"
    )
    writes.become("raised")

    async def _main():
        async with _serving(server) as url:
            service = await _from_runtime(
                monkeypatch, data_dir=tmp_path, branch_instance="system"
            )
            service._base_url = url
            async with _pipeline(service) as (task, stop, _lines):
                frames, _ = _segments(1)
                await task.queue_frames(frames)
                await _until(lambda: len(writes.attempts) > 2, "the retries")
                writes.become("written")
                await _until(lambda: writes.warning() == _text(_FAILED), "the warning")
                tries = len(writes.attempts)
                await asyncio.sleep(0.1)
                assert len(writes.attempts) == tries
                await stop()

    asyncio.run(_main())

    messages = [r["message"] for r in records]
    assert sum("could not write connection status" in m for m in messages) == 1


def test_a_pending_retry_holds_up_neither_the_loop_nor_its_end(monkeypatch, tmp_path):
    wired: dict = {}
    arguments = _wire(monkeypatch, "deepgram", wired)

    async def _main():
        await runtime._create_stt_service(data_dir=tmp_path, **arguments)
        wired["on_connection_event"](SttConnectionEvent(SttConnectionState.FAILED))
        assert asyncio.all_tasks() == {asyncio.current_task()}

    began = time.monotonic()
    assert runtime.run_recorder_event_loop(_main()) is None
    assert time.monotonic() - began < runtime.STATUS_RETRY_SEC / 2


def test_the_streaming_class_still_passes_on_every_event(monkeypatch):
    from onoats.stt import deepgram_service

    wired: dict = {}

    class _Wired(deepgram_service.RecorderDeepgramSTTService):
        def __init__(self, *, on_connection_event, **kwargs):
            wired["send"] = on_connection_event
            super().__init__(on_connection_event=on_connection_event, **kwargs)

    monkeypatch.setattr(deepgram_service, "RecorderDeepgramSTTService", _Wired)
    monkeypatch.setenv("DEEPGRAM_API_KEY", _KEY)
    monkeypatch.delenv("STT_SERVICE", raising=False)
    shown: list[str] = []

    async def _main():
        await runtime._create_stt_service(
            config=OnoatsConfig(raw={"stt": {"service": "deepgram"}}),
            on_recovering=lambda: shown.append("recovering"),
        )
        for _ in range(2):
            wired["send"](SttConnectionEvent(SttConnectionState.RECOVERING))

    asyncio.run(_main())

    assert shown == ["recovering", "recovering"]


@pytest.mark.parametrize("then", ["a line", ""], ids=["line", "no-speech"])
@pytest.mark.parametrize(("failure", "kind"), [(402, _NO_CREDIT), (503, _DOWN)])
def test_the_next_answered_segment_clears_the_warning(
    monkeypatch, tmp_path, failure, kind, then
):
    server = _Server(failure, then)
    written: list = []
    real = status.set_warning_branch

    def _record(data_dir, branch, message):
        written.append(message)
        return real(data_dir, branch, message)

    monkeypatch.setattr(status, "set_warning_branch", _record)
    status.write_running(
        tmp_path, pid=os.getpid(), audio_source="socket", stt_label="deepgram"
    )

    async def _main():
        async with _serving(server) as url:
            service = await _from_runtime(
                monkeypatch, data_dir=tmp_path, branch_instance="system"
            )
            service._base_url = url
            frames, _ = _segments(2, gap=0.4)
            await _run(service, frames)

    asyncio.run(_main())

    assert written == [_text(kind), None]


# --- weight -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("module", "forbidden"),
    [
        (
            _MODULE,
            [
                "mlx",
                "mlx_audio",
                "mlx_whisper",
                "faster_whisper",
                "pipecat.services.whisper",
                "onoats.stt.websocket_stt_service",
                "onoats.stt.whisper_service",
                "onoats.runtime",
            ],
        ),
        (
            "onoats.stt.decode_reports",
            [
                "pipecat.services.deepgram",
                "pipecat.services.stt_service",
                "pipecat.services.whisper",
                "onoats.stt.whisper_service",
                "onoats.stt.websocket_stt_service",
                "onoats.stt.segment_spans",
                "onoats.runtime",
                "onoats.config",
            ],
        ),
    ],
)
def test_the_new_modules_import_clean(module, forbidden):
    code = f"""
import sys
import {module}
bad = [m for m in sys.modules
       if any(m == f or m.startswith(f + ".") for f in {forbidden!r})]
assert not bad, bad
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
