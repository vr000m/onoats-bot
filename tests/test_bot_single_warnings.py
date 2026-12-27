"""``onoats bot-single`` puts STT warnings on its own status record, and no other.

``run_onoats`` runs for real, with fake audio, VAD and speech-to-text.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest
from _deepgram import require_own_websocket

from onoats import runtime, status
from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)

_DOWN = SttConnectionEvent(SttConnectionState.RECOVERING)
_READY = SttConnectionEvent(SttConnectionState.READY)
_OTHER_PID = os.getpid() + 1


async def _until(condition, what):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


@pytest.fixture
def data_dir(monkeypatch):
    # Short: the control socket lives in it, and AF_UNIX paths are limited.
    root = Path(tempfile.mkdtemp(prefix="onoats-bs-", dir="/tmp"))
    monkeypatch.setenv("ONOATS_DATA_DIR", str(root / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k" * 40)
    for name in ("STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE", "ONOATS_DIARIZATION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime, "_vocabulary_bias", list)
    # Audio is faked here. The real check would import pyaudio into the process
    # and leave it in sys.modules for the socket-mode tests that assert it never is.
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    (root / "data").mkdir()
    yield root / "data"
    shutil.rmtree(root, ignore_errors=True)


def _run(monkeypatch, script, *, on_publish=None, analyzer=None):
    """Run the recorder; ``script()`` runs once it has tried to write its record,
    and the recorder stops when the script returns. With ``analyzer`` the recorder's
    own VAD runs on it, and the script gets the audio input to push frames from."""
    from pipecat.audio.vad import silero
    from pipecat.processors.frame_processor import FrameProcessor

    import onoats.processors.recorder_vad as vad
    from onoats import __main__ as single
    from onoats.config import audio_devices

    class _PassThrough(FrameProcessor):
        def __init__(self, *_args, **_kwargs):
            super().__init__()

        def input(self):
            inputs.append(self)
            return self

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    inputs: list[FrameProcessor] = []
    audio = types.ModuleType("pipecat.transports.local.audio")
    audio.LocalAudioTransport = _PassThrough
    audio.LocalAudioTransportParams = lambda **_kwargs: None
    monkeypatch.setitem(sys.modules, "pipecat.transports.local.audio", audio)
    if analyzer is None:
        monkeypatch.setattr(vad, "RecorderVADProcessor", _PassThrough)
    monkeypatch.setattr(silero, "SileroVADAnalyzer", lambda **_kwargs: analyzer)
    monkeypatch.setattr(audio_devices, "select_input_device", lambda **_kwargs: None)
    monkeypatch.setattr(single, "_start_keypress_reader", lambda *_args: None)

    shutdown: list[asyncio.Event] = []
    monkeypatch.setattr(
        single,
        "_install_signal_handlers",
        lambda event, *_a, **_k: shutdown.append(event),
    )
    published = asyncio.Event()
    write = single._write_status_running

    def _publish(*args, **kwargs):
        if on_publish is not None:
            on_publish()
        try:
            return write(*args, **kwargs)
        finally:
            published.set()

    monkeypatch.setattr(single, "_write_status_running", _publish)

    async def _main():
        async def _drive():
            await published.wait()
            try:
                await (script() if analyzer is None else script(inputs[0]))
            finally:
                shutdown[0].set()

        driver = asyncio.create_task(_drive())
        try:
            assert await asyncio.wait_for(single.run_onoats(), 30) == 0
        finally:
            driver.cancel()
            await asyncio.gather(driver, return_exceptions=True)
        driver.result()

    asyncio.run(_main())


def _fake_service(monkeypatch, name):
    """Replace one STT service; returns the callbacks it was built with."""
    from pipecat.processors.frame_processor import FrameProcessor

    from onoats.stt import deepgram_service, websocket_stt_service

    wired: dict = {}

    class _Fake(FrameProcessor):
        def __init__(self, **kwargs):
            super().__init__()
            wired.update(kwargs)

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    real = deepgram_service.RecorderDeepgramSTTService
    _Fake.Settings = real.Settings
    monkeypatch.setenv("STT_SERVICE", name)
    monkeypatch.setattr(deepgram_service, "RecorderDeepgramSTTService", _Fake)
    monkeypatch.setattr(websocket_stt_service, "WebSocketSTTService", _Fake)
    return wired


def _leave_record(data_dir, earlier):
    """What another session left behind; ``crashed`` never marked itself stopped."""
    if earlier == "none":
        return
    status.write_running(
        data_dir, pid=_OTHER_PID, audio_source="socket", stt_label="other"
    )
    if earlier == "stopped":
        status.write_stopped(data_dir, exit_reason="graceful")


def _stt_warning(data_dir):
    return status.parse_warning_branches(status.read_status(data_dir).warning)


@pytest.mark.parametrize("earlier", ["none", "stopped", "crashed"])
@pytest.mark.parametrize("own_record", ["written", "refused", "raises"])
@pytest.mark.parametrize("service", ["deepgram", "websocket"])
def test_warnings_go_to_this_runs_record_only(
    monkeypatch, data_dir, service, own_record, earlier
):
    """``refused``/``raises``: this run's own record could not be written."""
    _leave_record(data_dir, earlier)
    wired = _fake_service(monkeypatch, service)

    async def _reachable(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime, "_preflight_stt_ws", _reachable)
    if service == "deepgram":
        text = runtime._DEEPGRAM_WARNINGS[(SttConnectionState.RECOVERING, None)]

        def _set(down):
            wired["on_connection_event"](_DOWN if down else _READY)
    else:
        text = "server restarted"

        def _set(down):
            wired["on_recovery"](text if down else None)

    if own_record != "written":

        def _no_write(*_args, **_kwargs):
            if own_record == "raises":
                raise OSError("disk full")
            return False

        monkeypatch.setattr(status, "write_running", _no_write)
    path = status.status_path(data_dir)

    def _on_disk():
        return path.read_bytes() if path.exists() else None

    left: list[bytes | None] = []

    def _before_the_write():
        left.append(_on_disk())
        _set(True)
        assert _on_disk() == left[0]

    async def _script():
        if own_record != "written":
            _set(True)
            _set(False)
            assert _on_disk() == left[0]
            return
        assert status.read_status(data_dir).pid == os.getpid()
        assert _stt_warning(data_dir) == {}
        _set(True)
        assert _stt_warning(data_dir) == {"stt": text}
        _set(False)
        assert _stt_warning(data_dir) == {}
        _set(True)

    _run(monkeypatch, _script, on_publish=_before_the_write)
    if own_record == "written":
        record = status.read_status(data_dir)
        assert (record.pid, record.running) == (os.getpid(), False)
        assert _stt_warning(data_dir) == {"stt": text}
    else:
        assert _on_disk() == left[0]


def test_deepgram_with_diarization_on_still_streams(monkeypatch, data_dir):
    """bot-single has no them arm, so no segment class and no segment warnings."""
    wired = _fake_service(monkeypatch, "deepgram")
    monkeypatch.setenv("ONOATS_DIARIZATION", "1")
    monkeypatch.setitem(sys.modules, "onoats.stt.deepgram_stamped", None)

    async def _script():
        wired["on_connection_event"](_DOWN)
        text = runtime._DEEPGRAM_WARNINGS[(SttConnectionState.RECOVERING, None)]
        assert _stt_warning(data_dir) == {"stt": text}

    _run(monkeypatch, _script)
    assert "stamp_segment_samples" not in wired


def test_a_restart_during_the_preflight_shows_until_the_first_transcript(
    monkeypatch, data_dir
):
    """It happens before the record exists, so the record starts with it."""
    wired = _fake_service(monkeypatch, "websocket")

    async def _restarted(*_args, on_recovery, **_kwargs):
        on_recovery("server restarted")

    monkeypatch.setattr(runtime, "_preflight_stt_ws", _restarted)

    async def _script():
        assert _stt_warning(data_dir) == {"stt": "server restarted"}
        wired["on_preflight_confirmed"]()
        assert _stt_warning(data_dir) == {}

    _run(monkeypatch, _script)


@pytest.mark.parametrize(
    ("answer", "warning"),
    [
        (401, (SttConnectionState.FAILED, None)),
        (402, (SttConnectionState.RECOVERING, SttConnectionReason.NO_CREDIT)),
        (503, (SttConnectionState.RECOVERING, None)),
    ],
)
def test_deepgram_down_from_the_start_is_on_the_record(
    monkeypatch, data_dir, answer, warning
):
    """The first connection attempt comes after the record is written."""
    require_own_websocket()
    from test_deepgram_reconnect import _FakeDeepgram
    from websockets.asyncio.server import serve

    from onoats.stt import deepgram_service

    monkeypatch.setenv("STT_SERVICE", "deepgram")
    server = _FakeDeepgram(answer)
    attempts_at_write: list[int] = []

    async def _script():
        text = runtime._DEEPGRAM_WARNINGS[warning]
        await _until(lambda: _stt_warning(data_dir) == {"stt": text}, "the warning")

    class _Local(deepgram_service.RecorderDeepgramSTTService):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._reconnect_backoff_min_wait = 0.01
            self._reconnect_backoff_max_wait = 0.02

        async def setup(self, setup):
            listener = await serve(
                server.handler, "127.0.0.1", 0, process_request=server.process_request
            )
            port = listener.sockets[0].getsockname()[1]
            self._url = f"ws://127.0.0.1:{port}/v1/listen"
            self._listener = listener
            await super().setup(setup)

        async def cleanup(self):
            await super().cleanup()
            self._listener.close()
            await self._listener.wait_closed()

    monkeypatch.setattr(deepgram_service, "RecorderDeepgramSTTService", _Local)
    monkeypatch.setattr(deepgram_service, "RETRY_PAUSE_SEC", 0.02)
    _run(
        monkeypatch,
        _script,
        on_publish=lambda: attempts_at_write.append(server.attempts),
    )
    assert attempts_at_write == [0]
    assert server.attempts > 0
    record = status.read_status(data_dir)
    assert (record.pid, record.running) == (os.getpid(), False)


def test_speech_that_goes_on_through_the_stop_is_in_the_transcript(
    monkeypatch, data_dir
):
    pytest.importorskip("faster_whisper")
    from test_speech_open_at_stop import ME, _audio, _LoudnessVAD, _Scene

    from onoats import __main__ as single

    scene = _Scene(monkeypatch)

    async def _create(**_kwargs):
        return runtime.SttServiceResult(scene.service("mlx"))

    async def _script(source):
        for _ in range(30):
            await source.push_frame(_audio(ME))

    monkeypatch.setattr(single, "_create_stt_service", _create)
    _run(monkeypatch, _script, analyzer=_LoudnessVAD())
    lines = [
        json.loads(line)
        for path in data_dir.rglob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert [e["text"] for e in lines if e["type"] == "utterance"] == [f"{ME}:9600"]
