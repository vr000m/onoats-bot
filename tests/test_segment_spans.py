"""``SegmentSpanMixin``: the one owner of the segment-span stamping rules.

Invariant: one span per VAD stop, consumed in stop order when ``run_stt``
starts (whatever it then yields or raises), and none for a segment that never
reaches ``run_stt``. Driven on a small ``SegmentedSTTService`` subclass with a
scripted parent ``run_stt``; the websocket wiring is pinned by
``tests/test_websocket_stt_stamping.py``.
"""

from __future__ import annotations

import array
import ast
import asyncio
import functools
import inspect
import io
import wave
from collections.abc import AsyncGenerator

import pytest
from loguru import logger
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    StartFrame,
    STTMuteFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.tests.utils import SleepFrame, run_test

from onoats.processors import diarization_labeler
from onoats.stt import websocket_stt_service
from onoats.stt.segment_spans import (
    PRE_SPEECH_SEC,
    SEGMENT_AUDIO_START_ATTR,
    SEGMENT_END_ATTR,
    SEGMENT_START_ATTR,
    SegmentSpan,
    SegmentSpanMixin,
)
from onoats.stt.websocket_stt_service import WebSocketSTTService

RATE = 16000
CHUNK = 1600


class _ScriptedSTT(SegmentedSTTService):
    """Parent whose ``run_stt`` plays one scripted outcome per segment."""

    def __init__(self, *, script=(), **kwargs):
        super().__init__(
            sample_rate=RATE,
            settings=STTSettings(model=None, language=None),
            **kwargs,
        )
        self.script = list(script)
        self.yielded: list[Frame] = []
        self.audio: list[bytes] = []
        self.queue_at_parent_start: list[list] = []

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        self.audio.append(audio)
        self.queue_at_parent_start.append(list(getattr(self, "_span_queue", [])))
        outcome = self.script.pop(0) if self.script else "text"
        if outcome == "nothing":
            return
        if outcome == "raise":
            raise RuntimeError("scripted decode failure")
        if outcome == "error":
            frames = [ErrorFrame(error="scripted error")]
        elif outcome == "mixed":
            frames = [
                InterimTranscriptionFrame("partial", "", "t"),
                TranscriptionFrame("first", "", "t"),
                ErrorFrame(error="scripted error"),
                TranscriptionFrame("second", "", "t"),
            ]
        else:
            frames = [TranscriptionFrame(outcome, "", "t")]
        for frame in frames:
            self.yielded.append(frame)
            yield frame


class _Stamped(SegmentSpanMixin, _ScriptedSTT):
    pass


def _audio() -> InputAudioRawFrame:
    return InputAudioRawFrame(
        audio=b"\x01\x00" * CHUNK, sample_rate=RATE, num_channels=1
    )


def _vad_start() -> VADUserStartedSpeakingFrame:
    return VADUserStartedSpeakingFrame(start_secs=0.0, timestamp=0.0)


def _vad_stop() -> VADUserStoppedSpeakingFrame:
    return VADUserStoppedSpeakingFrame(stop_secs=0.0, timestamp=0.0)


def _segment(pre: int, speech: int) -> list:
    return (
        [_audio() for _ in range(pre)]
        + [_vad_start()]
        + [_audio() for _ in range(speech)]
        + [_vad_stop()]
    )


def _span(frame) -> tuple:
    return (
        getattr(frame, SEGMENT_START_ATTR, None),
        getattr(frame, SEGMENT_END_ATTR, None),
    )


def _collect(svc, audio: bytes = b"\x01\x00") -> list[Frame]:
    async def _go():
        return [f async for f in svc.run_stt(audio)]

    return asyncio.run(_go())


@functools.cache
def _warm_pipecat_imports() -> None:
    """See ``tests/test_websocket_stt_stamping.py``: avoid a slow first start."""
    try:
        from pipecat.utils.prewarm import warm_deferred_imports
    except ImportError:  # pipecat < 1.9
        return
    warm_deferred_imports()


def _run_pipeline(svc, frames) -> list[TranscriptionFrame]:
    _warm_pipecat_imports()
    down, _up = asyncio.run(
        asyncio.wait_for(
            run_test(
                svc,
                frames_to_send=[*frames, SleepFrame(0.2)],
                send_end_frame=True,
            ),
            timeout=20,
        )
    )
    return [f for f in down if isinstance(f, TranscriptionFrame)]


@pytest.fixture
def errors():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="ERROR")
    yield messages
    logger.remove(sink)


@pytest.fixture
def stub_parent(monkeypatch):
    """Replace pipecat's ``process_frame`` so frames can be driven without a
    pipeline. ``stub_parent(drop=True)`` stands in for pipecat 1.18's stop
    handler on a segment with no audio kept: it decrements ``_segment_count``
    and queues nothing."""

    def _install(*, drop: bool = False) -> None:
        async def _process_frame(self, frame, direction):
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._segment_count += 1
            elif drop and isinstance(frame, VADUserStoppedSpeakingFrame):
                self._segment_count -= 1

        monkeypatch.setattr(
            SegmentedSTTService, "process_frame", _process_frame, raising=False
        )

    return _install


def _stamped(**kwargs) -> _Stamped:
    svc = _Stamped(stamp_segment_samples=True, **kwargs)
    if not hasattr(svc, "_segment_count"):  # pipecat without the counter
        svc._segment_count = 0
    return svc


def _drive(svc, frames) -> None:
    async def _go():
        for f in frames:
            await svc.process_frame(f, FrameDirection.DOWNSTREAM)

    asyncio.run(_go())


def _unusable(monkeypatch) -> None:
    monkeypatch.setattr(
        _Stamped, "is_usable", property(lambda self: False), raising=False
    )


# ------------------------------------------------------------ names and ctor


def test_attribute_names():
    assert SEGMENT_START_ATTR == "onoats_segment_start_sample"
    assert SEGMENT_END_ATTR == "onoats_segment_end_sample"
    assert SEGMENT_AUDIO_START_ATTR == "onoats_segment_audio_start_sample"


def test_stamping_is_off_by_default_and_ctor_forwards_kwargs():
    svc = _Stamped(script=["a"])
    assert svc._stamp_segment_samples is False
    assert svc.script == ["a"]


# ----------------------------------------------------------------- pipeline


def test_spans_pair_with_segments_in_stop_order():
    svc = _stamped(script=["one", "two", "three"])
    out = _run_pipeline(svc, _segment(1, 2) + _segment(2, 1) + _segment(0, 3))
    assert [(f.text, *_span(f)) for f in out] == [
        ("one", 1 * CHUNK, 3 * CHUNK),
        ("two", 5 * CHUNK, 6 * CHUNK),
        ("three", 6 * CHUNK, 9 * CHUNK),
    ]
    assert len(svc._span_queue) == 0


class _Clock:
    """Audio in which each sample says where it is: its 10 ms frame, from 1."""

    def __init__(self):
        self.samples = 0

    def audio(self, chunks: int) -> list[InputAudioRawFrame]:
        frames = []
        for _ in range(chunks):
            numbers = range(self.samples // 160 + 1, (self.samples + CHUNK) // 160 + 1)
            pcm = array.array("h", [n for n in numbers for _ in range(160)])
            frames.append(
                InputAudioRawFrame(
                    audio=pcm.tobytes(), sample_rate=RATE, num_channels=1
                )
            )
            self.samples += CHUNK
        return frames


def _first_sample(audio: bytes) -> int:
    with wave.open(io.BytesIO(audio)) as wav:
        (number,) = array.array("h", wav.readframes(1))
    return (number - 1) * 160


@pytest.mark.parametrize("chunks", [0, 1, 9, 10, 11, 25])
@pytest.mark.parametrize(
    "since", ["the session began", "the last stop", "unmuting", "a lone stop"]
)
def test_the_stamp_says_where_the_transcribed_audio_begins(since, chunks):
    """Against the audio that pipecat hands over, so it also fails if pipecat keeps
    more or less than ``PRE_SPEECH_SEC`` from before the VAD start."""
    clock = _Clock()
    before = {
        "the session began": [],
        "the last stop": [_vad_start(), *clock.audio(3), _vad_stop()],
        "unmuting": [
            *clock.audio(3),
            STTMuteFrame(mute=True),
            *clock.audio(2),
            STTMuteFrame(mute=False),
        ],
        "a lone stop": [*clock.audio(3), _vad_stop()],
    }[since]
    kept_from = {
        "the session began": 0,
        "the last stop": 3 * CHUNK,
        "unmuting": 5 * CHUNK,
        "a lone stop": 3 * CHUNK,
    }[since]
    clock.samples = kept_from
    earlier = clock.audio(chunks)
    start = clock.samples
    svc = _stamped()
    frames = [*before, *earlier, _vad_start(), *clock.audio(2), _vad_stop()]
    out = _run_pipeline(svc, frames)
    assert _span(out[-1]) == (start, start + 2 * CHUNK)
    expected = max(kept_from, start - int(PRE_SPEECH_SEC * RATE))
    assert getattr(out[-1], SEGMENT_AUDIO_START_ATTR) == expected
    assert _first_sample(svc.audio[-1]) == expected


def test_speech_that_begins_while_muted_has_no_earlier_audio():
    clock = _Clock()
    frames = [*clock.audio(3), STTMuteFrame(mute=True), *clock.audio(2)]
    start = clock.samples
    frames += [_vad_start(), *clock.audio(1), STTMuteFrame(mute=False)]
    frames += [*clock.audio(2), _vad_stop()]
    svc = _stamped()
    (line,) = _run_pipeline(svc, frames)
    assert _span(line) == (start, clock.samples)
    assert getattr(line, SEGMENT_AUDIO_START_ATTR) == start
    assert _first_sample(svc.audio[0]) >= start


@pytest.mark.parametrize("outcome", ["nothing", "error", "raise"])
def test_next_segment_gets_its_own_span_after_a_segment_without_a_transcript(
    outcome,
):
    svc = _stamped(script=[outcome, "next"])
    out = _run_pipeline(svc, _segment(0, 1) + _segment(1, 2))
    assert [(f.text, *_span(f)) for f in out] == [("next", 2 * CHUNK, 4 * CHUNK)]
    assert len(svc._span_queue) == 0


def test_stamping_off_queues_nothing_and_sets_no_attributes(errors):
    svc = _Stamped(script=["one", "two"])
    out = _run_pipeline(svc, _segment(1, 1) + _segment(1, 1))
    assert [f.text for f in out] == ["one", "two"]
    for frame in out:
        assert not hasattr(frame, SEGMENT_START_ATTR)
        assert not hasattr(frame, SEGMENT_END_ATTR)
    assert svc.queue_at_parent_start == [[], []]
    assert not any("span" in e for e in errors)


# ------------------------------------------------------------------ run_stt


def test_span_is_taken_before_the_parent_run_stt_starts():
    svc = _stamped()
    svc._span_queue.extend([SegmentSpan(1, 2, 0), SegmentSpan(3, 4, 2)])
    (frame,) = _collect(svc)
    assert svc.queue_at_parent_start == [[(3, 4, 2)]]
    assert _span(frame) == (1, 2)
    assert getattr(frame, SEGMENT_AUDIO_START_ATTR) == 0


@pytest.mark.parametrize("outcome", ["nothing", "error"])
def test_span_is_consumed_when_the_parent_yields_no_transcript(outcome):
    svc = _stamped(script=[outcome])
    svc._span_queue.extend([(1, 2), (3, 4)])
    out = _collect(svc)
    assert out == svc.yielded
    assert not any(hasattr(f, SEGMENT_START_ATTR) for f in out)
    assert list(svc._span_queue) == [(3, 4)]


def test_parent_exception_propagates_and_the_span_is_consumed():
    svc = _stamped(script=["raise"])
    svc._span_queue.extend([(1, 2), (3, 4)])
    with pytest.raises(RuntimeError, match="scripted decode failure"):
        _collect(svc)
    assert list(svc._span_queue) == [(3, 4)]


def test_empty_audio_still_consumes_its_span():
    svc = _stamped(script=["nothing"])
    svc._span_queue.extend([(1, 2), (3, 4)])
    assert _collect(svc, b"") == []
    assert list(svc._span_queue) == [(3, 4)]


def test_every_transcription_is_stamped_and_other_frames_pass_through():
    svc = _stamped(script=["mixed"])
    svc._span_queue.append(SegmentSpan(5, 9, 4))
    out = _collect(svc)
    assert out == svc.yielded  # all of them, in order
    stamped = [_span(f) for f in out if isinstance(f, TranscriptionFrame)]
    assert stamped == [(5, 9), (5, 9)]
    for frame in out:
        if not isinstance(frame, TranscriptionFrame):
            assert not hasattr(frame, SEGMENT_START_ATTR)
            assert not hasattr(frame, SEGMENT_END_ATTR)
            assert not hasattr(frame, SEGMENT_AUDIO_START_ATTR)


# ------------------------------------------------------------------ helpers


def test_take_segment_span_pops_the_head(errors):
    svc = _stamped()
    svc._span_queue.extend([(1, 2), None])
    assert svc._take_segment_span() == (1, 2)
    assert svc._take_segment_span() is None
    assert errors == []
    assert len(svc._span_queue) == 0


def test_take_segment_span_on_an_empty_queue_logs_an_error(errors):
    assert _stamped()._take_segment_span() is None
    assert len(errors) == 1


def test_take_segment_span_is_silent_when_stamping_is_off(errors):
    assert _Stamped()._take_segment_span() is None
    assert errors == []


def test_stamp_segment_span():
    svc = _stamped()
    frame = TranscriptionFrame("x", "", "t")
    svc._stamp_segment_span(frame, None)
    assert not hasattr(frame, SEGMENT_START_ATTR)
    assert not hasattr(frame, SEGMENT_END_ATTR)
    assert not hasattr(frame, SEGMENT_AUDIO_START_ATTR)
    svc._stamp_segment_span(frame, SegmentSpan(7, 8, 6))
    assert _span(frame) == (7, 8)
    assert getattr(frame, SEGMENT_AUDIO_START_ATTR) == 6


# ------------------------------------------------------------ process_frame


def test_stop_appends_the_span_before_delegating(monkeypatch):
    """pipecat <= 1.8 runs ``run_stt`` inline inside ``super().process_frame``."""
    seen: list[list] = []

    async def _process_frame(self, frame, direction):
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            seen.append(list(self._span_queue))

    monkeypatch.setattr(SegmentedSTTService, "process_frame", _process_frame)
    _drive(_stamped(), _segment(1, 1))
    assert seen == [[(CHUNK, 2 * CHUNK, 0)]]


def test_stop_without_start_appends_none(stub_parent, errors):
    stub_parent()
    svc = _stamped()
    _drive(svc, [_audio(), _vad_stop()])
    assert list(svc._span_queue) == [None]
    assert errors


def test_unusable_service_appends_nothing(stub_parent, monkeypatch):
    stub_parent()
    _unusable(monkeypatch)
    svc = _stamped()
    svc._span_queue.append((1, 2))
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(1, 2)]
    assert svc._vad_start_sample is None


def test_dropped_segment_leaves_no_stale_span(stub_parent, monkeypatch):
    stub_parent(drop=True)
    svc = _stamped()
    svc._span_queue.append((1, 2))
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(1, 2)]

    stub_parent()
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(1, 2), (3 * CHUNK, 4 * CHUNK, 2 * CHUNK)]


def test_dropped_segment_of_an_unusable_service_pops_nothing(stub_parent, monkeypatch):
    stub_parent(drop=True)
    _unusable(monkeypatch)
    svc = _stamped()
    svc._span_queue.append((1, 2))
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(1, 2)]


def test_startframe_resets_counter_open_start_and_queue(stub_parent):
    stub_parent()
    svc = _stamped()
    _drive(svc, _segment(1, 1) + [_audio(), _vad_start()])
    _drive(svc, [StartFrame(audio_in_sample_rate=RATE)])
    assert svc._sample_counter.samples == 0
    assert svc._vad_start_sample is None
    assert len(svc._span_queue) == 0
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(CHUNK, 2 * CHUNK, 0)]


def test_a_stop_of_an_unusable_service_still_ends_the_earlier_audio(
    stub_parent, monkeypatch
):
    stub_parent()
    svc = _stamped()
    with monkeypatch.context() as patch:
        _unusable(patch)
        _drive(svc, _segment(1, 1))
    _drive(svc, _segment(1, 1))
    assert list(svc._span_queue) == [(3 * CHUNK, 4 * CHUNK, 2 * CHUNK)]


@pytest.mark.parametrize("pending", [0, 1, 3])
def test_dropping_the_pending_spans_counts_them_and_ends_the_stamping(
    stub_parent, errors, pending
):
    """A segment that runs all the same must not take a later one's span."""
    stub_parent()
    svc = _stamped()
    for _ in range(pending):
        _drive(svc, _segment(1, 1))
    assert svc._drop_pending_spans() == pending
    _drive(svc, _segment(1, 1))
    assert [_span(f) for f in _collect(svc)] == [(None, None)]
    assert svc._drop_pending_spans() == 0
    assert errors == []


# ------------------------------------------------------- one implementation


def test_websocket_service_inherits_the_span_rules():
    mro = WebSocketSTTService.__mro__
    assert mro.index(SegmentSpanMixin) < mro.index(SegmentedSTTService)
    assert WebSocketSTTService.process_frame is SegmentSpanMixin.process_frame
    own = vars(WebSocketSTTService)
    for name in vars(SegmentSpanMixin):
        if name.startswith("__") or name == "run_stt":
            continue
        assert name not in own, f"WebSocketSTTService redefines {name}"


@pytest.mark.parametrize("module", [diarization_labeler, websocket_stt_service])
def test_consumers_hold_no_attribute_name_of_their_own(module):
    tree = ast.parse(inspect.getsource(module))
    names = {SEGMENT_START_ATTR, SEGMENT_END_ATTR}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            assert node.value not in names, f"literal at line {node.lineno}"
        if isinstance(node, ast.Attribute):
            assert node.attr not in names, f"literal at line {node.lineno}"


def test_labeler_imports_the_modules_names():
    tree = ast.parse(inspect.getsource(diarization_labeler))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "onoats.stt.segment_spans"
        for alias in node.names
    }
    assert {"SEGMENT_START_ATTR", "SEGMENT_END_ATTR"} <= imported
