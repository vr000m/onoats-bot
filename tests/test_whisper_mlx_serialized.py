"""Two Whisper services must never decode at the same time (MLX is not safe there)."""

from __future__ import annotations

import asyncio
import itertools
import sys
import threading
import time
import types

import pytest
from pipecat.frames.frames import (
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameProcessor

from onoats import runtime
from onoats._event_loop import run_bounded_event_loop
from onoats.config import OnoatsConfig
from onoats.stt.whisper_mlx import serialize_mlx_whisper


class _Decoder:
    """Stands in for ``mlx_whisper.transcribe`` and records overlapping calls."""

    def __init__(self) -> None:
        self.calls = self.running = self.peak = 0
        self._lock = threading.Lock()

    def __call__(self, audio, **kwargs):
        with self._lock:
            self.calls += 1
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.05)
        with self._lock:
            self.running -= 1
        if audio is None:
            raise ValueError("bad audio")
        return {"segments": [{"text": "hi", "no_speech_prob": 0.0}]}


@pytest.fixture
def fake_mlx(monkeypatch):
    decoder = _Decoder()
    module = types.ModuleType("mlx_whisper")
    module.transcribe = lambda audio, **kwargs: decoder(audio, **kwargs)
    monkeypatch.setitem(sys.modules, "mlx_whisper", module)
    return module, decoder


def _call_from_threads(module, count: int) -> None:
    threads = [
        threading.Thread(target=module.transcribe, args=(b"",), daemon=True)
        for _ in range(count)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not any(t.is_alive() for t in threads)


def test_calls_overlap_without_the_lock(fake_mlx):
    """The harness can see an overlap, so the test below is not vacuous."""
    module, decoder = fake_mlx
    _call_from_threads(module, 3)
    assert decoder.peak > 1


def test_calls_never_overlap(fake_mlx):
    module, decoder = fake_mlx
    serialize_mlx_whisper()
    _call_from_threads(module, 3)
    assert (decoder.calls, decoder.peak) == (3, 1)


def test_repeating_it_does_not_wrap_twice(fake_mlx):
    """A second wrap would take the lock twice in one thread and hang."""
    module, _ = fake_mlx
    serialize_mlx_whisper()
    once = module.transcribe
    serialize_mlx_whisper()
    assert module.transcribe is once


def test_a_failed_decode_releases_the_lock(fake_mlx):
    module, _ = fake_mlx
    serialize_mlx_whisper()
    with pytest.raises(ValueError, match="bad audio"):
        module.transcribe(None)
    _call_from_threads(module, 1)


async def _recorder_services(monkeypatch):
    """The real pipecat class, built as the recorder builds it for each side."""
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    monkeypatch.setenv("STT_SERVICE", "whisper")
    cfg = OnoatsConfig(raw={})
    services = [
        (await runtime._create_stt_service(config=cfg)).service for _ in range(2)
    ]
    assert {type(s).__name__ for s in services} == {"WhisperSTTServiceMLX"}
    return services


async def _decode(service):
    return [f async for f in service.run_stt(b"\0\0" * 1600)]


def test_the_recorders_two_services_never_decode_together(fake_mlx, monkeypatch):
    _, decoder = fake_mlx

    async def both():
        services = await _recorder_services(monkeypatch)
        await asyncio.gather(*(_decode(s) for s in services))

    asyncio.run(both())
    assert (decoder.calls, decoder.peak) == (2, 1)


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def test_a_queued_decode_does_not_turn_a_clean_exit_into_a_forced_one(
    fake_mlx, monkeypatch
):
    """Each decode fits the executor's one-second budget; two in a row do not."""
    module, _ = fake_mlx
    started = []

    def slow(audio, **kwargs):
        started.append(audio)
        time.sleep(0.6)
        return {"segments": []}

    module.transcribe = slow
    exits = []

    async def session():
        services = await _recorder_services(monkeypatch)
        session.decodes = [asyncio.create_task(_decode(s)) for s in services]
        await _until(lambda: started)
        await asyncio.sleep(0.05)
        return 0

    rc = run_bounded_event_loop(
        session(),
        cancel_timeout=2.0,
        hard_exit=exits.append,
        on_cleanup_failure=lambda: None,
    )
    assert (rc, exits, len(started)) == (0, [], 1)


class _Side:
    """One recorder side: a real pipeline around one real Whisper service."""

    def __init__(self, service, level: int) -> None:
        self.level = level
        self.texts: list[str] = []
        side = self

        class Collect(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TranscriptionFrame):
                    side.texts.append(frame.text.strip())
                await self.push_frame(frame, direction)

        self.task = PipelineTask(
            Pipeline([service, Collect()]),
            params=PipelineParams(audio_in_sample_rate=16000),
        )
        self.run = asyncio.create_task(
            PipelineRunner(handle_sigint=False).run(self.task)
        )

    async def speak(self) -> None:
        audio = self.level.to_bytes(2, "little") * 1600
        await self.task.queue_frames(
            [
                VADUserStartedSpeakingFrame(),
                InputAudioRawFrame(audio=audio, sample_rate=16000, num_channels=1),
                VADUserStoppedSpeakingFrame(),
            ]
        )

    async def stop(self, how: str) -> None:
        if how == "graceful":
            await self.task.stop_when_done()
        elif how == "cancelled":
            await self.task.cancel()
            await asyncio.wait_for(self.run, 5)


A, B = 8192, 16384  # each side's audio level, which names its decodes


@pytest.mark.parametrize(
    ("a_decode", "stop", "scope"),
    itertools.product(
        ["idle", "running", "queued"],
        ["none", "graceful", "cancelled"],
        ["one", "both"],
    ),
)
def test_only_a_cancelled_queued_decode_is_dropped(
    fake_mlx, monkeypatch, a_decode, stop, scope
):
    """Decode state x how the session stops x whether one side stops or both.

    Side B always has a segment: it holds the lock, or waits for A's decode.
    A decode is dropped only when it was still waiting and its own side was
    cancelled; every other segment is decoded, and delivered unless cancelled.
    """
    module, _ = fake_mlx
    first, second = (A, B) if a_decode == "running" else (B, A)
    release = threading.Event()
    asked, started = [], []

    def level_of(audio) -> int:
        return round(float(abs(audio).max()) * 32768)

    def gated(audio, **kwargs):
        started.append(level_of(audio))
        assert release.wait(5)
        text = str(level_of(audio))
        return {"segments": [{"text": text, "no_speech_prob": 0.0}]}

    module.transcribe = gated

    async def session():
        services = await _recorder_services(monkeypatch)
        transcribe = module.transcribe

        def noted(audio, **kwargs):
            asked.append(level_of(audio))
            return transcribe(audio, **kwargs)

        module.transcribe = noted
        a, b = _Side(services[0], A), _Side(services[1], B)
        sides = {A: a, B: b}
        try:
            await sides[first].speak()
            await _until(lambda: started == [first])
            if a_decode != "idle":
                await sides[second].speak()
                await _until(lambda: asked == [first, second])
            for side in [a] if scope == "one" else [a, b]:
                await side.stop(stop)
            release.set()
            for side in (a, b):
                if not side.run.done():
                    await side.stop("graceful")
                await asyncio.wait_for(side.run, 5)
        finally:
            # asyncio.run never returns while a failed cell's pipeline still runs.
            release.set()
            for side in (a, b):
                if not side.run.done():
                    await side.stop("cancelled")
        return a.texts, b.texts

    a_texts, b_texts = asyncio.run(session())

    cancelled = set()
    if stop == "cancelled":
        cancelled = {A} if scope == "one" else {A, B}
    spoke = [first] if a_decode == "idle" else [first, second]
    assert started == [s for s in spoke if s == first or s not in cancelled]
    delivered = [s for s in spoke if s not in cancelled]
    assert a_texts == ([str(A)] if A in delivered else [])
    assert b_texts == ([str(B)] if B in delivered else [])
