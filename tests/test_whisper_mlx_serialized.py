"""Two Whisper services never decode at once, and a recorder that stopped waiting
for a queued decode never starts it."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import sys
import threading
import time
import types

import pytest
from loguru import logger
from pipecat.frames.frames import (
    ErrorFrame,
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
from onoats.dual import _build_dual_pipeline

DROPPED = "waiting for MLX Whisper"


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
    from onoats.stt import whisper_mlx  # after the fake: pipecat imports MLX

    monkeypatch.setattr(whisper_mlx, "_LOCK", _BoundedLock())
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    monkeypatch.setenv("STT_SERVICE", "whisper")
    return module, decoder


async def _recorder_services(count: int = 2):
    """Built as the recorder builds one for each side."""
    from pipecat.services.whisper.stt import WhisperSTTServiceMLX

    cfg = OnoatsConfig(raw={})
    services = [
        (await runtime._create_stt_service(config=cfg)).service for _ in range(count)
    ]
    assert all(isinstance(s, WhisperSTTServiceMLX) for s in services)
    return services


async def _decode(service):
    return [f async for f in service.run_stt(b"\1\0" * 1600)]


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


# --- One decode at a time ----------------------------------------------------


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


def test_calls_never_overlap_however_many_services_are_built(fake_mlx):
    """Wrapping once per service would take the lock twice in a thread and hang."""
    module, decoder = fake_mlx
    asyncio.run(_recorder_services(3))
    _call_from_threads(module, 3)
    assert (decoder.calls, decoder.peak) == (3, 1)


def test_a_failed_decode_releases_the_lock(fake_mlx):
    module, _ = fake_mlx
    asyncio.run(_recorder_services())
    with pytest.raises(ValueError, match="bad audio"):
        module.transcribe(None)
    _call_from_threads(module, 1)


def test_the_recorders_two_services_never_decode_together(fake_mlx):
    _, decoder = fake_mlx

    async def both():
        await asyncio.gather(*(_decode(s) for s in await _recorder_services()))

    asyncio.run(both())
    assert (decoder.calls, decoder.peak) == (2, 1)


# --- A decode nobody waits for any more --------------------------------------

A, A2, B, C = 4096, 8192, 16384, 24576  # audio levels, each naming one segment


class _Gate:
    """A decoder that blocks until released and names each segment by its level."""

    def __init__(self, module) -> None:
        self.release = threading.Event()
        self.asked: list[int] = []
        self.started: list[int] = []
        self._module = module
        self._noted = None
        module.transcribe = self._decode

    @staticmethod
    def _level(audio) -> int:
        return round(float(audio[audio.nonzero()][-1]) * 32768)

    def _decode(self, audio, **kwargs):
        self.started.append(self._level(audio))
        assert self.release.wait(5)
        text = str(self._level(audio))
        return {"segments": [{"text": text, "no_speech_prob": 0.0}]}

    async def services(self, count: int = 2):
        """Services whose worker threads also record that they reached the lock."""
        services = await _recorder_services(count)
        serialized = self._module.transcribe
        if serialized is self._noted:
            return services

        @functools.wraps(serialized)
        def noted(audio, **kwargs):
            self.asked.append(self._level(audio))
            return serialized(audio, **kwargs)

        self._module.transcribe = self._noted = noted
        return services


class _PassThrough(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _Transport:
    def input(self):
        return _PassThrough()


class _Recording:
    """One running pipeline, and what came out of it."""

    def __init__(self, build) -> None:
        self.texts: list[int] = []
        self.errors: list[str] = []
        recording = self

        class Collect(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TranscriptionFrame):
                    recording.texts.append(int(frame.text))
                await self.push_frame(frame, direction)

        self.task = PipelineTask(
            build(Collect()),
            params=PipelineParams(audio_in_sample_rate=16000),
            idle_timeout_secs=None,
            cancel_timeout_secs=0.5,
        )
        self.ready = asyncio.Event()

        @self.task.event_handler("on_pipeline_started")
        async def _on_started(_task, _frame):
            self.ready.set()

        @self.task.event_handler("on_frame_reached_upstream")
        async def _on_upstream(_task, frame):
            self.errors.append(frame.error)

        self.task.set_reached_upstream_filter((ErrorFrame,))
        self.run = asyncio.create_task(
            PipelineRunner(handle_sigint=False).run(self.task)
        )

    @classmethod
    def one_side(cls, service) -> _Recording:
        return cls(lambda collect: Pipeline([service, collect]))

    @classmethod
    def both_sides(cls, mic, system) -> _Recording:
        """The pipeline ``onoats bot`` runs, less audio input and VAD."""
        return cls(
            lambda collect: _build_dual_pipeline(
                *(_Transport(), _Transport(), _PassThrough(), _PassThrough()),
                *(mic, system, collect, _PassThrough()),
            )
        )

    async def give_up(self, how: str) -> None:
        """Everything the recorder does until it no longer wants queued text."""
        if how == "drain timeout":
            await runtime.stop_pipeline_for_shutdown(
                self.task, asyncio.Event(), drain_timeout_sec=0
            )
        elif how == "second Ctrl+C":
            force_exit = asyncio.Event()
            stopping = asyncio.create_task(
                runtime.stop_pipeline_for_shutdown(
                    self.task, force_exit, drain_timeout_sec=30
                )
            )
            await asyncio.sleep(0.02)
            force_exit.set()
            await stopping
        elif how == "cancel":  # what a fatal ErrorFrame does: no EndFrame first
            await self.task.cancel()
            await asyncio.wait_for(self.run, 5)

    async def finish(self) -> None:
        await asyncio.wait_for(
            runtime.stop_pipeline_for_shutdown(self.task, asyncio.Event()), 5
        )
        await asyncio.wait_for(self.run, 5)

    async def abort(self) -> None:
        """``asyncio.run`` never returns while a failed test's pipeline runs."""
        if not self.run.done():
            self.run.cancel()
            await asyncio.wait({self.run}, timeout=5)


async def _speak(service, level: int) -> None:
    """Speak one segment into *service* alone."""
    audio = level.to_bytes(2, "little") * 1600
    for frame in (
        VADUserStartedSpeakingFrame(),
        InputAudioRawFrame(audio=audio, sample_rate=16000, num_channels=1),
        VADUserStoppedSpeakingFrame(),
    ):
        await service.queue_frame(frame)


@pytest.fixture
def logs():
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    yield records
    logger.remove(sink)


# A's state -> segments spoken in order; the first decodes, the rest wait.
STATES = {
    "idle": [B],
    "running": [A, B],
    "waiting for the lock": [B, A],
    "waiting behind its own": [A, A2],
}
GIVE_UPS = ["drain timeout", "second Ctrl+C", "cancel"]


@pytest.mark.parametrize(
    ("state", "stop", "scope"),
    itertools.product(
        STATES, ["none", "graceful", *GIVE_UPS], ["A only", "both sides"]
    ),
)
def test_which_decodes_run_when_the_recorder_stops(fake_mlx, logs, state, stop, scope):
    """A segment is lost only if it was waiting when its own pipeline was given up on.

    "A only" gives each side its own pipeline and stops A's; "both sides" stops
    the recorder's real two-arm pipeline.
    """
    module, _ = fake_mlx
    gate = _Gate(module)
    spoken = STATES[state]
    recordings: list[_Recording] = []

    async def session():
        a, b = await gate.services()
        if scope == "A only":
            recordings.extend([_Recording.one_side(a), _Recording.one_side(b)])
        else:
            recordings.append(_Recording.both_sides(a, b))
        try:
            for recording in recordings:
                await asyncio.wait_for(recording.ready.wait(), 5)
            for n, level in enumerate(spoken):
                await _speak(b if level == B else a, level)
                if n == 0:
                    await _until(lambda: gate.started == spoken[:1])
                elif state != "waiting behind its own":
                    await _until(lambda: gate.asked == spoken)
            finishing = []
            if stop == "graceful":
                finishing = [asyncio.create_task(recordings[0].finish())]
                await asyncio.sleep(0.02)
            else:
                await recordings[0].give_up(stop)
            gate.release.set()
            await asyncio.gather(*finishing)
            for recording in recordings:
                await recording.finish()
        finally:
            gate.release.set()
            for recording in recordings:
                await recording.abort()

    asyncio.run(session())

    given_up = set()
    if stop in GIVE_UPS:
        given_up = {A, A2} if scope == "A only" else {A, A2, B}
    lost = [s for s in spoken[1:] if s in given_up]
    assert gate.started == [s for s in spoken if s not in lost]

    delivered = [t for recording in recordings for t in recording.texts]
    unread = given_up if stop == "cancel" else lost
    assert sorted(delivered) == sorted(s for s in spoken if s not in unread)

    # pipecat itself discards what a cancelled service had not handed over.
    ours = [] if (state, stop) == ("waiting behind its own", "cancel") else lost
    warnings = [r["message"] for r in logs if DROPPED in r["message"]]
    assert len(warnings) == len(ours)
    assert [e for recording in recordings for e in recording.errors] == []
    assert [r["message"] for r in logs if r["level"].no >= 40] == []


@pytest.mark.parametrize("stop", GIVE_UPS)
def test_a_later_session_decodes_while_the_old_one_is_still_waiting(fake_mlx, stop):
    """The old session's waiting thread is still there when the new one starts."""
    module, _ = fake_mlx
    gate = _Gate(module)

    async def sessions():
        a, b = await gate.services()
        old = _Recording.both_sides(a, b)
        new = None
        try:
            await asyncio.wait_for(old.ready.wait(), 5)
            await _speak(a, A)
            await _until(lambda: gate.started == [A])
            await _speak(b, B)
            await _until(lambda: gate.asked == [A, B])
            await old.give_up(stop)

            services = await gate.services()
            new = _Recording.both_sides(*services)
            await asyncio.wait_for(new.ready.wait(), 5)
            await _speak(services[0], C)
            await _until(lambda: gate.asked[-1] == C)
            gate.release.set()
            await new.finish()
            await old.finish()
            return new.texts
        finally:
            gate.release.set()
            for recording in filter(None, (old, new)):
                await recording.abort()

    assert asyncio.run(sessions()) == [C]
    assert gate.started == [A, C]


def test_event_loop_teardown_does_not_start_a_waiting_decode(fake_mlx):
    """Tasks the loop cancels at exit: a second decode would outlive its budget."""
    module, _ = fake_mlx
    gate = _Gate(module)
    exits = []

    async def session():
        decodes = [asyncio.create_task(_decode(s)) for s in await gate.services()]
        for decode in decodes:
            decode.add_done_callback(
                lambda _: all(d.done() for d in decodes) and gate.release.set()
            )
        await _until(lambda: len(gate.asked) == 2)
        return 0

    rc = run_bounded_event_loop(
        session(),
        cancel_timeout=2.0,
        hard_exit=exits.append,
        on_cleanup_failure=lambda: None,
    )
    assert (rc, exits, len(gate.started)) == (0, [], 1)


@pytest.mark.parametrize("ended", ["done", "given up", "cancelled", "closed early"])
def test_an_ended_decode_does_not_affect_later_calls_in_its_context(fake_mlx, ended):
    module, _ = fake_mlx

    async def scenario():
        service, other = await _recorder_services()
        here = contextvars.copy_context()

        async def ending():
            if ended == "given up":
                service.abandon_waiting_decodes()
            if ended == "closed early":
                frames = service.run_stt(b"\1\0" * 1600)
                await anext(frames)
                await asyncio.create_task(frames.aclose())
            else:
                await _decode(service)

        task = asyncio.create_task(ending(), context=here)
        if ended == "cancelled":
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        service.abandon_waiting_decodes()
        assert here.run(module.transcribe, b"")["segments"]
        later = asyncio.create_task(_decode(other), context=here)
        assert [f.text.strip() for f in await later] == ["hi"]

    asyncio.run(scenario())
