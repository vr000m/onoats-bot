"""The recorder's Whisper services and them-channel segment stamping.

The MLX service stamps each transcript with its VAD span when asked to; the CPU
service never does. ``mlx_whisper.transcribe`` is faked, so no model is loaded.
The span rules themselves are pinned by ``tests/test_segment_spans.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import types

import pytest
from pipecat.frames.frames import (
    ErrorFrame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.tests.utils import SleepFrame, run_test

from onoats import runtime
from onoats.config import OnoatsConfig
from onoats.stt.segment_spans import (
    SEGMENT_END_ATTR,
    SEGMENT_START_ATTR,
    SegmentSpan,
    SegmentSpanMixin,
)

pytest.importorskip("faster_whisper")

RATE = 16000
CHUNK = 1600


@pytest.fixture
def mlx(monkeypatch):
    """Fake ``mlx_whisper``: each decode of speech plays the next ``script`` item.

    The model load at the start decodes silence and takes nothing from the script.
    """
    fake = types.SimpleNamespace(script=[], speech=0, loads=0)

    def transcribe(audio, **kwargs):
        if not audio.any():
            fake.loads += 1
            return {"segments": []}
        fake.speech += 1
        outcome = fake.script.pop(0) if fake.script else "hello"
        if outcome == "error":
            raise RuntimeError("scripted decode failure")
        if outcome == "nothing":
            return {"segments": []}
        return {"segments": [{"text": outcome, "no_speech_prob": 0.0}]}

    module = types.ModuleType("mlx_whisper")
    module.transcribe = transcribe
    monkeypatch.setitem(sys.modules, "mlx_whisper", module)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    monkeypatch.setattr(runtime, "_vocabulary_bias", lambda: [])
    return fake


def _service(**kwargs):
    from onoats.stt.whisper_service import RecorderWhisperSTTServiceMLX

    return RecorderWhisperSTTServiceMLX(
        settings=RecorderWhisperSTTServiceMLX.Settings(
            model="org/model", language="en"
        ),
        **kwargs,
    )


def _audio() -> InputAudioRawFrame:
    return InputAudioRawFrame(
        audio=b"\x01\x00" * CHUNK, sample_rate=RATE, num_channels=1
    )


def _segments(count: int) -> tuple[list, list[tuple[int, int]]]:
    """``count`` segments of different lengths, and the span each should carry."""
    frames: list = []
    spans: list[tuple[int, int]] = []
    chunks = 0
    for n in range(count):
        frames.append(_audio())
        chunks += 1
        frames.append(VADUserStartedSpeakingFrame(start_secs=0.0, timestamp=0.0))
        start = chunks * CHUNK
        speech = n + 1
        frames.extend(_audio() for _ in range(speech))
        chunks += speech
        frames.append(VADUserStoppedSpeakingFrame(stop_secs=0.0, timestamp=0.0))
        spans.append((start, chunks * CHUNK))
    return frames, spans


def _run(service, frames) -> list[TranscriptionFrame]:
    try:
        from pipecat.utils.prewarm import warm_deferred_imports
    except ImportError:  # pipecat < 1.9
        pass
    else:
        warm_deferred_imports()
    down, _up = asyncio.run(
        asyncio.wait_for(
            run_test(
                service,
                frames_to_send=[*frames, SleepFrame(0.5)],
                send_end_frame=True,
            ),
            timeout=20,
        )
    )
    return [f for f in down if isinstance(f, TranscriptionFrame)]


def _span(frame) -> tuple:
    return (
        getattr(frame, SEGMENT_START_ATTR, None),
        getattr(frame, SEGMENT_END_ATTR, None),
    )


def test_the_mlx_class_takes_the_mixin_first_and_stamps_only_when_asked(mlx):
    from onoats.stt.whisper_service import (
        RecorderWhisperSTTService,
        RecorderWhisperSTTServiceMLX,
    )

    assert RecorderWhisperSTTServiceMLX.__bases__[0] is SegmentSpanMixin
    assert issubclass(RecorderWhisperSTTServiceMLX, SegmentedSTTService)
    assert not issubclass(RecorderWhisperSTTService, SegmentSpanMixin)
    mro = RecorderWhisperSTTServiceMLX.__mro__
    assert mro.index(SegmentSpanMixin) < mro.index(SegmentedSTTService)
    assert _service()._stamp_segment_samples is False
    assert _service(stamp_segment_samples=True)._stamp_segment_samples is True
    assert (
        "stamp_segment_samples"
        not in inspect.signature(RecorderWhisperSTTService.__init__).parameters
    )


@pytest.mark.parametrize("stamp", [True, False])
def test_each_transcript_carries_its_own_span_only_with_stamping_on(mlx, stamp):
    mlx.script = ["one", "nothing", "error", "four"]
    service = _service(stamp_segment_samples=stamp)
    frames, spans = _segments(4)
    out = _run(service, frames)

    assert mlx.speech == 4
    assert [f.text.strip() for f in out] == ["one", "four"]
    expected = [spans[0], spans[3]] if stamp else [(None, None)] * 2
    assert [_span(f) for f in out] == expected
    assert not service._span_queue


@pytest.mark.parametrize("outcome", ["nothing", "error-frame", "raise"])
def test_a_segment_without_a_transcript_still_consumes_its_span(
    mlx, monkeypatch, outcome
):
    from pipecat.services.whisper.stt import WhisperSTTServiceMLX

    calls: list[bytes] = []

    async def run_stt(self, audio):
        calls.append(audio)
        if len(calls) == 1:
            if outcome == "raise":
                raise RuntimeError("scripted decode failure")
            if outcome == "error-frame":
                yield ErrorFrame(error="scripted error")
            return
        yield TranscriptionFrame("second", "", "t")

    monkeypatch.setattr(WhisperSTTServiceMLX, "run_stt", run_stt)
    service = _service(stamp_segment_samples=True)
    frames, spans = _segments(2)
    out = _run(service, frames)

    assert len(calls) == 2
    assert [_span(f) for f in out] == [spans[1]]
    assert not service._span_queue


@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        ("text", "ready"),
        ("nothing", "ready"),
        ("error-frame", "failed"),
        ("raise", "failed"),
    ],
)
def test_a_stamped_decode_is_reported_exactly_once(mlx, monkeypatch, outcome, state):
    from pipecat.services.whisper.stt import WhisperSTTServiceMLX

    async def run_stt(self, audio):
        if outcome == "raise":
            raise RuntimeError("scripted decode failure")
        if outcome == "error-frame":
            yield ErrorFrame(error="scripted error")
        if outcome == "text":
            yield TranscriptionFrame("hi", "", "t")

    monkeypatch.setattr(WhisperSTTServiceMLX, "run_stt", run_stt)
    events: list = []
    service = _service(stamp_segment_samples=True, on_connection_event=events.append)
    service._span_queue.append(SegmentSpan(1, 2, 0))

    async def decode():
        return [f async for f in service.run_stt(b"\x01\x00")]

    if outcome == "raise":
        with pytest.raises(RuntimeError, match="scripted"):
            asyncio.run(decode())
    else:
        out = asyncio.run(decode())
        if outcome == "text":
            assert [_span(f) for f in out] == [(1, 2)]

    assert [e.state.value for e in events] == [state]
    assert not service._span_queue


def test_the_model_load_consumes_no_span(mlx):
    service = _service(stamp_segment_samples=True)
    service._span_queue.append((1, 2))

    asyncio.run(service._load_model())

    assert mlx.loads == 1
    assert list(service._span_queue) == [(1, 2)]


# --- what `_create_stt_service` builds --------------------------------------


def _config(**stt):
    return OnoatsConfig(raw={"stt": {"service": "whisper", **stt}})


@pytest.mark.parametrize("flag", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize("stamp", [None, False, True])
def test_the_stamp_argument_not_the_config_flag_turns_stamping_on(mlx, flag, stamp):
    kwargs = {} if stamp is None else {"stamp_segment_samples": stamp}
    service = asyncio.run(
        runtime._create_stt_service(config=_config(diarization=flag), **kwargs)
    ).service

    assert type(service).__name__ == "RecorderWhisperSTTServiceMLX"
    assert service._stamp_segment_samples is bool(stamp)


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"branch_instance": "mic"}],
    ids=["bot-single", "mic-arm"],
)
def test_mic_and_bot_single_get_the_same_class_and_arguments_with_the_flag_on(
    mlx, monkeypatch, kwargs
):
    from onoats.stt import whisper_service

    built: list[dict] = []

    class _Recorded:
        Settings = whisper_service.RecorderWhisperSTTServiceMLX.Settings

        def __init__(self, **kw):
            built.append(kw)

    monkeypatch.setattr(whisper_service, "RecorderWhisperSTTServiceMLX", _Recorded)
    for flag in (False, True):
        asyncio.run(
            runtime._create_stt_service(config=_config(diarization=flag), **kwargs)
        )

    off, on = built
    assert set(on) - {"stamp_segment_samples"} == {"settings", "on_connection_event"}
    assert not on.get("stamp_segment_samples", False)
    assert on["settings"] == off["settings"]


def test_the_cpu_class_is_built_without_the_stamp_argument(mlx, monkeypatch):
    from pipecat.services.whisper.stt import WhisperSTTService

    monkeypatch.setattr(WhisperSTTService, "_load", lambda self: None)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: False)

    service = asyncio.run(
        runtime._create_stt_service(config=_config(), stamp_segment_samples=True)
    ).service

    assert type(service).__name__ == "RecorderWhisperSTTService"
    assert not hasattr(service, "_span_queue")


# --- the class resolver -----------------------------------------------------


@pytest.mark.parametrize("stamp", [False, True])
@pytest.mark.parametrize(
    ("service", "apple", "expected"),
    [
        ("websocket", True, "WebSocketSTTService"),
        ("websocket", False, "WebSocketSTTService"),
        ("whisper", True, "RecorderWhisperSTTServiceMLX"),
        ("whisper", False, "RecorderWhisperSTTService"),
        ("deepgram", True, "RecorderDeepgramSTTService"),
        ("deepgram", False, "RecorderDeepgramSTTService"),
    ],
)
def test_the_resolver_picks_one_class_per_service(
    mlx, monkeypatch, service, apple, expected, stamp
):
    monkeypatch.setattr(runtime, "_mlx_available", lambda: apple)
    if service == "deepgram" and stamp:
        expected = "RecorderDeepgramSegmentedSTTService"
    cls = runtime._stt_service_class(service, stamp_segment_samples=stamp)
    assert cls.__name__ == expected


@pytest.mark.parametrize("stamp", [False, True])
@pytest.mark.parametrize("service", ["websocket", "whisper", "deepgram"])
def test_construction_asks_the_resolver_for_every_service(
    mlx, monkeypatch, service, stamp
):
    real = runtime._stt_service_class
    asked: list[tuple] = []

    def resolve(name, *, stamp_segment_samples):
        cls = real(name, stamp_segment_samples=stamp_segment_samples)
        asked.append((name, stamp_segment_samples, cls))
        return cls

    async def no_preflight(*_a, **_k):
        return None

    monkeypatch.setattr(runtime, "_stt_service_class", resolve)
    monkeypatch.setattr(runtime, "_preflight_stt_ws", no_preflight)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k" * 40)
    cfg = OnoatsConfig(raw={"stt": {"service": service, "ws_socket": "/tmp/x.sock"}})

    built = asyncio.run(
        runtime._create_stt_service(config=cfg, stamp_segment_samples=stamp)
    ).service

    assert [a[:2] for a in asked] == [(service, stamp)]
    assert type(built) is asked[0][2]
