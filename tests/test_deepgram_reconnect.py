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
from _deepgram import OWN_WEBSOCKET, require_own_websocket

from onoats import runtime, status
from onoats.config import OnoatsConfig
from onoats.stt import deepgram_service
from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)

WARNING = {
    reason or state: text
    for (state, reason), text in runtime._DEEPGRAM_WARNINGS.items()
}


class _FakeDeepgram:
    """``mode``: ``ok``, ``drop`` (accept, then close), ``hang`` (no answer to the
    handshake until ``answer`` is set) or an HTTP refusal status."""

    def __init__(self, mode):
        self.mode = mode
        self.retry_after = None
        self.attempts = 0
        self.refused_at = []
        self.open = set()
        self.answer = asyncio.Event()

    async def process_request(self, connection, request):
        self.attempts += 1
        if self.mode == "hang":
            await self.answer.wait()
        if isinstance(self.mode, int):
            response = connection.respond(self.mode, "refused\n")
            if self.retry_after is not None:
                response.headers["Retry-After"] = self.retry_after
            self.refused_at.append(time.monotonic())
            return response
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


async def _build(monkeypatch, data_dir, states, *, on_failed=None):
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
        on_failed=on_failed or (lambda detail: states.append("failed")),
    )
    return result.service


@asynccontextmanager
async def _session(monkeypatch, data_dir, mode, *, settle=0.3):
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

    require_own_websocket()
    server = _FakeDeepgram(mode)
    service = await _build(monkeypatch, data_dir, states)
    monkeypatch.setattr(deepgram_service, "RETRY_PAUSE_SEC", 0.02)
    monkeypatch.setattr(deepgram_service, "SETTLE_SEC", settle)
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
            assert set(states) == (
                {"recovering"} if at_start else {"ready", "recovering"}
            )
            assert states.count("ready") == (0 if at_start else 1)
            assert _warning(tmp_path) == WARNING["recovering"]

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
                assert _warning(tmp_path) == WARNING["recovering"]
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
            assert _warning(tmp_path) == WARNING["failed"]
            assert not svc.is_usable

    asyncio.run(_run())


def test_deepgram_giving_up_is_reported_on_any_pipecat(monkeypatch, tmp_path):
    """pipecat 1.18 reports giving up only through its usability; 1.3 never does."""

    async def _run():
        states: list[str] = []
        service = await _build(monkeypatch, tmp_path, states)
        if not OWN_WEBSOCKET and not hasattr(service, "set_usable"):
            pytest.skip("this pipecat has no usability state")
        await service.set_usable(False)
        await _until(lambda: states == ["failed"], "the failed state")
        assert _warning(tmp_path) == WARNING["failed"]

    asyncio.run(_run())


_OUTAGE = WARNING["recovering"]
# The warning each server behaviour ends in, whatever came before it.
_ENDS_IN = {
    "ok": None,
    "drop": _OUTAGE,
    503: _OUTAGE,
    402: WARNING["no_credit"],
    401: WARNING["failed"],
}


@pytest.mark.parametrize("then", list(_ENDS_IN))
@pytest.mark.parametrize("first", ["ok", "drop", 503, 402])
def test_deepgram_warning_follows_the_cause(monkeypatch, tmp_path, first, then):
    """Every warning written, in order, for each change of server behaviour.

    401 is not a first state: it ends the retries.
    """
    written: list[str | None] = []
    real = status.set_warning_branch

    def _record(data_dir, branch, message):
        if not written or written[-1] != message:
            written.append(message)
        return real(data_dir, branch, message)

    monkeypatch.setattr(status, "set_warning_branch", _record)
    expected = [_ENDS_IN[first]]
    # A working connection is lost before the server can say why it refuses.
    for message in ([_OUTAGE] if first == "ok" else []) + [_ENDS_IN[then]]:
        if message != expected[-1]:
            expected.append(message)

    async def _settled(server, states, mode):
        seen = server.attempts
        if mode == "ok":
            await _until(lambda: states[-1:] == ["ready"], "the ready state")
        elif mode == 401:
            await _until(lambda: states[-1:] == ["failed"], "the failed state")
        else:
            await _until(lambda: server.attempts >= seen + 6, "retries")

    async def _run():
        async with _session(monkeypatch, tmp_path, first) as (server, _svc, states, _):
            await _settled(server, states, first)
            assert written == expected[:1]
            await server.go_down(then)
            if first == "ok":
                await _until(lambda: states[-1] != "ready", "the drop")
            await _settled(server, states, then)
        assert written == expected
        assert states[-1] == {None: "ready", WARNING["failed"]: "failed"}.get(
            expected[-1], "recovering"
        )

    asyncio.run(_run())


class _Socket:
    """What the ready check reads of a websocket."""

    def __init__(self):
        from websockets.protocol import State

        self.state = State.OPEN
        self.closed = asyncio.Event()

    async def wait_closed(self):
        await self.closed.wait()

    def close(self):
        from websockets.protocol import State

        self.state = State.CLOSED
        self.closed.set()


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("socket", ["none", "open", "closed", "replaced"])
def test_ready_is_reported_only_for_a_connection_that_lasts(
    monkeypatch, tmp_path, socket, reported
):
    """``socket``: the connection by the end of the wait. ``reported``: whether a
    drop was reported during it."""
    require_own_websocket()
    monkeypatch.setattr(deepgram_service, "SETTLE_SEC", 0.05)

    async def _run():
        states: list[str] = []
        service = await _build(monkeypatch, tmp_path, states)
        first = None if socket == "none" else _Socket()
        service._websocket = first
        await service._call_event_handler("on_connected")
        await asyncio.sleep(0.01)
        if socket in ("closed", "replaced"):
            first.close()
        if reported:
            await service._call_event_handler("on_disconnected")
        if socket == "replaced":
            await asyncio.sleep(0.01)
            service._websocket = _Socket()
            await service._call_event_handler("on_connected")
        await asyncio.sleep(0.2)
        lasts = socket == "replaced" or (socket == "open" and not reported)
        assert states == ["recovering"] * reported + ["ready"] * lasts

    asyncio.run(_run())


def test_stopping_does_not_wait_for_a_connection_to_settle(monkeypatch, tmp_path):
    async def _run():
        session = _session(monkeypatch, tmp_path, "ok", settle=60)
        async with session as (server, _svc, states, _):
            await _until(lambda: server.open, "the connection")
            await asyncio.sleep(0.05)
            started = time.monotonic()
        assert time.monotonic() - started < 5
        assert states == []

    asyncio.run(_run())


@pytest.mark.parametrize("retry_after", [None, "1"])
@pytest.mark.parametrize("refusal", [429, 503])
def test_every_retry_waits_as_long_as_asked(
    monkeypatch, tmp_path, refusal, retry_after
):
    """Past each of pipecat's limits too (3 reconnects, 4 handshakes)."""

    async def _run():
        async with _session(monkeypatch, tmp_path, "ok") as (server, svc, states, _):
            await _until(lambda: "ready" in states, "the first connection")
            backoff = svc._reconnect_backoff_min_wait = 0.1
            svc._reconnect_backoff_max_wait = 0.1
            svc._connect_max_retry_after = 0.3
            server.retry_after = retry_after
            await server.go_down(refusal)
            await _until(lambda: len(server.refused_at) >= 9, "nine refusals")
            assert "failed" not in states
        at = server.refused_at
        waits = [later - earlier for earlier, later in zip(at, at[1:])]
        assert min(waits) >= (0.3 if retry_after else backoff), waits

    asyncio.run(_run())


def test_deepgram_warnings_survive_the_status_grammar():
    assert set(runtime._DEEPGRAM_WARNINGS) == {
        (SttConnectionState.RECOVERING, None),
        (SttConnectionState.RECOVERING, SttConnectionReason.NO_CREDIT),
        (SttConnectionState.FAILED, None),
    }
    for message in WARNING.values():
        entry = status.format_warning_branch("stt-mic", message)
        assert status.parse_warning_branches(entry) == {"stt-mic": message}


@pytest.mark.parametrize("before", [None, "earlier warning"])
@pytest.mark.parametrize("detail", [None, "no_credit", "text from the server"])
@pytest.mark.parametrize("reason", [None, *SttConnectionReason, "one without a text"])
@pytest.mark.parametrize("state", list(SttConnectionState))
def test_every_event_maps_to_one_warning(
    monkeypatch, tmp_path, state, reason, detail, before
):
    """Only ready clears; ``detail`` decides nothing and is never shown."""
    wired = {}

    class _Wired(deepgram_service.RecorderDeepgramSTTService):
        def __init__(self, *, on_connection_event, **kwargs):
            wired["send"] = on_connection_event
            super().__init__(on_connection_event=on_connection_event, **kwargs)

    monkeypatch.setattr(deepgram_service, "RecorderDeepgramSTTService", _Wired)
    shown: list[str] = []
    asyncio.run(_build(monkeypatch, tmp_path, shown, on_failed=shown.append))
    status.set_warning_branch(tmp_path, "stt-mic", before)
    wired["send"](SttConnectionEvent(state, detail, reason))

    down = WARNING["recovering"]
    if reason is SttConnectionReason.NO_CREDIT:
        down = WARNING["no_credit"]
    warning, display = {
        "starting": (before, []),
        "ready": (None, ["ready"]),
        "recovering": (down, ["recovering"]),
        "failed": (WARNING["failed"], [WARNING["failed"]]),
    }[state]
    assert _warning(tmp_path) == warning
    assert shown == display
