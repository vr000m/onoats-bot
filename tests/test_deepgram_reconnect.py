"""Deepgram outages, driven through pipecat's real service and a loopback server.

pipecat 1.19 stops for good after three or four failed attempts; the recorder
must keep trying, report the outage, and stop only when Deepgram refuses it.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager

import pytest

from onoats import runtime, status
from onoats.config import OnoatsConfig
from onoats.stt import deepgram_service

WARNING = runtime._DEEPGRAM_WARNINGS


class _FakeDeepgram:
    """``mode``: ``ok``, ``drop`` (accept, then close), ``hang`` (no answer to the
    handshake until ``answer`` is set) or an HTTP refusal status."""

    def __init__(self, mode):
        self.mode = mode
        self.attempts = 0
        self.open = set()
        self.answer = asyncio.Event()

    async def process_request(self, connection, request):
        self.attempts += 1
        if self.mode == "hang":
            await self.answer.wait()
        if isinstance(self.mode, int):
            return connection.respond(self.mode, "refused\n")
        return None

    async def handler(self, ws):
        if self.mode == "drop":
            return
        self.open.add(ws)
        try:
            await ws.wait_closed()
        finally:
            self.open.discard(ws)

    async def go_down(self, mode):
        self.mode = mode
        for ws in list(self.open):
            ws.transport.abort()

    async def say(self, text):
        result = {
            "type": "Results",
            "is_final": True,
            "channel": {"alternatives": [{"transcript": text}]},
        }
        for ws in list(self.open):
            await ws.send(json.dumps(result))


async def _until(condition, what):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def _warning(data_dir):
    record = status.read_status(data_dir)
    return status.parse_warning_branches(record.warning).get("stt-mic")


async def _build(monkeypatch, data_dir, states):
    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k" * 40)
    monkeypatch.setattr(runtime, "_vocabulary_bias", list)
    status.write_running(
        data_dir, pid=os.getpid(), audio_source="socket", stt_label="deepgram"
    )
    result = await runtime._create_stt_service(
        config=OnoatsConfig(raw={"stt": {"service": "deepgram"}}),
        data_dir=data_dir,
        branch_instance="mic",
        on_ready=lambda: states.append("ready"),
        on_recovering=lambda: states.append("recovering"),
        on_failed=lambda detail: states.append("failed"),
    )
    return result.service


@asynccontextmanager
async def _session(monkeypatch, data_dir, mode):
    from pipecat.frames.frames import TranscriptionFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineTask
    from pipecat.processors.frame_processor import FrameProcessor
    from websockets.asyncio.server import serve

    states: list[str] = []
    lines: list[str] = []

    class _Sink(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, TranscriptionFrame):
                lines.append(frame.text)
            await self.push_frame(frame, direction)

    server = _FakeDeepgram(mode)
    service = await _build(monkeypatch, data_dir, states)
    if not hasattr(service, "_websocket_connect"):
        pytest.skip("pipecat before 1.19 connects through the Deepgram SDK")
    monkeypatch.setattr(deepgram_service, "RETRY_PAUSE_SEC", 0.02)
    service._reconnect_backoff_min_wait = 0.01
    service._reconnect_backoff_max_wait = 0.02
    async with serve(
        server.handler, "127.0.0.1", 0, process_request=server.process_request
    ) as listener:
        port = listener.sockets[0].getsockname()[1]
        service._url = f"ws://127.0.0.1:{port}/v1/listen"
        task = PipelineTask(Pipeline([service, _Sink()]), idle_timeout_secs=None)
        run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
        try:
            yield server, service, states, lines
        finally:
            await task.cancel()
            await asyncio.wait_for(run, 10)
            # Nothing may reconnect once the session has ended.
            attempts = server.attempts
            await asyncio.sleep(0.1)
            assert server.attempts == attempts


# More than any of pipecat's limits (3 reconnects, 4 handshakes, 3 quick drops).
_MANY = 12


@pytest.mark.parametrize("down", [503, "drop"])
@pytest.mark.parametrize("at_start", [False, True])
def test_deepgram_comes_back_after_a_long_outage(monkeypatch, tmp_path, down, at_start):
    async def _run():
        first = down if at_start else "ok"
        async with _session(monkeypatch, tmp_path, first) as (server, svc, states, out):
            if not at_start:
                await _until(lambda: "ready" in states, "the first connection")
                assert _warning(tmp_path) is None
                await server.go_down(down)
            seen = server.attempts
            await _until(lambda: server.attempts >= seen + _MANY, "retries")
            if down == 503:
                assert states[-1] == "recovering"
                assert _warning(tmp_path) == WARNING["reconnecting"]
            assert "failed" not in states

            server.mode = "ok"
            await _until(lambda: server.open, "the reconnect")
            await _until(lambda: states[-1] == "ready", "the ready state")
            await _until(lambda: _warning(tmp_path) is None, "the warning to clear")
            await server.say("back again")
            await _until(lambda: out == ["back again"], "the next line")
            assert svc.is_usable

    asyncio.run(_run())


def test_dropped_deepgram_is_reported_before_the_reconnect_fails(monkeypatch, tmp_path):
    """On a dead network the handshake hangs until its timeout (10 s)."""

    async def _run():
        async with _session(monkeypatch, tmp_path, "ok") as (server, _svc, states, _):
            await _until(lambda: "ready" in states, "the first connection")
            await server.go_down("hang")
            await _until(lambda: server.attempts == 2, "the reconnect attempt")
            try:
                assert states == ["ready", "recovering"]
                assert _warning(tmp_path) == WARNING["reconnecting"]
            finally:
                server.answer.set()
            await _until(lambda: states[-1] == "ready", "the ready state")
            await _until(lambda: _warning(tmp_path) is None, "the warning to clear")
        # Stopping also disconnects; that is not an outage.
        assert states == ["ready", "recovering", "ready"]
        assert _warning(tmp_path) is None

    asyncio.run(_run())


@pytest.mark.parametrize("refusal", [400, 401, 403])
@pytest.mark.parametrize("at_start", [False, True])
def test_refused_deepgram_stops_and_says_so(monkeypatch, tmp_path, refusal, at_start):
    async def _run():
        first = refusal if at_start else "ok"
        async with _session(monkeypatch, tmp_path, first) as (server, svc, states, _):
            if not at_start:
                await _until(lambda: "ready" in states, "the first connection")
                await server.go_down(refusal)
            await _until(lambda: "failed" in states, "the failed state")
            await asyncio.sleep(0.2)
            assert server.attempts == (1 if at_start else 2)
            assert states[-1] == "failed"
            assert _warning(tmp_path) == WARNING["rejected"]
            assert not svc.is_usable

    asyncio.run(_run())


def test_deepgram_giving_up_is_reported_on_any_pipecat(monkeypatch, tmp_path):
    """Before 1.19 pipecat reports giving up only through its usability."""

    async def _run():
        states: list[str] = []
        service = await _build(monkeypatch, tmp_path, states)
        if not hasattr(service, "set_usable"):
            pytest.skip("this pipecat has no usability state")
        await service.set_usable(False)
        await _until(lambda: states == ["failed"], "the failed state")
        assert _warning(tmp_path) == WARNING["rejected"]

    asyncio.run(_run())


def test_deepgram_warnings_survive_the_status_grammar():
    assert set(WARNING) | {"connected"} == {
        s.value for s in deepgram_service.DeepgramState
    }
    for message in WARNING.values():
        entry = status.format_warning_branch("stt-mic", message)
        assert status.parse_warning_branches(entry) == {"stt-mic": message}
