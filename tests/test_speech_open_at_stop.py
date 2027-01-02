"""Speech that is still going on at Stop is transcribed, once and in full.

``RecorderVADProcessor`` ends open speech when the ``EndFrame`` arrives. The table
drives pipecat's real VAD controller and the recorder's real STT classes through the
real pipeline builders; only the voice detection and the decoders are fakes. Each
decoder answers with what it heard (``"<sample value>:<how many samples>"``), so a
lost or doubled piece of speech shows in the text.
"""

from __future__ import annotations

import array
import asyncio
import io
import itertools
import json
import math
import selectors
import sys
import threading
import time
import types
import wave
from collections import Counter
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    StartFrame,
    TranscriptionFinalizedFrame,
    TranscriptionFrame,
    UserSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from websockets.protocol import State

from onoats.processors.recorder_vad import RecorderVADProcessor

RATE = 16000
CHUNK = 320  # 20 ms, as captured
ME, THEM = 1000, 2000  # one sample value for each side's voice


def _pcm(value: int) -> bytes:
    return array.array("h", [value] * CHUNK).tobytes()


def _audio(value: int) -> InputAudioRawFrame:
    return InputAudioRawFrame(audio=_pcm(value), sample_rate=RATE, num_channels=1)


def _heard(pcm: bytes) -> str:
    counts = Counter(v for v in array.array("h", pcm) if v)
    return " ".join(f"{v}:{n}" for v, n in sorted(counts.items()))


def _heard_in_wav(body: bytes) -> str:
    with wave.open(io.BytesIO(body)) as wav:
        return _heard(wav.readframes(wav.getnframes()))


class _LoudnessVAD(VADAnalyzer):
    """Any sound is speech; timing and state are the real analyzer's."""

    def __init__(self, **_kwargs):
        super().__init__(sample_rate=RATE, params=VADParams(min_volume=0.0))

    def num_frames_required(self) -> int:
        return 160

    def voice_confidence(self, buffer: bytes) -> float:
        return float(any(buffer))


# Chunks of silence (0) and speech (1). The VAD confirms a start, and a stop, after
# 0.2 s (10 chunks).
_SPEECH = {
    "none": [0] * 30,
    "unconfirmed": [0] * 20 + [1] * 5,
    "open": [0] * 20 + [1] * 30,
    "open, pausing": [0] * 20 + [1] * 30 + [0] * 5,
    "just closed": [0] * 20 + [1] * 30 + [0] * 10,
    "closed, then open": [0] * 5 + [1] * 15 + [0] * 12 + [1] * 25,
}
# How many chunks of speech each expected line holds.
_LINES = {
    "none": [],
    "unconfirmed": [],
    "open": [30],
    "open, pausing": [30],
    "just closed": [30],
    "closed, then open": [15, 25],
}
_OPEN = {"open", "open, pausing", "closed, then open"}


class _Input(FrameProcessor):
    """A transport's input. Like pipecat's, it still sends audio after the EndFrame:
    here once ``late_after`` is set, so that none of it can overtake the EndFrame."""

    def __init__(self, late_after: asyncio.Event | None = None):
        super().__init__()
        self.started = asyncio.Event()
        self._late_after = late_after

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self.started.set()
        elif isinstance(frame, EndFrame) and self._late_after is not None:
            await self._late_after.wait()
            for _ in range(20):
                await self.push_frame(_audio(ME))


class _Seen(FrameProcessor):
    """Everything that leaves the VAD downstream, in order."""

    def __init__(self):
        super().__init__()
        self.order: list[str] = []
        self.ended = asyncio.Event()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        for cls, name in (
            (InputAudioRawFrame, "audio"),
            (VADUserStartedSpeakingFrame, "start"),
            (VADUserStoppedSpeakingFrame, "stop"),
            (EndFrame, "end"),
            (CancelFrame, "cancel"),
        ):
            if isinstance(frame, cls) and direction == FrameDirection.DOWNSTREAM:
                self.order.append(name)
        await self.push_frame(frame, direction)
        if isinstance(frame, EndFrame):
            self.ended.set()
            await asyncio.sleep(0.02)  # time for the late audio to get here


async def _finish(task: PipelineTask, run: asyncio.Task, end: str) -> None:
    if end == "cancel":
        await task.cancel()
    else:
        await task.stop_when_done()
    await asyncio.wait_for(run, 20)


# --- the VAD processor alone -------------------------------------------------


@pytest.mark.parametrize("end", ["end", "cancel"])
@pytest.mark.parametrize("speech", list(_SPEECH))
def test_each_start_gets_one_stop_ahead_of_the_end(speech, end):
    async def _main():
        seen = _Seen()
        source = _Input(late_after=seen.ended)
        vad = RecorderVADProcessor(vad_analyzer=_LoudnessVAD())
        task = PipelineTask(Pipeline([source, vad, seen]), idle_timeout_secs=None)
        run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
        await asyncio.wait_for(source.started.wait(), 10)
        for loud in _SPEECH[speech]:
            await source.push_frame(_audio(ME * loud))
        if end == "cancel":  # it overtakes queued audio; an EndFrame does not
            await _until(lambda: seen.order.count("audio") == len(_SPEECH[speech]))
            await asyncio.sleep(0.05)
        await _finish(task, run, end)
        return seen.order

    order = asyncio.run(_main())
    segments = len(_LINES[speech])
    cut_off = end == "cancel" and speech in _OPEN
    assert order[-1] == end
    assert order.count("audio") == len(_SPEECH[speech])  # none missing, none late
    turns = [name for name in order if name in ("start", "stop")]
    assert turns == (["start", "stop"] * segments)[: 2 * segments - cut_off]
    if end == "end" and speech in _OPEN:
        assert order[-3:] == ["audio", "stop", "end"]


async def _until(condition, seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("found", ["start", "stop"])
def test_audio_still_being_analysed_at_the_end_adds_no_vad_frame(found):
    """Audio is analysed on another task than the one that handles the EndFrame."""
    entered, release = threading.Event(), threading.Event()

    class _Slow(_LoudnessVAD):
        block = False

        def voice_confidence(self, buffer):
            if self.block:
                entered.set()
                release.wait(10)
            return super().voice_confidence(buffer)

    async def _main():
        analyzer = _Slow()
        analyzer.set_sample_rate(RATE)
        vad = RecorderVADProcessor(vad_analyzer=analyzer)
        pushed: list[Frame] = []

        async def _push(frame, direction=FrameDirection.DOWNSTREAM):
            if direction == FrameDirection.DOWNSTREAM:
                pushed.append(frame)

        vad.push_frame = _push
        # One more chunk of the same confirms the start, or the stop.
        before = [1] * 9 if found == "start" else [1] * 20 + [0] * 9
        for loud in before:
            await vad.process_frame(_audio(ME * loud), FrameDirection.DOWNSTREAM)
        analyzer.block = True
        late = asyncio.create_task(
            vad.process_frame(
                _audio(ME if found == "start" else 0), FrameDirection.DOWNSTREAM
            )
        )
        await asyncio.to_thread(entered.wait, 10)
        await vad.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
        release.set()
        await late
        return [
            type(f).__name__
            for f in pushed
            if not isinstance(f, (InputAudioRawFrame, UserSpeakingFrame))
        ]

    names = asyncio.run(_main())
    assert names == (
        ["EndFrame"]
        if found == "start"
        else ["VADUserStartedSpeakingFrame", "VADUserStoppedSpeakingFrame", "EndFrame"]
    )


@pytest.mark.parametrize("resumes", [False, True])
def test_speech_that_the_idle_timer_ended_is_not_ended_again(resumes):
    async def _main():
        seen = _Seen()
        source = _Input(late_after=seen.ended)
        vad = RecorderVADProcessor(vad_analyzer=_LoudnessVAD(), audio_idle_timeout=0.05)
        task = PipelineTask(Pipeline([source, vad, seen]), idle_timeout_secs=None)
        run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
        await asyncio.wait_for(source.started.wait(), 10)
        for _ in range(20):
            await source.push_frame(_audio(ME))
        await _until(lambda: "stop" in seen.order)
        if resumes:
            await source.push_frame(_audio(ME))
            await _until(lambda: seen.order.count("start") == 2)
        await _finish(task, run, "end")
        return [name for name in seen.order if name != "audio"]

    assert asyncio.run(_main()) == ["start", "stop"] * (1 + resumes) + ["end"]


# --- every STT service, through the recorder's own pipelines -------------------


class _Scene:
    """Fake decoders for all services. Each answers with what it heard."""

    def __init__(self, monkeypatch):
        self.answer_after = 0.03
        self.commands: list[str] = []
        self._patch = monkeypatch
        self._url = ""

    def service(self, name: str, *, stamp: bool = False):
        return getattr(self, f"_{name}")(stamp)

    def _mlx(self, stamp):
        from onoats.stt.whisper_service import RecorderWhisperSTTServiceMLX as cls

        def transcribe(audio, **_kwargs):
            return self._decoded((audio * 32768).round().astype("int16").tobytes())

        module = types.ModuleType("mlx_whisper")
        module.transcribe = transcribe
        self._patch.setitem(sys.modules, "mlx_whisper", module)
        settings = cls.Settings(model="org/model", language="en")
        return cls(settings=settings, stamp_segment_samples=stamp)

    def _decoded(self, pcm):
        text = _heard(pcm)
        segments = [{"text": text, "no_speech_prob": 0.0}] if text else []
        return {"segments": segments}

    def _cpu(self, stamp):
        assert not stamp
        from onoats.stt.whisper_service import RecorderWhisperSTTService as cls

        scene = self

        class _Model:
            def transcribe(self, audio, **_kwargs):
                pcm = (audio * 32768).round().astype("int16").tobytes()
                found = scene._decoded(pcm)["segments"]
                return [types.SimpleNamespace(**s) for s in found], None

        self._patch.setattr(cls, "_load", lambda service: None)
        service = cls(settings=cls.Settings(model="tiny.en", language="en"))
        service._model = _Model()
        return service

    def _websocket(self, stamp):
        from stt_server import protocol as P

        from onoats.stt import websocket_stt_service as module

        class _Client:
            def __init__(self, **_kwargs):
                self._events: asyncio.Queue = asyncio.Queue()
                self._sent = bytearray()

            async def connect(self):
                return {"backend": {"name": "test", "model": "test-model"}}

            async def update_session(self, **_kwargs):
                await self._events.put({"type": P.EVT_SESSION_UPDATED})

            async def events(self):
                while (event := await self._events.get()) is not None:
                    yield event

            async def send_audio(self, data):
                self._sent += data

            async def commit(self):
                text, self._sent = _heard_in_wav(bytes(self._sent)), bytearray()
                await self._events.put(
                    {"type": P.EVT_TRANSCRIPT_COMPLETED, "transcript": text}
                )

            async def cancel(self):
                pass

            async def close_session(self):
                await self._events.put({"type": P.EVT_SESSION_CLOSED})

            async def close(self):
                await self._events.put(None)

        self._patch.setattr(module, "TranscriptionClient", _Client)
        return module.WebSocketSTTService(
            socket_path="/tmp/onoats-test.sock", stamp_segment_samples=stamp
        )

    def _deepgram(self, stamp):
        if stamp:
            from onoats.stt.deepgram_stamped import (
                RecorderDeepgramSegmentedSTTService as cls,
            )

            return cls(
                api_key="k" * 40,
                base_url=self._url,
                settings=cls.Settings(model="nova-3", language="en"),
                stamp_segment_samples=True,
            )
        from onoats.stt.deepgram_service import RecorderDeepgramSTTService as cls

        service = cls(
            api_key="k" * 40, settings=cls.Settings(model="nova-3", language="en")
        )
        service._url = self._url.replace("http", "ws", 1) + "/v1/listen"
        return service

    async def _request(self, request):
        text = _heard_in_wav(await request.read())
        await asyncio.sleep(self.answer_after)
        channel = {"alternatives": [{"transcript": text}]}
        return web.json_response({"results": {"channels": [channel]}})

    async def _stream(self, request):
        """Deepgram's live stream: ``Finalize`` and ``CloseStream`` both return what
        was said since the last result, the first one marked ``from_finalize``."""
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        said = bytearray()

        async def _result(*, from_finalize):
            text = _heard(bytes(said))
            said.clear()
            await asyncio.sleep(self.answer_after)
            channel = {"alternatives": [{"transcript": text}]}
            await ws.send_json(
                {
                    "type": "Results",
                    "is_final": True,
                    "from_finalize": from_finalize,
                    "channel": channel,
                }
            )

        async for message in ws:
            if isinstance(message.data, bytes):
                said += message.data
                continue
            command = json.loads(message.data)["type"]
            if command == "KeepAlive":
                continue
            self.commands.append(command)
            if self.answer_after < 60:
                await _result(from_finalize=command == "Finalize")
            if command == "CloseStream":
                break
        return ws

    @asynccontextmanager
    async def serving(self):
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/v1/listen", self._stream)
        app.router.add_post("/{tail:.*}", self._request)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self._url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        try:
            yield
        finally:
            await runner.cleanup()


@pytest.fixture
def scene(monkeypatch):
    for scheme in ("http", "https", "ws", "wss", "socks", "all", "no"):
        monkeypatch.delenv(f"{scheme}_proxy", raising=False)
        monkeypatch.delenv(f"{scheme}_proxy".upper(), raising=False)
    for flag in ("ONOATS_AUDIO_DUMP", "ONOATS_SMART_TURN_SHADOW"):
        monkeypatch.delenv(flag, raising=False)
    return _Scene(monkeypatch)


class _Transport:
    def __init__(self):
        self.source = _Input()

    def input(self):
        return self.source


def _vad() -> RecorderVADProcessor:
    return RecorderVADProcessor(vad_analyzer=_LoudnessVAD())


class _Session:
    """One recording through ``dual``'s or ``bot-single``'s own pipeline."""

    def __init__(self, scene, tmp_path, name, builder, diarization, diarizer=None):
        from onoats.processors.transcript_buffer import TranscriptBuffer

        self.lines: list[tuple] = []
        self.dual = builder == "dual"
        self.arms = {ME: _Transport()}
        buffer = TranscriptBuffer(
            data_dir=tmp_path,
            track_vad_gaps=not self.dual,
            use_frame_source=self.dual,
            on_transcript=lambda *line: self.lines.append(line),
        )

        async def _never():
            raise AssertionError("no silence timeout belongs in this test")

        if not self.dual:
            from onoats.__main__ import _build_pipeline
            from onoats.processors.silence_detector import SilenceDetector

            self.detector = SilenceDetector(on_silence_timeout=_never)
            self.stt = scene.service(name)
            pipeline = _build_pipeline(
                self.arms[ME], _vad(), self.stt, buffer, self.detector
            )
        else:
            from test_dual_socket_source import _stub_factory

            from onoats.dual import _build_dual_pipeline
            from onoats.processors.dual_silence_detector import DualSilenceDetector

            self.arms[THEM] = _Transport()
            self.detector = DualSilenceDetector(on_silence_timeout=_never)
            self.stt = scene.service(name)
            self.stamped = scene.service(name, stamp=diarization)
            pipeline = _build_dual_pipeline(
                self.arms[ME],
                self.arms[THEM],
                _vad(),
                _vad(),
                self.stt,
                self.stamped,
                buffer,
                self.detector,
                call_id="open-at-stop",
                diarization=diarization,
                diarizer_factory=(diarizer or _stub_factory) if diarization else None,
            )
        self.task = PipelineTask(pipeline, idle_timeout_secs=None)

    async def __aenter__(self):
        self.run = asyncio.create_task(
            PipelineRunner(handle_sigint=False).run(self.task)
        )
        for arm in self.arms.values():
            await asyncio.wait_for(arm.source.started.wait(), 10)
        await asyncio.sleep(0.05)  # the services connect
        return self

    async def say(self, speech):
        for value, arm in self.arms.items():
            for loud in _SPEECH[speech]:
                await arm.source.push_frame(_audio(value * loud))

    async def __aexit__(self, *_exc):
        if not self.run.done():
            await self.task.cancel()
            await asyncio.wait_for(self.run, 20)

    def side(self, value) -> list[tuple]:
        source = {ME: "me", THEM: "them"}[value] if self.dual else None
        return [line for line in self.lines if line[1] == source]


_CASES = [
    ("mlx", "dual", False),
    ("mlx", "dual", True),
    ("mlx", "single", False),
    ("cpu", "dual", False),
    ("cpu", "single", False),
    ("websocket", "dual", False),
    ("websocket", "dual", True),
    ("websocket", "single", False),
    ("deepgram", "dual", False),
    ("deepgram", "dual", True),
    ("deepgram", "single", False),
]


@pytest.mark.parametrize("end", ["end", "cancel"])
@pytest.mark.parametrize("speech", list(_SPEECH))
@pytest.mark.parametrize("name, builder, diarization", _CASES)
def test_speech_open_at_stop_is_transcribed_once_and_in_full(
    scene, tmp_path, name, builder, diarization, speech, end
):
    """Both sides of the recording. The text of a line is what the decoder heard."""
    if name in ("mlx", "cpu"):
        pytest.importorskip("faster_whisper")
    chunks_of_lines = list(_LINES[speech])
    if end == "cancel" and speech in _OPEN:
        chunks_of_lines.pop()  # a cancel transcribes nothing more

    async def _main():
        async with scene.serving():
            async with _Session(scene, tmp_path, name, builder, diarization) as session:
                await session.say(speech)
                if end == "cancel":  # it overtakes the audio and the answers that wait
                    await asyncio.sleep(0.3)
                    due = len(chunks_of_lines)
                    await _until(
                        lambda: all(len(session.side(v)) >= due for v in session.arms)
                    )
                await _finish(session.task, session.run, end)
        return session

    session = asyncio.run(_main())
    for value in session.arms:
        lines = [f"{value}:{chunks * CHUNK}" for chunks in chunks_of_lines]
        side = session.side(value)
        assert [line[0].strip() for line in side] == lines
        labels = ("S1",) if diarization and value == THEM else ()
        assert [line[2] for line in side] == [labels] * len(lines)
    if end == "end":
        speaking = session.detector._speaking
        assert not (any(speaking.values()) if session.dual else speaking)


# --- what is said stays out of the run log -------------------------------------


@pytest.fixture
def log(monkeypatch):
    """Every record as a sink prints it, after a Start with no secret to mask."""
    from loguru import logger

    import onoats.__main__  # noqa: F401 - its import removes every sink
    from onoats import runtime
    from onoats.config import OnoatsConfig

    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.setattr(runtime, "_log_secrets", set())
    logger.configure(patcher=lambda record: None)
    runtime.RecorderSessionConfig.capture(OnoatsConfig(raw={}))
    assert not runtime._log_secrets
    seen: list[str] = []
    sink = logger.add(lambda message: seen.append(str(message)), level=0)
    yield seen
    logger.remove(sink)
    logger.configure(patcher=lambda record: None)


@pytest.mark.parametrize("name, builder, diarization", _CASES)
def test_no_log_record_holds_what_was_said(
    scene, tmp_path, log, name, builder, diarization
):
    """TRACE included. A pipecat that words its records differently fails here."""
    if name in ("mlx", "cpu"):
        pytest.importorskip("faster_whisper")

    async def _main():
        async with scene.serving():
            async with _Session(scene, tmp_path, name, builder, diarization) as session:
                await session.say("closed, then open")
                await _finish(session.task, session.run, "end")
        return session

    said = {line[0].strip() for line in asyncio.run(_main()).lines}
    assert said >= {f"{ME}:{15 * CHUNK}", f"{ME}:{25 * CHUNK}"}
    assert any("TranscriptionFrame" in record for record in log)
    assert [record for record in log if any(text in record for text in said)] == []


@pytest.mark.parametrize("words", ["Yes.", "a [b], language: c] d", "two\nlines", ""])
def test_a_record_keeps_a_character_count_in_place_of_the_words(log, words):
    from loguru import logger
    from pipecat.frames.frames import (
        InterimTranscriptionFrame,
        OutputTransportMessageFrame,
    )

    count = f"[{len(words)} chars]"
    logger.debug(f"Transcription: [{words}]")
    assert f"Transcription: {count}\n" in log.pop()
    for cls in (TranscriptionFrame, InterimTranscriptionFrame):
        frame = cls(words, "me", "2026-12-24T00:00:00Z")
        logger.trace("Pushing {} downstream from {} to {}", frame, "a", "b")
        record = log.pop()
        assert f"text: {count}, language: None, timestamp: 2026" in record
        assert record.endswith("downstream from a to b\n")
    logger.trace("Pushing {} upstream", OutputTransportMessageFrame({"text": words}))
    assert "(message: [" in log[-1] and log.pop().endswith(" chars]) upstream\n")
    logger.warning(f"stt#0: received non-JSON message: {{{words}")
    assert f"received non-JSON message: [{len(words) + 1} chars]\n" in log.pop()


@pytest.mark.parametrize(
    "message",
    [
        "TranscriptBuffer: utterance recorded (12 chars)",
        "Transcription: none",
        "Switching STT model to: [nova-3]",
        "context: [a], language: en",
        "refused (message: no credit)",
        "Transcription: [a] and more",
    ],
)
def test_other_records_are_left_as_they_are(log, message):
    from loguru import logger

    logger.debug(message)
    assert log.pop().endswith(f"{message}\n")


# --- streaming Deepgram: the last words, and how long a Stop waits for them -----


@pytest.mark.parametrize(
    "speech, answer_after, waits",
    [
        ("none", 0.03, False),
        ("open", 0.3, True),  # slow, but in time
        ("open", 60, True),  # no answer at all
        ("just closed", 0.3, True),
        ("closed, then open", 0.3, True),  # the first answer is late as well
    ],
)
def test_a_stop_waits_for_deepgrams_last_words_and_no_longer(
    monkeypatch, scene, tmp_path, speech, answer_after, waits
):
    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "LAST_WORDS_SEC", 2.0)
    scene.answer_after = answer_after
    took = 0.0

    async def _main():
        nonlocal took
        async with scene.serving():
            async with _Session(scene, tmp_path, "deepgram", "single", False) as s:
                await s.say(speech)
                began = time.monotonic()
                await s.task.stop_when_done()
                await _until(lambda: "CloseStream" in scene.commands)
                took = time.monotonic() - began
                await asyncio.wait_for(s.run, 20)
        return s

    session = asyncio.run(_main())
    answered = answer_after < 60
    lines = [f"{ME}:{n * CHUNK}" for n in _LINES[speech]] if answered else []
    assert [line[0] for line in session.side(ME)] == lines
    assert scene.commands == ["Finalize"] * len(_LINES[speech]) + ["CloseStream"]
    if waits:
        assert took >= (0.3 if answered else 1.9)
    assert took < (0.3 if not waits else 1.8 if answered else 4.0)


@pytest.mark.parametrize("answered", [True, False])
def test_a_stop_long_after_the_last_speech_does_not_wait(
    monkeypatch, scene, tmp_path, answered
):
    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "LAST_WORDS_SEC", 5.0 if answered else 0.1)
    scene.answer_after = 0.01 if answered else 60

    async def _main():
        async with scene.serving():
            async with _Session(scene, tmp_path, "deepgram", "single", False) as s:
                await s.say("just closed")
                if answered:
                    await _until(lambda: s.lines)
                else:
                    await _until(lambda: scene.commands)
                    await asyncio.sleep(0.2)
                began = time.monotonic()
                await _finish(s.task, s.run, "end")
                return time.monotonic() - began

    assert asyncio.run(_main()) < 2.0


# --- the same wait, over every order of requests, answers and Stop ---------------

LIMIT = 2.0  # LAST_WORDS_SEC
_ANSWERS = {"at once": 0.1, "after the next request": 0.93, "late": 2.2, "never": None}
# How long sending the last request takes, and whether it is sent in the end. pipecat
# drops a connection on which a send stalls for 5 s.
_SENDS = {
    "at once": (0.0, True),
    "slow": (2.5, True),
    "fails": (0.0, False),
    "stalls": (5.0, False),
}


class _Clock(selectors.DefaultSelector):
    """Time that jumps to the next timer, so a wait costs nothing and is exact."""

    now = 1000.0

    def select(self, timeout=None):
        found = super().select(0 if timeout else timeout)
        if not found and timeout:
            self.now += timeout
        return found


def _run_on_a_fast_clock(coroutine):
    def _loop():
        clock = _Clock()
        loop = asyncio.SelectorEventLoop(clock)
        loop.time = lambda: clock.now
        return loop

    with asyncio.Runner(loop_factory=_loop) as runner:
        return runner.run(coroutine)


class _Connection:
    """The client's end of one connection to Deepgram."""

    response = None

    def __init__(self):
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._closed = asyncio.Event()
        self.finalize = _SENDS["at once"]

    @property
    def state(self):
        return State.CLOSED if self._closed.is_set() else State.OPEN

    async def send(self, message):
        if "Finalize" not in message:
            return
        takes, is_sent = self.finalize
        await asyncio.sleep(takes)
        if not is_sent:
            self.drop()
            raise ConnectionError("the send failed")

    async def ping(self):
        pass

    async def close(self):
        self.drop()

    async def wait_closed(self):
        await self._closed.wait()

    def drop(self):
        self._closed.set()
        self._inbox.put_nowait(None)

    def answer(self, text):
        channel = {"alternatives": [{"transcript": text}]}
        message = {"type": "Results", "is_final": True, "from_finalize": True}
        self._inbox.put_nowait(json.dumps(message | {"channel": channel}))

    async def __aiter__(self):
        while (message := await self._inbox.get()) is not None:
            yield message


class _LiveStream:
    """The real service in a pipeline, on scripted connections."""

    def __init__(self):
        from onoats.stt.deepgram_service import RecorderDeepgramSTTService as cls

        async def _slowly(text, _type):
            """A wait that ended on the answer alone would cancel the push here."""
            await asyncio.sleep(0.001)
            return text

        self.stt = cls(
            api_key="k" * 40,
            settings=cls.Settings(model="nova-3", language="en"),
            text_transforms=[("*", _slowly)],
        )
        self.stt._websocket_connect = self._connect
        self.connections: list[_Connection] = []
        self.refuse: Exception | None = None
        self.ended_at = None
        self.pushed: list[tuple[str, bool]] = []  # text, and is it marked as the last
        self.source = _Input()
        stream = self

        class _Sink(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TranscriptionFrame):
                    stream.pushed.append((frame.text, frame.finalized))
                elif isinstance(frame, TranscriptionFinalizedFrame):
                    stream.pushed.append(("", True))
                elif isinstance(frame, EndFrame):
                    stream.ended_at = asyncio.get_running_loop().time()
                await self.push_frame(frame, direction)

        self.task = PipelineTask(
            Pipeline([self.source, self.stt, _Sink()]), idle_timeout_secs=None
        )

    async def _connect(self, _uri, **_kwargs):
        if self.refuse is not None:
            raise self.refuse
        self.connections.append(_Connection())
        return self.connections[-1]

    async def __aenter__(self):
        self.run = asyncio.create_task(
            PipelineRunner(handle_sigint=False).run(self.task)
        )
        await self.source.started.wait()
        return self

    async def __aexit__(self, *_exc):
        if not self.run.done():
            await self.task.cancel()
        await self.run

    async def speech(self, *, ends: bool):
        cls = VADUserStoppedSpeakingFrame if ends else VADUserStartedSpeakingFrame
        await self.source.push_frame(cls())


def _answered(gap, delays, dropped_after, send):
    """When each request is made, when it is on its way, when its answer arrives (None
    if it does not) and when the connection drops.

    Deepgram answers the requests on one connection in their order, so a slow answer
    holds up the next one. A drop loses what is still due on that connection.
    """
    made = [1.0 + gap * i for i in range(len(delays))]
    takes, is_sent = _SENDS[send]
    sent = [*made[:-1], made[-1] + takes]
    if not is_sent:
        drop = sent[-1]
    else:
        drop = math.inf if dropped_after is None else sent[dropped_after] + 0.25
    arrives: list[float | None] = []
    for asked, at, delay in zip(made, sent, delays, strict=True):
        earlier = [t for t in arrives if t and (t < drop) == (asked < drop)]
        due = max([at + (delay or 0), *(t + 0.01 for t in earlier)])
        unsent = asked == made[-1] and not is_sent
        lost = delay is None or unsent or asked < drop < due
        arrives.append(None if lost else due)
    return made, sent, arrives, drop


def _stop_ends(made, sent, arrives, drop, stop, is_sent) -> float:
    """The contract: once every request on the last one's connection is answered, and
    else at the limit, which runs from the end of the last send that worked. An
    ``EndFrame`` never overtakes a send."""
    worked = sent if is_sent else sent[:-1]
    limit = worked[-1] + LIMIT if worked else 0.0
    asked = [t for at, t in zip(made, arrives) if (at < drop) == (made[-1] < drop)]
    answered = limit if None in asked else min(max(asked), limit)
    return max(stop, sent[-1], answered)


def _marked(made, answers):
    """Which answers pipecat marks as the last: the first one after a request, unless
    new speech has begun since."""
    asked = False
    marks = []
    events = [(at - 0.15, False) for at in made] + [(at, True) for at in made]
    for at, what in sorted(events + [(t, None) for t in answers]):
        if what is None:
            marks.append(asked)
            asked = False
        else:
            asked = what
    return marks


async def _play(events):
    loop = asyncio.get_running_loop()
    async with _LiveStream() as stream:
        began = loop.time()
        for at, what, detail in events:
            await asyncio.sleep(began + at - loop.time())
            if what == "start":
                await stream.speech(ends=False)
            elif what == "request":
                stream.connections[-1].finalize = _SENDS[detail]
                await stream.speech(ends=True)
            elif what == "drop":
                stream.connections[-1].drop()
            elif what == "answer":
                stream.connections[-1].answer(detail)
            else:
                await stream.task.queue_frame(EndFrame())
        await stream.run
        return stream.pushed, stream.ended_at - began


@pytest.mark.filterwarnings("ignore:`Pipeline(Task|Runner)` is:DeprecationWarning")
@pytest.mark.parametrize(
    "requests, send, gap, cases",  # gap: between two requests
    [
        (1, "at once", 0.5, 80),
        (1, "slow", 0.5, 80),
        (1, "fails", 0.5, 5),
        (1, "stalls", 0.5, 5),
        (2, "at once", 0.5, 960),
        (2, "at once", 2.05, 960),
        (2, "slow", 0.5, 240),
        (2, "slow", 2.05, 240),
        (2, "fails", 0.5, 20),
        (2, "fails", 2.05, 20),
        (2, "stalls", 0.5, 20),
        (2, "stalls", 2.05, 20),
        (3, "at once", 0.5, 2560),
        (3, "at once", 2.05, 2560),
    ],
)
def test_a_stop_ends_early_only_when_every_request_is_answered(
    monkeypatch, requests, send, gap, cases
):
    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "LAST_WORDS_SEC", LIMIT)
    words = ["one", "two", "three"][:requests]
    is_sent = _SENDS[send][1]
    answers = [list(_ANSWERS)] * requests
    kinds = itertools.product([True, False], repeat=requests)
    drops = [None, *range(requests)]
    if requests == 3:
        kinds = [(True,) * 3, (True, False, True)]
    elif not is_sent:  # no answer to it, and the send itself drops the connection
        answers[-1] = ["never"]
        drops = [None]
    if send != "at once" and (requests == 2 or not is_sent):
        kinds = [(True,) * requests]

    async def _all():
        count = 0
        for case in itertools.product(
            itertools.product(*answers),
            kinds,
            drops,  # the connection drops after this request
            [0.0, 0.3, 1.5, 2.1, 10.0],  # the Stop, after the last request
        ):
            when, spoken, dropped_after, stop_after = case
            texts = [w if has_text else "" for w, has_text in zip(words, spoken)]
            made, sent, arrives, drop = _answered(
                gap, [_ANSWERS[name] for name in when], dropped_after, send
            )
            stop = made[-1] + stop_after
            end = _stop_ends(made, sent, arrives, drop, stop, is_sent)
            events = [(at - 0.15, "start", None) for at in made]
            events += [(at, "request", "at once") for at in made[:-1]]
            events += [(made[-1], "request", send), (stop, "stop", None)]
            events += [(t, "answer", w) for t, w in zip(arrives, texts) if t]
            if is_sent and drop < end:
                events.append((drop, "drop", None))
            pushed, ended = await _play(sorted(events, key=lambda e: e[0]))
            assert ended == pytest.approx(end, abs=0.005), case
            heard = [(t, w) for t, w in zip(arrives, texts) if t and t <= end]
            marks = _marked(made, [t for t, _ in heard])
            # An answer without words gives a frame only if it is marked.
            expected = [(w, m) for (_, w), m in zip(heard, marks) if w or m]
            assert pushed == expected, case
            count += 1
        return count

    assert _run_on_a_fast_clock(_all()) == cases


def test_a_late_answer_during_new_speech_is_not_marked_as_the_last():
    async def _main():
        async with _LiveStream() as stream:
            for ends in (True, False, True, False):  # both answers are due
                await stream.speech(ends=ends)
            await asyncio.sleep(0.1)
            for text in ("one", "two"):
                stream.connections[0].answer(text)
            await asyncio.sleep(0.1)
            return stream.pushed

    assert _run_on_a_fast_clock(_main()) == [("one", False), ("two", False)]


@pytest.mark.parametrize(
    "trouble, took",
    [
        ("the send fails", 0),  # nothing was asked, so no answer can come
        ("the send fails, the next request is answered", 0.1),
        ("a drop, then a permanent refusal", LIMIT),
        ("a drop, then no answer to the handshake", LIMIT),
        ("a cancel during the wait", LIMIT),  # pipecat runs it after the EndFrame
    ],
)
def test_trouble_with_the_connection_never_holds_a_stop_past_the_limit(
    monkeypatch, trouble, took
):
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "LAST_WORDS_SEC", LIMIT)

    async def _main():
        loop = asyncio.get_running_loop()
        async with _LiveStream() as stream:
            first = stream.connections[0]
            if "send" in trouble:
                first.finalize = _SENDS["fails"]
            await stream.speech(ends=True)
            await asyncio.sleep(0)
            if "refusal" in trouble:
                stream.refuse = InvalidStatus(Response(401, "Unauthorized", Headers()))
            elif "handshake" in trouble:
                stream.stt._websocket_connect = lambda *_a, **_k: asyncio.sleep(3600)
            if "drop" in trouble:
                first.drop()
            if "answered" in trouble:
                await asyncio.sleep(0.5)
                await stream.speech(ends=True)
                loop.call_later(0.1, stream.connections[1].answer, "last")
            began = loop.time()
            await stream.task.queue_frame(EndFrame())
            if "cancel" in trouble:
                await asyncio.sleep(0.3)
                await stream.task.cancel()
            await stream.run
            if "refusal" in trouble:
                assert not stream.stt.is_usable
            return loop.time() - began, [text for text, _ in stream.pushed]

    ended, lines = _run_on_a_fast_clock(_main())
    assert ended == pytest.approx(took, abs=0.01)
    assert lines == (["last"] if "answered" in trouble else [])


def test_open_speech_stays_inside_the_limit_that_diarized_deepgram_has_at_stop(
    scene, tmp_path
):
    scene.answer_after = 60

    async def _main():
        async with scene.serving():
            async with _Session(scene, tmp_path, "deepgram", "dual", True) as s:
                s.stamped._stop_drain_sec = 0.5
                await s.arms[THEM].source.push_frame(_audio(0))
                for _ in range(30):
                    await s.arms[THEM].source.push_frame(_audio(THEM))
                began = time.monotonic()
                await _finish(s.task, s.run, "end")
                return s, time.monotonic() - began

    session, took = asyncio.run(_main())
    assert session.lines == []
    assert 0.5 <= took < 4.0
