"""Two Whisper services never decode at once, and a recorder that stopped waiting
for a queued decode never starts it."""

from __future__ import annotations

import asyncio
import contextlib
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
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams
from pipecat.processors.frame_processor import FrameProcessor

from onoats import runtime
from onoats._event_loop import run_bounded_event_loop
from onoats.config import OnoatsConfig
from onoats.dual import _build_dual_pipeline
from onoats.recorder_task import RecorderPipelineTask

DROPPED = "waiting for MLX Whisper"
ERROR = "a test error"
HUNG = 30  # seconds; the first decode in a fresh environment has taken over 7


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
        assert self._lock.acquire(timeout=HUNG), "deadlock on the decode lock"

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
    async with asyncio.timeout(HUNG):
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
        t.join(HUNG)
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
        self.returned: list[int] = []
        self._module = module
        self._noted = None
        module.transcribe = self._decode

    @staticmethod
    def _level(audio) -> int:
        return round(float(audio[audio.nonzero()][-1]) * 32768)

    def _decode(self, audio, **kwargs):
        self.started.append(self._level(audio))
        assert self.release.wait(HUNG)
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
            try:
                return serialized(audio, **kwargs)
            finally:
                self.returned.append(self._level(audio))

        self._module.transcribe = self._noted = noted
        return services


class _PassThrough(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _SlowInput(FrameProcessor):
    """Handles its own cancel before passing it on, as pipecat's inputs do.

    The socket transport can hold a CancelFrame for a second while it closes.
    """

    def __init__(self) -> None:
        super().__init__()
        self.ended = False
        self.closed = asyncio.Event()

    def input(self):
        return self

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        self.ended = self.ended or isinstance(frame, EndFrame)
        if isinstance(frame, CancelFrame):
            await self.closed.wait()
        await self.push_frame(frame, direction)


class _Recording:
    """One running pipeline, and what came out of it."""

    def __init__(self, inputs, build) -> None:
        self.inputs: list[_SlowInput] = inputs
        self.texts: list[int] = []
        self.errors: list[str] = []
        recording = self

        class Collect(FrameProcessor):
            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, TranscriptionFrame):
                    recording.texts.append(int(frame.text))
                await self.push_frame(frame, direction)

        self.task = RecorderPipelineTask(
            build(Collect()),
            params=PipelineParams(audio_in_sample_rate=16000),
            idle_timeout_secs=None,
            cancel_timeout_secs=5,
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
        source = _SlowInput()
        return cls([source], lambda collect: Pipeline([source, service, collect]))

    @classmethod
    def both_sides(cls, mic, system) -> _Recording:
        """The pipeline ``onoats bot`` runs, less audio capture and VAD."""
        inputs = [_SlowInput(), _SlowInput()]
        return cls(
            inputs,
            lambda collect: _build_dual_pipeline(
                *(*inputs, _PassThrough(), _PassThrough()),
                *(mic, system, collect, _PassThrough()),
            ),
        )

    async def stop(self, how: str, service) -> None:
        """Everything that happens until the recorder has, or has not, given up."""
        if how == "drain timeout":
            await runtime.stop_pipeline_for_shutdown(
                self.task, asyncio.Event(), drain_timeout_sec=0
            )
            return
        if how == "second Ctrl+C":
            force_exit = asyncio.Event()
            stopping = asyncio.create_task(
                runtime.stop_pipeline_for_shutdown(
                    self.task, force_exit, drain_timeout_sec=30
                )
            )
            await asyncio.sleep(0.02)
            force_exit.set()
            await stopping
            return
        what, _, draining = how.partition(", ")
        if draining or what == "graceful":
            await self.task.stop_when_done()
            await _until(lambda: all(source.ended for source in self.inputs))
        if what == "cancel":
            await self.task.cancel()
        elif what == "recorder cancelled":
            self.run.cancel()
        elif what.endswith("error"):
            source = service if "STT" in what else self.inputs[0]
            await source.push_error(ERROR, fatal=what.startswith("fatal"))
        await asyncio.sleep(0.02)

    def close_inputs(self) -> None:
        for source in self.inputs:
            source.closed.set()

    async def finish(self) -> None:
        self.close_inputs()
        await asyncio.wait_for(
            runtime.stop_pipeline_for_shutdown(self.task, asyncio.Event()), HUNG
        )
        await asyncio.wait_for(self.run, HUNG)

    async def abort(self) -> None:
        """``asyncio.run`` never returns while a failed test's pipeline runs."""
        self.close_inputs()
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
CARRY_ON = [
    "none",
    "graceful",
    "non-fatal capture error",
    "non-fatal capture error, draining",
    "non-fatal STT error",
    "non-fatal STT error, draining",
]
UNDRAINED = ["cancel", "recorder cancelled", "fatal capture error", "fatal STT error"]
GIVE_UPS = [
    "drain timeout",
    "second Ctrl+C",
    *UNDRAINED,
    "recorder cancelled, draining",
    "fatal capture error, draining",
    "fatal STT error, draining",
]


@pytest.mark.parametrize(
    ("state", "stop", "scope"),
    itertools.product(STATES, [*CARRY_ON, *GIVE_UPS], ["A only", "both sides"]),
)
def test_which_decodes_run_when_the_recorder_stops(fake_mlx, logs, state, stop, scope):
    """A segment is lost only if it was waiting when its own pipeline was given up on.

    "A only" gives each side its own pipeline and stops A's; "both sides" stops
    the recorder's real two-arm pipeline. "draining" means an EndFrame is still on
    its way through.
    """
    module, _ = fake_mlx
    gate = _Gate(module)
    spoken = STATES[state]
    recordings: list[_Recording] = []

    def dropped() -> int:
        return sum(DROPPED in r["message"] for r in logs)

    async def session():
        a, b = await gate.services()
        if scope == "A only":
            recordings.extend([_Recording.one_side(a), _Recording.one_side(b)])
        else:
            recordings.append(_Recording.both_sides(a, b))
        try:
            for recording in recordings:
                await asyncio.wait_for(recording.ready.wait(), HUNG)
            for n, level in enumerate(spoken):
                await _speak(b if level == B else a, level)
                if n == 0:
                    await _until(lambda: gate.started == spoken[:1])
                elif state != "waiting behind its own":
                    await _until(lambda: gate.asked == spoken)
            await recordings[0].stop(stop, a)
            gate.release.set()
            # The inputs still hold the CancelFrame back: each segment meets its
            # fate in a pipeline that has not been told to stop yet.
            await _until(lambda: len(gate.returned) == len(spoken))
            await asyncio.sleep(0.02)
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
    assert dropped() == len(lost)

    delivered = sorted(t for recording in recordings for t in recording.texts)
    if scope == "both sides" and stop in UNDRAINED:
        # ParallelPipeline holds text back while a CancelFrame is on its way
        # through, and the CancelFrame then overtakes it.
        assert set(delivered) <= set(gate.started)
    else:
        assert delivered == sorted(gate.started)
    assert {e for recording in recordings for e in recording.errors} <= {ERROR}
    severe = [r["message"] for r in logs if r["level"].no >= 40]
    assert [message for message in severe if ERROR not in message] == []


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
            await asyncio.wait_for(old.ready.wait(), HUNG)
            await _speak(a, A)
            await _until(lambda: gate.started == [A])
            await _speak(b, B)
            await _until(lambda: gate.asked == [A, B])
            old.close_inputs()
            await old.stop(stop, a)

            services = await gate.services()
            new = _Recording.both_sides(*services)
            await asyncio.wait_for(new.ready.wait(), HUNG)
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
    """The recorder ended with an exception and left its pipeline to the loop.

    pipecat cannot finish a pipeline whose tasks were all cancelled, so teardown
    uses up its grace, and a decode that started then would run until it does.
    """
    module, _ = fake_mlx
    gate = _Gate(module)

    async def release_during_teardown():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.02)
            gate.release.set()

    async def recorder():
        a, b = await gate.services()
        recording = _Recording.both_sides(a, b)
        await asyncio.wait_for(recording.ready.wait(), HUNG)
        await _speak(a, A)
        await _until(lambda: gate.started == [A])
        await _speak(b, B)
        await _until(lambda: gate.asked == [A, B])
        _teardown = asyncio.create_task(release_during_teardown())
        await asyncio.sleep(0)
        raise RuntimeError("recorder failed")

    try:
        with contextlib.suppress(RuntimeError):
            run_bounded_event_loop(
                recorder(),
                cancel_timeout=0.3,
                hard_exit=lambda code: None,
                on_cleanup_failure=lambda: None,
            )
        deadline = time.monotonic() + HUNG
        while len(gate.returned) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
    finally:
        gate.release.set()
    assert (gate.started, sorted(gate.returned)) == ([A], [A, B])


# --- Both recorders use the task that gives up -------------------------------


class _Stt(_PassThrough):
    abandoned = False

    def abandon_waiting_decodes(self) -> None:
        self.abandoned = True


@pytest.mark.parametrize("entrypoint", ["bot", "bot-single"])
def test_each_recorder_tells_all_its_services_when_it_gives_up(
    monkeypatch, tmp_path, entrypoint
):
    import onoats.__main__ as single
    from onoats import dual, recorder_task

    module = dual if entrypoint == "bot" else single
    services: list[_Stt] = []

    class Built(Exception):
        """Ends the recorder's startup once it has built its pipeline task."""

    async def create_stt_service(**kwargs):
        services.append(_Stt())
        return runtime.SttServiceResult(services[-1])

    class Task(RecorderPipelineTask):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            raise Built(self)

    def plain_task(*args, **kwargs):
        raise AssertionError("the recorder built a task that never gives up")

    local_audio = types.ModuleType("pipecat.transports.local.audio")
    local_audio.LocalAudioTransport = lambda params: _SlowInput()
    local_audio.LocalAudioTransportParams = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, local_audio.__name__, local_audio)
    monkeypatch.setattr(
        "onoats.config.audio_devices.select_input_device", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "pipecat.audio.vad.silero.SileroVADAnalyzer", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "pipecat.processors.audio.vad_processor.VADProcessor",
        lambda **kwargs: _PassThrough(),
    )
    monkeypatch.setattr(
        dual,
        "_build_portaudio_transports",
        lambda cfg: (_SlowInput(), _SlowInput(), "mic", "system"),
    )
    monkeypatch.setenv("AUDIO_SOURCE", "portaudio")
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(module, "_acquire_instance_lock", lambda active_dir: None)
    monkeypatch.setattr(module, "_create_stt_service", create_stt_service)
    monkeypatch.setattr(recorder_task, "RecorderPipelineTask", Task)
    monkeypatch.setattr("pipecat.pipeline.task.PipelineTask", plain_task)

    async def give_up():
        run = dual.run_onoats_dual if entrypoint == "bot" else single.run_onoats
        with pytest.raises(Built) as built:
            await run()
        assert not any(service.abandoned for service in services)
        await built.value.args[0].cancel()

    asyncio.run(give_up())
    assert [s.abandoned for s in services] == [True] * (2 if entrypoint == "bot" else 1)


# --- One ended decode, and the next one --------------------------------------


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
