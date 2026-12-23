"""Two Whisper services must never decode at the same time (MLX is not safe there)."""

from __future__ import annotations

import asyncio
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
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameProcessor

from onoats import runtime
from onoats.config import OnoatsConfig
from onoats.dual import _build_dual_pipeline
from onoats.stt import whisper_mlx
from onoats.stt.whisper_mlx import serialize_mlx_whisper

HUNG = 30  # seconds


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


class _BoundedLock:
    """The production lock, except that a deadlock fails the test, not the run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self):
        assert self._lock.acquire(timeout=5), "deadlock on the decode lock"

    def __exit__(self, *exc_info):
        self._lock.release()


@pytest.fixture
def fake_mlx(monkeypatch):
    decoder = _Decoder()
    module = types.ModuleType("mlx_whisper")
    module.transcribe = lambda audio, **kwargs: decoder(audio, **kwargs)
    monkeypatch.setitem(sys.modules, "mlx_whisper", module)
    monkeypatch.setattr(whisper_mlx, "_LOCK", _BoundedLock())
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    monkeypatch.setenv("STT_SERVICE", "whisper")
    return module, decoder


async def _recorder_services():
    """The real pipecat class, built as the recorder builds it for each side."""
    cfg = OnoatsConfig(raw={})
    services = [
        (await runtime._create_stt_service(config=cfg)).service for _ in range(2)
    ]
    assert {type(s).__name__ for s in services} == {"RecorderWhisperSTTServiceMLX"}
    return services


async def _decode(service):
    return [f async for f in service.run_stt(b"\0\0" * 1600)]


async def _until(condition) -> None:
    async with asyncio.timeout(HUNG):
        while not condition():
            await asyncio.sleep(0.005)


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
    """The harness can see an overlap, so the tests below are not vacuous."""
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
    module, decoder = fake_mlx
    serialize_mlx_whisper()
    with pytest.raises(ValueError, match="bad audio"):
        module.transcribe(None)
    _call_from_threads(module, 1)
    assert decoder.calls == 2  # a stuck lock ends the thread without a decode


def test_the_recorders_two_services_never_decode_together(fake_mlx):
    _, decoder = fake_mlx

    async def both():
        await asyncio.gather(*(_decode(s) for s in await _recorder_services()))

    asyncio.run(both())
    assert (decoder.calls, decoder.peak) == (2, 1)


def test_a_cancelled_decode_keeps_the_lock_until_its_thread_ends(fake_mlx):
    """Cancelling ``run_stt`` leaves its thread decoding, so the next must wait."""
    _, decoder = fake_mlx

    async def cancel_one_then_decode():
        cancelled, other = await _recorder_services()
        task = asyncio.create_task(_decode(cancelled))
        await _until(lambda: decoder.running == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _decode(other)

    asyncio.run(cancel_one_then_decode())
    assert (decoder.calls, decoder.peak) == (2, 1)


class _PassThrough(FrameProcessor):
    def input(self):
        return self

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _Collect(_PassThrough):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def process_frame(self, frame, direction):
        if isinstance(frame, TranscriptionFrame):
            self.texts.append(frame.text.strip())
        await super().process_frame(frame, direction)


@pytest.mark.parametrize("drain_timeout", [HUNG, 0], ids=["drained", "timed out"])
def test_a_stop_keeps_the_segment_waiting_for_its_turn(fake_mlx, drain_timeout):
    """Also when the backlog outlasts the drain, which an ordinary Stop can hit."""
    module, _ = fake_mlx
    release = threading.Event()
    started: list[str] = []

    def transcribe(audio, **kwargs):
        if not audio.any():  # the service loading its model
            return {"segments": []}
        text = str(round(float(audio[audio.nonzero()][-1]) * 32768))
        started.append(text)
        assert release.wait(HUNG)
        return {"segments": [{"text": text, "no_speech_prob": 0.0}]}

    module.transcribe = transcribe

    async def speak(service, level: int) -> None:
        audio = level.to_bytes(2, "little") * 1600
        for frame in (
            VADUserStartedSpeakingFrame(),
            InputAudioRawFrame(audio=audio, sample_rate=16000, num_channels=1),
            VADUserStoppedSpeakingFrame(),
        ):
            await service.queue_frame(frame)

    async def session():
        mic, system = await _recorder_services()
        collect = _Collect()
        task = PipelineTask(
            _build_dual_pipeline(
                *(_PassThrough() for _ in range(4)),
                *(mic, system, collect, _PassThrough()),
            ),
            params=PipelineParams(audio_in_sample_rate=16000),
            idle_timeout_secs=None,
            cancel_timeout_secs=1,
        )
        ready = asyncio.Event()

        @task.event_handler("on_pipeline_started")
        async def _on_started(_task, _frame):
            ready.set()

        run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
        try:
            await asyncio.wait_for(ready.wait(), HUNG)
            await speak(mic, 4096)
            await _until(lambda: started == ["4096"])
            await speak(system, 16384)
            await asyncio.sleep(0.05)
            assert started == ["4096"]
            stop = asyncio.create_task(
                runtime.stop_pipeline_for_shutdown(
                    task, asyncio.Event(), drain_timeout_sec=drain_timeout
                )
            )
            await asyncio.sleep(0.1)
            release.set()
            await asyncio.wait_for(stop, HUNG)
            await asyncio.wait_for(run, HUNG)
        finally:
            release.set()
            if not run.done():
                run.cancel()
                await asyncio.wait({run}, timeout=5)
        return collect.texts

    assert sorted(asyncio.run(session())) == ["16384", "4096"]
