"""Full-path recording proofs and installed-smoke contract regressions."""

from __future__ import annotations

import asyncio
import base64
import http.server
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import shutil
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import wave

import pytest
from loguru import logger
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from onoats import cli, runtime
from onoats.runtime import SttServiceResult

ROOT = Path(__file__).resolve().parent.parent
SMOKE_PATH = ROOT / "native/installed_recording_smoke.py"
_SMOKE_SPEC = importlib.util.spec_from_file_location(
    "installed_recording_smoke", SMOKE_PATH
)
assert _SMOKE_SPEC is not None and _SMOKE_SPEC.loader is not None
SMOKE = importlib.util.module_from_spec(_SMOKE_SPEC)
_SMOKE_SPEC.loader.exec_module(SMOKE)

RUN_ID = "0123456789abcdef0123456789abcdef"
OLD_RUN_ID = "fedcba9876543210fedcba9876543210"
_FIXTURE_SOCKET_WAIT_SEC = 8.0


def _birth(sec: int, usec: int):
    return SMOKE.ProcessBirth(sec, usec)


def _recorder_identity(**overrides):
    values = {
        "pid": 4321,
        "start_epoch": 900.25,
        "command": "/opt/onoats/bin/onoats bot",
        "process_start": "rec-start",
        "pgid": 4321,
        "process_birth": _birth(100, 200),
    }
    values.update(overrides)
    return SMOKE.RecorderIdentity(**values)


def _app_identity(app: Path, **overrides):
    values = {
        "pid": 1234,
        "pgid": 1234,
        "start": "app-start",
        "command": str((app / "Contents/MacOS/Onoats").resolve()),
        "process_birth": _birth(10, 20),
    }
    values.update(overrides)
    return SMOKE.ProcessIdentity(**values)


def _stub_release_identity(monkeypatch):
    expected = SimpleNamespace(
        designated_requirement="identifier canonical", cdhash="abc123"
    )
    monkeypatch.setattr(SMOKE, "_verify_release_identity", lambda *_args: expected)
    monkeypatch.setattr(SMOKE, "_verify_dynamic_release_identity", lambda *_args: None)
    monkeypatch.setattr(SMOKE, "_invalidate_receipt", lambda *_args: None)
    monkeypatch.setattr(SMOKE, "_publish_receipt", lambda *_args: None)
    monkeypatch.setattr(SMOKE, "_preserve_final_component", lambda path: path)
    monkeypatch.setattr(
        SMOKE, "_verify_effective_cli_authority", lambda *_args: Path("/bin/python3")
    )


@pytest.mark.parametrize(
    ("requirement", "cdhash", "accepted"),
    [
        ("identifier canonical", "abc123", True),
        ("identifier impostor", "abc123", False),
        ("identifier canonical", "ffff00", False),
    ],
)
def test_installed_smoke_dynamic_pid_identity_is_exact(
    monkeypatch, requirement: str, cdhash: str, accepted: bool
):
    expected = SimpleNamespace(
        designated_requirement="identifier canonical", cdhash="abc123"
    )
    monkeypatch.setattr(
        SMOKE, "_dynamic_code_identity", lambda _pid: (requirement, cdhash)
    )

    if accepted:
        SMOKE._verify_dynamic_release_identity(4242, expected)
    else:
        with pytest.raises(SMOKE.SmokeFailure, match="dynamic code identity"):
            SMOKE._verify_dynamic_release_identity(4242, expected)


@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize("configured", ["", "/override/wrapper"])
def test_installed_smoke_needs_an_explicit_app_cli(
    monkeypatch, configured: str, returncode: int
):
    monkeypatch.setattr(
        SMOKE.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=returncode, stdout=configured
        ),
    )
    release = SimpleNamespace(
        bundle_id="net.varunsingh.onoats", cli_path="/approved/onoats"
    )
    if configured and returncode == 0:
        assert str(SMOKE._effective_app_cli_path(release)) == configured
    else:
        with pytest.raises(SMOKE.SmokeFailure, match="cliPath default is not set"):
            SMOKE._effective_app_cli_path(release)


def test_installed_smoke_preserves_receipt_leaf_for_no_follow_writer():
    source = SMOKE_PATH.read_text(encoding="utf-8")
    run_body = source.split("def run(args:", 1)[1].split("def _parser", 1)[0]
    assert "receipt_path = _preserve_final_component(receipt_path)" in run_body
    assert "receipt_path.resolve()" not in run_body


@pytest.mark.parametrize("kernel", ["matching", "foreign"])
def test_installed_smoke_binds_recorder_lineage_to_verified_cli_interpreter(
    tmp_path, monkeypatch, kernel: str
):
    status_path = tmp_path / "onoats.status.json"
    pid_path = tmp_path / "onoats.pid"
    status_path.write_text(
        json.dumps({"running": True, "pid": 4321, "start_time": 900.25}),
        encoding="utf-8",
    )
    command = "/approved/python /approved/onoats bot"
    pid_path.write_text(f"4321\nonoats-bot\n{command}\n900.25\n", encoding="utf-8")
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", "/app"),
        4321: SMOKE.ProcessRow(1234, 4321, "rec-start", command),
    }
    monkeypatch.setattr(SMOKE, "_processes", lambda: rows)
    monkeypatch.setattr(
        SMOKE,
        "_process_birth",
        lambda pid: _birth(10, pid),
    )
    monkeypatch.setattr(
        SMOKE,
        "_verify_effective_cli_authority",
        lambda _release: Path("/approved/python"),
    )
    monkeypatch.setattr(
        SMOKE,
        "_process_executable",
        lambda _pid: "/approved/python" if kernel == "matching" else "/foreign/python",
    )

    if kernel == "matching":
        assert (
            SMOKE._recording_identity(
                status_path,
                pid_path,
                app_identity=SMOKE.ProcessIdentity(
                    1234, 1234, "app-start", "/app", _birth(10, 1234)
                ),
                expected_release=object(),
            )
            is not None
        )
    else:
        with pytest.raises(SMOKE.SmokeFailure, match="recorder executable lineage"):
            SMOKE._recording_identity(
                status_path,
                pid_path,
                app_identity=SMOKE.ProcessIdentity(
                    1234, 1234, "app-start", "/app", _birth(10, 1234)
                ),
                expected_release=object(),
            )


class _IdentityVAD(FrameProcessor):
    def __init__(self, **_kwargs):
        super().__init__()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _DeterministicSpeechSTT(FrameProcessor):
    """Emit one structural transcript only after non-zero PCM reaches this arm."""

    def __init__(self) -> None:
        super().__init__()
        self.emitted = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            isinstance(frame, InputAudioRawFrame)
            and not self.emitted
            and any(frame.audio)
        ):
            self.emitted = True
            await self.push_frame(
                TranscriptionFrame("fixture speech", "test", "fixture-time"), direction
            )
        await self.push_frame(frame, direction)


def _load_fake_capturer_source() -> str:
    spec = importlib.util.spec_from_file_location(
        "socket_supervisor_fixture",
        Path(__file__).with_name("test_socket_supervisor.py"),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._FAKE_CAPTURER_SRC


def _utterances(data_dir: Path) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for path in data_dir.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("type") == "utterance":
                found.append(entry)
    return found


def _paced_graceful_capturer_source(chunks: list[bytes]) -> str:
    """Feed every real-time chunk, then request the recorder's SIGTERM path."""
    assert chunks and all(len(chunk) == 640 for chunk in chunks)
    source = _load_fake_capturer_source()
    source = source.replace(
        'NONCE = _arg(["ONOATS_CAPTURER_NONCE", "ONOATS_NONCE"], "--nonce")',
        'NONCE = _arg(["ONOATS_CAPTURER_NONCE", "ONOATS_NONCE"], "--nonce")\n'
        "import signal\n"
        'with open(__file__ + ".pcm.json") as _pf:\n'
        "    CHUNKS = [base64.b64decode(value) for value in json.load(_pf)]",
    )
    source = source.replace(
        'pcm = struct.pack("<h", 1234)',
        "pcm = CHUNKS[min(seq, len(CHUNKS) - 1)]",
    )
    source = source.replace(
        "i += 1\n                    await asyncio.sleep(0.01)",
        "i += 1\n"
        "                    await asyncio.sleep(0.02)\n"
        "                    if path == MIC and i == len(CHUNKS):\n"
        "                        os.kill(os.getppid(), signal.SIGTERM)",
    )
    assert "os.kill(os.getppid(), signal.SIGTERM)" in source
    return source


def _write_capturer_fixture(
    tmp_path: Path, chunks: list[bytes], *, name: str = "fake_capturer.py"
) -> Path:
    capturer = tmp_path / name
    capturer.write_text(_paced_graceful_capturer_source(chunks), encoding="utf-8")
    capturer.chmod(0o755)
    Path(str(capturer) + ".pcm.json").write_text(
        json.dumps([base64.b64encode(chunk).decode("ascii") for chunk in chunks]),
        encoding="utf-8",
    )
    Path(str(capturer) + ".control").write_text(
        json.dumps({"behaviour": "stream"}), encoding="utf-8"
    )
    return capturer


def _use_fake_capturer(tmp_path, monkeypatch, request, chunks) -> Path:
    """The supervisor's settings for a fake capturer; returns the data directory."""
    capturer = _write_capturer_fixture(tmp_path, chunks)
    system_short_root = Path("/private/tmp")
    if not system_short_root.is_dir():
        system_short_root = Path(tempfile.gettempdir())
    short_root = Path(tempfile.mkdtemp(prefix="onoats-ri-", dir=system_short_root))
    request.addfinalizer(lambda: shutil.rmtree(short_root, ignore_errors=True))
    data_dir = short_root / "data"
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", str(capturer))
    monkeypatch.setenv("STT_SERVICE", "websocket")
    monkeypatch.setenv("ONOATS_DIARIZATION", "0")
    # Its own folder: other test processes make socket folders in /tmp meanwhile.
    monkeypatch.setattr(tempfile, "tempdir", str(short_root))
    # A freshly-created executable can spend several seconds in macOS's first
    # execution checks before Python binds either socket. Keep this fixture
    # bounded below production's 10-second fail-loud budget without making the
    # result depend on whether this is the first generated child in the run.
    assert _FIXTURE_SOCKET_WAIT_SEC < cli._SOCKET_WAIT_TIMEOUT_SEC
    monkeypatch.setattr(cli, "_SOCKET_WAIT_TIMEOUT_SEC", _FIXTURE_SOCKET_WAIT_SEC)
    return data_dir


@pytest.mark.parametrize("sample", [1234, 0], ids=["speech", "silence"])
def test_full_supervisor_socket_pipeline_requires_durable_me_speech(
    tmp_path, monkeypatch, request, sample
):
    """Exercise supervisor→socket transports→dual pipeline→tagger→JSONL."""
    speech = struct.pack("<320h", *([sample] * 320))
    chunks = [speech] * 20 + [bytes(640)] * 25
    data_dir = _use_fake_capturer(tmp_path, monkeypatch, request, chunks)
    monkeypatch.setattr(cli, "_RECORDER_DRAIN_GRACE_SEC", 3.0)

    import onoats.dual as dual
    import pipecat.audio.vad.silero as silero_module
    import onoats.processors.recorder_vad as vad_module

    async def create_stt(**_kwargs):
        return SttServiceResult(_DeterministicSpeechSTT())

    async def no_rss(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dual, "_create_stt_service", create_stt)
    monkeypatch.setattr(dual, "log_stt_server_rss", no_rss)
    monkeypatch.setattr(vad_module, "RecorderVADProcessor", _IdentityVAD)
    monkeypatch.setattr(silero_module, "SileroVADAnalyzer", lambda **_kwargs: object())

    try:
        rc = cli._run_socket_supervisor([])
    finally:
        runtime._release_instance_lock()
    assert not list(data_dir.parent.glob("onoats-sock-*")), (
        "supervisor leaked its short socket directory"
    )
    assert rc == 0, "fixture must terminate through the explicit graceful-stop path"
    me = [entry for entry in _utterances(data_dir) if entry.get("source") == "me"]
    if sample:
        assert me, "process/socket readiness passed without durable source=me evidence"
    else:
        assert not me, "silence produced false durable speech evidence"


class _ScriptedVAD(FrameProcessor):
    """Three spoken segments, in the first 28 audio frames."""

    def __init__(self, **_kwargs):
        super().__init__()
        self._count = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self._count += 1
            if self._count in (2, 12, 22):
                await self.push_frame(VADUserStartedSpeakingFrame())
            elif self._count in (8, 18, 28):
                await self.push_frame(VADUserStoppedSpeakingFrame())


def test_speech_that_goes_on_through_the_stop_is_in_the_transcript(
    tmp_path, monkeypatch, request
):
    """supervisor -> socket transports -> the recorder's VAD -> Whisper, both sides."""
    pytest.importorskip("faster_whisper")
    from test_speech_open_at_stop import _LoudnessVAD, _Scene

    import onoats.dual as dual
    import pipecat.audio.vad.silero as silero_module

    speech = struct.pack("<320h", *([1234] * 320))
    data_dir = _use_fake_capturer(tmp_path, monkeypatch, request, [speech] * 45)
    scene = _Scene(monkeypatch)

    async def create_stt(**_kwargs):
        return SttServiceResult(scene.service("mlx"))

    async def no_rss(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dual, "_create_stt_service", create_stt)
    monkeypatch.setattr(dual, "log_stt_server_rss", no_rss)
    monkeypatch.setattr(silero_module, "SileroVADAnalyzer", _LoudnessVAD)
    try:
        assert cli._run_socket_supervisor([]) == 0
    finally:
        runtime._release_instance_lock()

    lines = _utterances(data_dir)
    assert sorted(entry["source"] for entry in lines) == ["me", "them"]
    for entry in lines:
        value, samples = entry["text"].split(":")
        # The capturer sends 45 chunks before the signal; a few can still be queued.
        assert value == "1234" and int(samples) >= 35 * 320


def test_a_second_signal_ends_diarized_deepgram_without_waiting_for_its_answers(
    tmp_path, monkeypatch, request
):
    """supervisor -> dual recorder -> a Deepgram that answers only its first request."""
    speech = struct.pack("<320h", *([1234] * 320))
    data_dir = _use_fake_capturer(tmp_path, monkeypatch, request, [speech] * 45)
    release = threading.Event()
    asked: list[float] = []
    forced: list[float] = []

    class _Deepgram(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            asked.append(time.monotonic())
            if len(asked) > 1:
                release.wait(30)
                return
            alternative = {"transcript": "fixture answer"}
            body = json.dumps(
                {"results": {"channels": [{"alternatives": [alternative]}]}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Deepgram)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def _second_signal():
        # The capturer sends the first one.
        while not (runtime.graceful_shutdown_requested() and len(asked) == 2):
            if release.wait(0.05):
                return
        release.wait(0.5)
        forced.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)

    import onoats.dual as dual
    import pipecat.audio.vad.silero as silero_module
    import onoats.processors.recorder_vad as vad_module

    async def create_stt(*, branch_instance, **_kwargs):
        from onoats.stt.deepgram_stamped import (
            RecorderDeepgramSegmentedSTTService as Segmented,
        )

        if branch_instance == "mic":
            return SttServiceResult(_IdentityVAD())
        return SttServiceResult(
            Segmented(
                api_key="k" * 40,
                base_url=f"http://127.0.0.1:{server.server_port}",
                settings=Segmented.Settings(model="nova-3"),
                stamp_segment_samples=True,
            )
        )

    async def no_rss(*_args, **_kwargs):
        return None

    ended: list[float] = []

    def _note_the_end(message):
        if "graceful dual-input shutdown started" in message:
            ended.append(time.monotonic())

    monkeypatch.setattr(dual, "_create_stt_service", create_stt)
    monkeypatch.setattr(dual, "log_stt_server_rss", no_rss)
    monkeypatch.setattr(vad_module, "RecorderVADProcessor", _ScriptedVAD)
    monkeypatch.setattr(silero_module, "SileroVADAnalyzer", lambda **_kwargs: object())
    for name in ("http_proxy", "ws_proxy", "socks_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    sink = logger.add(_note_the_end, format="{message}")
    threading.Thread(target=_second_signal, daemon=True).start()
    try:
        rc = cli._run_socket_supervisor([])
    finally:
        release.set()
        logger.remove(sink)
        server.shutdown()
        server.server_close()
        runtime._release_instance_lock()

    assert rc == 0
    assert len(asked) == 2 and forced and ended
    assert ended[0] - forced[0] < 2  # the drain alone is 8 s
    lines = [entry["text"] for entry in _utterances(data_dir)]
    assert lines == ["fixture answer"]


@pytest.mark.parametrize(
    "stage",
    [
        "signed app launch",
        "app-owned recorder identity",
        "fresh non-zero Me activity",
        "graceful app-owned stop",
        "durable Me utterance",
    ],
)
def test_installed_smoke_every_wait_has_stage_specific_timeout(stage):
    ticks = iter((0.0, 0.0, 1.0, 1.0))
    with pytest.raises(SMOKE.SmokeFailure, match=stage):
        SMOKE.wait_for(
            stage,
            0.5,
            lambda: None,
            clock=lambda: next(ticks),
            sleep=lambda _delay: None,
        )


def test_installed_smoke_finds_exact_app_executable_when_path_contains_spaces(
    tmp_path, monkeypatch
):
    app = tmp_path / "Build Output" / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: {
            4321: SMOKE.ProcessRow(
                1, 4321, "Sat Nov  1 10:00:00 2026", f"{executable} --launch-argument"
            )
        },
    )
    assert SMOKE._one_app_pid(app) == 4321


def test_installed_smoke_refuses_preexisting_app_before_open(tmp_path, monkeypatch):
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    _stub_release_identity(monkeypatch)
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: 777)
    opened = []
    monkeypatch.setattr(
        SMOKE.subprocess, "run", lambda *args, **kwargs: opened.append(args)
    )
    with pytest.raises(SMOKE.SmokeFailure, match="already running"):
        SMOKE.run(
            SimpleNamespace(
                app=app,
                data_dir=tmp_path / "data",
                release_identity=tmp_path / "release-identity.json",
                me_floor=0.01,
            )
        )
    assert opened == []


def test_installed_smoke_success_still_cleans_exact_launched_app(tmp_path, monkeypatch):
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    _stub_release_identity(monkeypatch)
    recorder = _recorder_identity(command="/onoats bot")
    results = {
        "signed app launch": 1234,
        "app-owned recorder identity": recorder,
        "fresh non-zero Me activity": True,
        "graceful app-owned stop": True,
        "durable Me utterance": True,
    }
    cleaned = []
    receipt_events: list[str] = []
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: None)
    monkeypatch.setattr(SMOKE.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        SMOKE,
        "wait_for",
        lambda stage, _timeout, _probe: results[stage],
    )
    app_command = f"{executable.resolve()} --launch-argument smoke"
    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: {
            1234: SMOKE.ProcessRow(1, 1234, "app-start", app_command),
            # The recorder generation is still live at the cleanup refresh.
            4321: SMOKE.ProcessRow(1234, 4321, "rec-start", "/onoats bot"),
        },
    )
    monkeypatch.setattr(
        SMOKE,
        "_process_birth",
        {1234: _birth(10, 20), 4321: recorder.process_birth}.get,
    )
    first_member = SMOKE.ProcessIdentity(
        5002, 5001, "first", "/capturer/first", _birth(50, 1)
    )
    late_member = SMOKE.ProcessIdentity(
        5003, 5001, "late", "/capturer/late", _birth(50, 2)
    )
    snapshots = [
        (SMOKE.OwnedProcessGroup(5001, (first_member,)),),
        (SMOKE.OwnedProcessGroup(5001, (first_member, late_member)),),
    ]
    captures = []

    def capture_groups(*_args):
        captures.append(True)
        return snapshots[min(len(captures) - 1, len(snapshots) - 1)]

    monkeypatch.setattr(SMOKE, "_owned_descendant_groups", capture_groups)
    monkeypatch.setattr(
        SMOKE, "_cleanup_after_failure", lambda *args, **kwargs: cleaned.append(kwargs)
    )
    monkeypatch.setattr(
        SMOKE, "_publish_receipt", lambda *_args: receipt_events.append("published")
    )
    SMOKE.run(
        SimpleNamespace(
            app=app,
            data_dir=tmp_path / "data",
            release_identity=tmp_path / "release-identity.json",
            app_timeout=1,
            recording_timeout=1,
            activity_timeout=1,
            stop_timeout=1,
            transcript_timeout=1,
            me_floor=0.01,
        )
    )
    assert cleaned == [
        {
            "app_identity": _app_identity(app, command=app_command),
            "recorder": recorder,
            "status_path": tmp_path / "data/.active/onoats.status.json",
            "pid_path": tmp_path / "data/.active/onoats.pid",
            "groups": snapshots[-1],
        }
    ]
    assert len(captures) == 2
    assert receipt_events == ["published"]


def test_installed_smoke_success_after_recorder_exit_publishes_receipt(
    tmp_path, monkeypatch
):
    """The normal graceful-stop state (recorder gone) is not a cleanup error.

    Runs the real descendant snapshot and its cleanup refresh: the recorder and
    its capturer are live when first captured and have exited by the time the
    finally block re-snapshots. The earlier capture stays the cleanup authority
    and the successful smoke still publishes its receipt.
    """
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    _stub_release_identity(monkeypatch)
    recorder = _recorder_identity()
    app_command = str(executable.resolve())
    live = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", app_command),
        recorder.pid: SMOKE.ProcessRow(
            1234, recorder.pgid, recorder.process_start, recorder.command
        ),
        5002: SMOKE.ProcessRow(recorder.pid, 5002, "cap-start", "/capturer"),
    }
    births = {
        1234: _birth(10, 20),
        recorder.pid: recorder.process_birth,
        5002: _birth(50, 1),
    }
    state = {"recorder_running": True}

    def processes():
        if state["recorder_running"]:
            return dict(live)
        return {1234: live[1234]}

    def birth(pid):
        return births[pid] if pid in processes() else None

    def wait(stage, _timeout, _probe):
        if stage == "signed app launch":
            return 1234
        if stage == "app-owned recorder identity":
            return recorder
        if stage == "graceful app-owned stop":
            state["recorder_running"] = False
        return RUN_ID if stage == "fresh non-zero Me activity" else True

    cleaned = []
    published = []
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: None)
    monkeypatch.setattr(SMOKE.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(SMOKE, "_processes", processes)
    monkeypatch.setattr(SMOKE, "_process_birth", birth)
    monkeypatch.setattr(SMOKE, "wait_for", wait)
    monkeypatch.setattr(
        SMOKE, "_cleanup_after_failure", lambda *_args, **kwargs: cleaned.append(kwargs)
    )
    monkeypatch.setattr(
        SMOKE, "_publish_receipt", lambda *_args: published.append("published")
    )

    SMOKE.run(
        SimpleNamespace(
            app=app,
            data_dir=tmp_path / "data",
            release_identity=tmp_path / "release-identity.json",
            app_timeout=1,
            recording_timeout=1,
            activity_timeout=1,
            stop_timeout=1,
            transcript_timeout=1,
            me_floor=0.01,
        )
    )

    assert published == ["published"]
    assert len(cleaned) == 1
    assert cleaned[0]["recorder"] == recorder
    member_pids = {
        member.pid for group in cleaned[0]["groups"] for member in group.members
    }
    assert member_pids == {recorder.pid, 5002}


@pytest.mark.parametrize(
    ("recorder_state", "expected"),
    [
        ("live-owned", "snapshot"),
        ("gone", "empty"),
        ("pid-recycled", "empty"),
        ("exits-during-snapshot", "empty"),
        ("live-reparented", "error"),
    ],
)
def test_cleanup_refresh_owned_groups_whole_state_space(
    monkeypatch, recorder_state, expected
):
    """Only a live captured recorder with changed ancestry fails the refresh."""
    recorder = _recorder_identity()
    app_row = SMOKE.ProcessRow(1, 1234, "app-start", "/app")
    recorder_row = SMOKE.ProcessRow(
        1234, recorder.pgid, recorder.process_start, recorder.command
    )
    child_row = SMOKE.ProcessRow(recorder.pid, 5002, "cap-start", "/capturer")
    owned = {1234: app_row, recorder.pid: recorder_row, 5002: child_row}
    calls = {"ps": 0}

    def processes():
        calls["ps"] += 1
        if recorder_state == "gone":
            return {1234: app_row}
        if recorder_state == "pid-recycled":
            return {
                1234: app_row,
                recorder.pid: recorder_row._replace(start="other", command="/other"),
            }
        if recorder_state == "live-reparented":
            return {recorder.pid: recorder_row._replace(parent=1), 5002: child_row}
        if recorder_state == "exits-during-snapshot" and calls["ps"] > 2:
            return {1234: app_row}
        return dict(owned)

    births = {1234: _birth(10, 20), recorder.pid: recorder.process_birth}
    births[5002] = _birth(50, 1)

    def birth(pid):
        if recorder_state == "pid-recycled" and pid == recorder.pid:
            return _birth(999, 1)
        if recorder_state == "gone" and pid != 1234:
            return None
        return births.get(pid)

    monkeypatch.setattr(SMOKE, "_processes", processes)
    monkeypatch.setattr(SMOKE, "_process_birth", birth)

    if expected == "error":
        with pytest.raises(SMOKE.SmokeFailure, match="recorder ancestry changed"):
            SMOKE._refresh_owned_descendant_groups(1234, recorder)
        return
    groups = SMOKE._refresh_owned_descendant_groups(1234, recorder)
    if expected == "empty":
        assert groups == ()
    else:
        assert {m.pid for g in groups for m in g.members} == {recorder.pid, 5002}
    earlier = (
        SMOKE.OwnedProcessGroup(
            5002, (SMOKE.ProcessIdentity(5002, 5002, "c", "/c", _birth(50, 1)),)
        ),
    )
    merged = SMOKE._merge_owned_groups(earlier, groups)
    assert set(earlier[0].members) <= {m for g in merged for m in g.members}


@pytest.mark.parametrize(
    "app_generation", ["launched", "recycled-before", "recycled-during-check"]
)
def test_launched_app_code_check_binds_kernel_generation(monkeypatch, app_generation):
    """Dynamic code evidence must come from the captured launch generation."""
    launched = SMOKE.ProcessIdentity(1234, 1234, "app-start", "/app", _birth(10, 20))
    current = {"birth": launched.process_birth}
    if app_generation == "recycled-before":
        current["birth"] = _birth(11, 0)
    checked: list[int] = []

    def dynamic(pid, _expected):
        checked.append(pid)
        if app_generation == "recycled-during-check":
            current["birth"] = _birth(11, 0)

    monkeypatch.setattr(SMOKE, "_process_birth", lambda _pid: current["birth"])
    monkeypatch.setattr(SMOKE, "_verify_dynamic_release_identity", dynamic)

    if app_generation == "launched":
        SMOKE._verify_launched_app_code(launched, object())
        assert checked == [1234]
    else:
        with pytest.raises(SMOKE.SmokeFailure, match="launched app generation"):
            SMOKE._verify_launched_app_code(launched, object())
        assert checked == ([] if app_generation == "recycled-before" else [1234])


@pytest.mark.parametrize("app_birth", ["launched", "recycled"])
def test_recording_identity_requires_launched_app_generation(
    tmp_path, monkeypatch, app_birth
):
    """A recorder under a recycled app PID is never accepted as app-owned."""
    status_path = tmp_path / "onoats.status.json"
    pid_path = tmp_path / "onoats.pid"
    status_path.write_text(
        json.dumps({"running": True, "pid": 4321, "start_time": 900.25}),
        encoding="utf-8",
    )
    command = "/onoats bot"
    pid_path.write_text(f"4321\nonoats-bot\n{command}\n900.25\n", encoding="utf-8")
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", "/app"),
        4321: SMOKE.ProcessRow(1234, 4321, "rec-start", command),
    }
    births = {
        1234: _birth(10, 20) if app_birth == "launched" else _birth(77, 7),
        4321: _birth(100, 200),
    }
    monkeypatch.setattr(SMOKE, "_processes", lambda: rows)
    monkeypatch.setattr(SMOKE, "_process_birth", births.get)
    launched = SMOKE.ProcessIdentity(1234, 1234, "app-start", "/app", _birth(10, 20))

    if app_birth == "launched":
        identity = SMOKE._recording_identity(
            status_path, pid_path, app_identity=launched
        )
        assert identity is not None and identity.pid == 4321
    else:
        with pytest.raises(SMOKE.SmokeFailure, match="launched app generation"):
            SMOKE._recording_identity(status_path, pid_path, app_identity=launched)


def test_recording_identity_timeout_recovers_verified_cleanup_targets(
    tmp_path, monkeypatch
):
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    data_dir = tmp_path / "data"
    pid_path = data_dir / ".active/onoats.pid"
    pid_path.parent.mkdir(parents=True)
    command = "/bin/python3 /opt/onoats bot"
    pid_path.write_text(f"4321\nonoats-bot\n{command}\n900.25\n", encoding="utf-8")
    _stub_release_identity(monkeypatch)
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: None)
    monkeypatch.setattr(SMOKE.subprocess, "run", lambda *_args, **_kwargs: None)
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", str(executable.resolve())),
        4321: SMOKE.ProcessRow(1234, 4321, "rec-start", command),
    }
    births = {1234: _birth(10, 20), 4321: _birth(100, 200)}
    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", births.get)
    monkeypatch.setattr(
        SMOKE,
        "_process_executable",
        lambda pid: str(executable.resolve()) if pid == 1234 else "/bin/python3",
    )
    groups = (SMOKE.OwnedProcessGroup(4321, ()),)
    monkeypatch.setattr(SMOKE, "_owned_descendant_groups", lambda *_args: groups)
    cleaned = []
    monkeypatch.setattr(
        SMOKE, "_cleanup_after_failure", lambda *_args, **kwargs: cleaned.append(kwargs)
    )

    def wait(stage, _timeout, _probe):
        if stage == "signed app launch":
            return 1234
        raise SMOKE.SmokeFailure("app-owned recorder identity timed out")

    monkeypatch.setattr(SMOKE, "wait_for", wait)
    with pytest.raises(SMOKE.SmokeFailure, match="identity timed out"):
        SMOKE.run(
            SimpleNamespace(
                app=app,
                data_dir=data_dir,
                release_identity=tmp_path / "release-identity.json",
                smoke_receipt=tmp_path / "receipt.json",
                app_timeout=1,
                recording_timeout=1,
                activity_timeout=1,
                stop_timeout=1,
                transcript_timeout=1,
                me_floor=0.01,
            )
        )
    assert len(cleaned) == 1
    assert cleaned[0]["recorder"].pid == 4321
    assert cleaned[0]["groups"] == groups


@pytest.mark.parametrize("recorder_live", [False, True])
@pytest.mark.parametrize("failure", ["open-timeout", "open-interrupt", "launch-wait"])
def test_installed_smoke_never_signals_an_app_it_did_not_capture_and_quits_it_only_when_idle(
    tmp_path, monkeypatch, capsys, failure, recorder_live
):
    """``open`` timed out before a pid was captured: a process found afterwards is unproven."""
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    data_dir = tmp_path / "data"
    (data_dir / ".active").mkdir(parents=True)
    if recorder_live:
        (data_dir / ".active" / SMOKE.PID_FILENAME).write_text("1\n", encoding="utf-8")
    _stub_release_identity(monkeypatch)
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    launched = {"live": False}
    # Preflight sees no app; once ``open`` ran, the app is live at pid 1234.
    monkeypatch.setattr(
        SMOKE, "_one_app_pid", lambda _app: 1234 if launched["live"] else None
    )

    def fake_open(*_args, **_kwargs):
        launched["live"] = True
        if failure == "open-timeout":
            raise SMOKE.subprocess.TimeoutExpired("open", 10)
        if failure == "open-interrupt":
            raise KeyboardInterrupt
        return None

    monkeypatch.setattr(SMOKE.subprocess, "run", fake_open)
    rows = {1234: SMOKE.ProcessRow(1, 1234, "app-start", str(executable.resolve()))}
    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", {1234: _birth(10, 20)}.get)
    monkeypatch.setattr(
        SMOKE, "_process_executable", lambda _pid: str(executable.resolve())
    )
    cleaned = []
    monkeypatch.setattr(
        SMOKE, "_cleanup_after_failure", lambda *_args, **kwargs: cleaned.append(kwargs)
    )
    quits: list[Path] = []

    def ask_to_quit(path):
        quits.append(path)
        launched["live"] = False
        return True

    monkeypatch.setattr(SMOKE, "_ask_app_to_quit", ask_to_quit)

    def wait(stage, _timeout, _probe):
        raise SMOKE.SmokeFailure(f"{stage} timed out")

    monkeypatch.setattr(SMOKE, "wait_for", wait)
    expected = (
        KeyboardInterrupt
        if failure == "open-interrupt"
        else (
            SMOKE.subprocess.TimeoutExpired
            if failure == "open-timeout"
            else SMOKE.SmokeFailure
        )
    )
    with pytest.raises(expected):
        SMOKE.run(
            SimpleNamespace(
                app=app,
                data_dir=data_dir,
                release_identity=tmp_path / "release-identity.json",
                smoke_receipt=tmp_path / "receipt.json",
                app_timeout=1,
                recording_timeout=1,
                activity_timeout=1,
                stop_timeout=1,
                transcript_timeout=1,
                me_floor=0.01,
            )
        )
    assert len(cleaned) == 1
    assert cleaned[0]["app_identity"] is None, (
        "an uncaptured process must not be signalled"
    )
    err = capsys.readouterr().err
    if recorder_live:
        # A pid record may be a real recording: a quit could drain and stop it.
        assert quits == []
        assert "pid 1234" in err and "NOT signalled" in err
        assert "a recorder may be live" in err
    else:
        # No recorder is provably live (no pid record, no lock), so the app was
        # asked to quit - by path, never by signal - and the run reports it gone.
        assert quits == [app.resolve()]
        assert "it is gone" in err and "NOT signalled" not in err


def test_recorder_idle_lease_is_true_only_when_provably_no_recorder(tmp_path):
    import fcntl
    import os

    active = tmp_path / ".active"
    # No directory yet: the lease creates the lock leaf as the recorder would.
    with SMOKE._recorder_idle_lease(active) as idle:
        assert idle is True
    lock = active / SMOKE.LOCK_FILENAME
    assert lock.is_file()
    # An unlocked leaf: a previous recorder exited.
    with SMOKE._recorder_idle_lease(active) as idle:
        assert idle is True
    # A held exclusive lock is a live recorder.
    holder = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with SMOKE._recorder_idle_lease(active) as idle:
            assert idle is False
    finally:
        os.close(holder)
    # Any pid record means unprovable, even with an unlocked lock.
    pid_record = active / SMOKE.PID_FILENAME
    pid_record.write_text("1\n")
    with SMOKE._recorder_idle_lease(active) as idle:
        assert idle is False
    pid_record.unlink()
    # A symlink or FIFO in the lock leaf is never a safe "idle" answer.
    lock.unlink()
    lock.symlink_to(tmp_path / "elsewhere")
    with SMOKE._recorder_idle_lease(active) as idle:
        assert idle is False
    lock.unlink()
    os.mkfifo(lock)
    with SMOKE._recorder_idle_lease(active) as idle:
        assert idle is False


def test_idle_lease_blocks_a_recorder_start_until_the_app_is_gone(
    tmp_path, monkeypatch
):
    """A Start pressed after the idle proof must not begin a session the quit stops."""
    import fcntl
    import os

    active = tmp_path / ".active"
    app = tmp_path / "Onoats.app"
    seen: dict[str, object] = {}
    state = {"pid": 77}

    def start_recorder() -> bool:
        """What ``runtime._acquire_instance_lock`` does: exclusive, non-blocking."""
        fd = os.open(active / SMOKE.LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        seen["fd"] = fd
        return True

    def ask(_path):
        # The gap Codex described: after the proof, before the quit lands.
        seen["start_during_quit_request"] = start_recorder()
        return True

    def one_app_pid(_app):
        if seen.get("polled"):
            seen["start_during_wait"] = start_recorder()
            state["pid"] = None
        seen["polled"] = True
        return state["pid"]

    monkeypatch.setattr(SMOKE, "_ask_app_to_quit", ask)
    monkeypatch.setattr(SMOKE, "_one_app_pid", one_app_pid)
    monkeypatch.setattr(SMOKE.time, "sleep", lambda _s: None)
    assert SMOKE._quit_unproven_app(app, 77, active_dir=active) is None
    assert seen["start_during_quit_request"] is False
    assert seen["start_during_wait"] is False
    # Once the lease is released the recorder can start normally.
    assert start_recorder() is True
    os.close(seen["fd"])


@pytest.mark.parametrize(
    ("idle", "pid_now", "asked_ok", "gone_after", "expected"),
    [
        (True, 77, True, True, None),
        (False, 77, True, True, "a recorder may be live in the data directory"),
        (True, 99, True, True, "the process no longer matches the installed app"),
        (True, 77, False, True, "the quit request failed"),
        (True, 77, True, False, "it did not quit in time"),
    ],
)
def test_quit_unproven_app_guards_each_precondition(
    tmp_path, monkeypatch, idle, pid_now, asked_ok, gone_after, expected
):
    app = tmp_path / "Onoats.app"
    state = {"pid": pid_now}
    asked: list[Path] = []
    import contextlib

    @contextlib.contextmanager
    def lease(_active):
        yield idle

    monkeypatch.setattr(SMOKE, "_recorder_idle_lease", lease)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: state["pid"])

    def ask(path):
        asked.append(path)
        if gone_after:
            state["pid"] = None
        return asked_ok

    monkeypatch.setattr(SMOKE, "_ask_app_to_quit", ask)
    monkeypatch.setattr(SMOKE.time, "sleep", lambda _s: None)
    result = SMOKE._quit_unproven_app(app, 77, active_dir=tmp_path, timeout=0.05)
    assert result == expected
    # The quit request is only ever sent once every guard has passed.
    assert bool(asked) is (
        expected in (None, "the quit request failed", "it did not quit in time")
    )


def test_ask_app_to_quit_passes_the_path_as_data_and_never_signals(
    tmp_path, monkeypatch
):
    app = tmp_path / 'My "App".app'
    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs

    monkeypatch.setattr(SMOKE.subprocess, "run", fake_run)
    assert SMOKE._ask_app_to_quit(app) is True
    argv = seen["argv"]
    assert argv[0] == "/usr/bin/osascript"
    # The path is argv data, never interpolated into the AppleScript text.
    assert argv[-1] == str(app)
    assert all(str(app) not in part for part in argv[:-1])
    assert seen["kwargs"]["timeout"] == 10

    def failing(*_args, **_kwargs):
        raise SMOKE.subprocess.CalledProcessError(1, "osascript")

    monkeypatch.setattr(SMOKE.subprocess, "run", failing)
    assert SMOKE._ask_app_to_quit(app) is False


@pytest.mark.parametrize("failure_site", ["group-capture", "recorder-discovery"])
def test_installed_smoke_cleanup_survives_late_topology_failures(
    tmp_path, monkeypatch, failure_site
):
    """Every already-verified identity is cleaned despite later discovery races."""
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    data_dir = tmp_path / "data"
    recorder = _recorder_identity()
    app_identity = _app_identity(app)
    cleaned = []

    _stub_release_identity(monkeypatch)
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: None)
    monkeypatch.setattr(SMOKE.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(SMOKE, "_capture_process_identity", lambda _pid: app_identity)
    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: {
            app_identity.pid: SMOKE.ProcessRow(
                1, app_identity.pgid, app_identity.start, app_identity.command
            ),
            recorder.pid: SMOKE.ProcessRow(
                app_identity.pid,
                recorder.pgid,
                recorder.process_start,
                recorder.command,
            ),
        },
    )
    monkeypatch.setattr(
        SMOKE,
        "_process_birth",
        {
            app_identity.pid: app_identity.process_birth,
            recorder.pid: recorder.process_birth,
        }.get,
    )
    monkeypatch.setattr(
        SMOKE, "_cleanup_after_failure", lambda *_args, **kwargs: cleaned.append(kwargs)
    )

    def wait(stage, _timeout, _probe):
        if stage == "signed app launch":
            return app_identity.pid
        if stage == "app-owned recorder identity":
            if failure_site == "recorder-discovery":
                raise SMOKE.SmokeFailure("recorder discovery raced")
            return recorder
        return True

    monkeypatch.setattr(SMOKE, "wait_for", wait)

    def groups(*_args):
        raise SMOKE.SmokeFailure("group topology raced")

    monkeypatch.setattr(SMOKE, "_owned_descendant_groups", groups)
    if failure_site == "recorder-discovery":
        monkeypatch.setattr(
            SMOKE,
            "_cleanup_recording_identity",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                SMOKE.SmokeFailure("cleanup discovery raced")
            ),
        )

    with pytest.raises(SMOKE.SmokeFailure):
        SMOKE.run(
            SimpleNamespace(
                app=app,
                data_dir=data_dir,
                release_identity=tmp_path / "release-identity.json",
                smoke_receipt=tmp_path / "receipt.json",
                app_timeout=1,
                recording_timeout=1,
                activity_timeout=1,
                stop_timeout=1,
                transcript_timeout=1,
                me_floor=0.01,
            )
        )

    assert len(cleaned) == 1
    assert cleaned[0]["app_identity"] == app_identity
    assert cleaned[0]["recorder"] == (
        recorder if failure_site == "group-capture" else None
    )
    assert cleaned[0]["groups"] == ()


def test_installed_smoke_app_cleanup_preserves_argument_bearing_identity(
    tmp_path, monkeypatch
):
    app = tmp_path / "Onoats.app"
    command = f"{(app / 'Contents/MacOS/Onoats').resolve()} --launch-argument smoke"
    identity = _app_identity(app, command=command)
    seen: list[SMOKE.ProcessIdentity] = []
    live = True

    def signal_app(_app, captured, _sig):
        nonlocal live
        seen.append(captured)
        live = False
        return True

    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: (
            {
                identity.pid: SMOKE.ProcessRow(
                    1, identity.pgid, identity.start, identity.command
                )
            }
            if live
            else {}
        ),
    )
    monkeypatch.setattr(
        SMOKE, "_process_birth", lambda pid: identity.process_birth if live else None
    )
    monkeypatch.setattr(
        SMOKE,
        "_process_executable",
        lambda _pid: str((app / "Contents/MacOS/Onoats").resolve()),
    )
    monkeypatch.setattr(SMOKE, "_signal_app", signal_app)
    SMOKE._cleanup_after_failure(app, app_identity=identity, timeout=0.01)

    assert seen == [identity]
    assert seen[0].command == command


def test_installed_smoke_rejects_birth_collision_around_topology_snapshot(
    tmp_path, monkeypatch
):
    status_path = tmp_path / "onoats.status.json"
    pid_path = tmp_path / "onoats.pid"
    status_path.write_text(
        json.dumps({"running": True, "pid": 4321, "start_time": 900.25}),
        encoding="utf-8",
    )
    pid_path.write_text("4321\nmarker\ncommand\n900.25\n", encoding="utf-8")
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "same-second", "/app"),
        4321: SMOKE.ProcessRow(1234, 4321, "same-second", "/onoats bot"),
    }
    recorder_births = iter((_birth(20, 100), _birth(20, 101)))
    calls: list[str] = []

    def processes():
        calls.append("ps")
        return rows

    def birth(pid):
        calls.append(f"birth-{pid}")
        if pid == 4321:
            return next(recorder_births)
        return _birth(10, 100)

    monkeypatch.setattr(SMOKE, "_processes", processes)
    monkeypatch.setattr(SMOKE, "_process_birth", birth)

    app_identity = SMOKE.ProcessIdentity(
        1234, 1234, "same-second", "/app", _birth(10, 100)
    )
    assert (
        SMOKE._recording_identity(status_path, pid_path, app_identity=app_identity)
        is None
    )
    ps_positions = [index for index, value in enumerate(calls) if value == "ps"]
    assert len(ps_positions) == 2
    assert calls.index("birth-4321") < ps_positions[1]
    assert (
        max(index for index, value in enumerate(calls) if value == "birth-4321")
        > ps_positions[1]
    )


@pytest.mark.parametrize("app_present", [False, True])
@pytest.mark.parametrize("display_artifact", ["none", "status", "telemetry"])
@pytest.mark.parametrize("generation", ["valid", "foreign"])
def test_recording_timeout_cleanup_discovery_whole_state_space(
    tmp_path, monkeypatch, app_present, display_artifact, generation
):
    """Cleanup authority comes from PID + birth + ancestry, never UI records."""
    app_pid, recorder_pid = 1234, 4321
    command = "/opt/onoats/bin/onoats bot"
    pid_path = tmp_path / "onoats.pid"
    pid_path.write_text(
        f"{recorder_pid}\nonoats-bot\n{command}\n900.25\n", encoding="utf-8"
    )
    if display_artifact != "none":
        (tmp_path / display_artifact).write_text("partial", encoding="utf-8")
    rows = {recorder_pid: SMOKE.ProcessRow(app_pid, recorder_pid, "rec-start", command)}
    if app_present:
        rows[app_pid] = SMOKE.ProcessRow(1, app_pid, "app-start", "/app")
    if generation == "foreign":
        rows[recorder_pid] = rows[recorder_pid]._replace(command="/tmp/foreign")
    births = {
        app_pid: _birth(10, 20),
        recorder_pid: _birth(100, 200),
    }
    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", births.get)

    identity = SMOKE._cleanup_recording_identity(pid_path, app_pid=app_pid)
    assert (identity is not None) is (generation == "valid")
    if identity is not None:
        assert identity.pid == recorder_pid


@pytest.mark.parametrize(
    ("app_matches", "recorder_matches", "expected"),
    [
        (True, True, [(4321, signal.SIGTERM), (1234, signal.SIGTERM)]),
        (True, False, [(1234, signal.SIGTERM)]),
        (False, True, [(4321, signal.SIGTERM)]),
    ],
    ids=["owned-recorder-and-app", "foreign-recorder", "foreign-app-root"],
)
def test_installed_smoke_failure_cleanup_signals_only_verified_owned_identities(
    tmp_path, monkeypatch, app_matches, recorder_matches, expected
):
    app = tmp_path / "Build Output" / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    app_pid, recorder_pid = 1234, 4321
    expected_recorder_command = "/opt/onoats/bin/onoats bot"
    processes = {
        app_pid: SMOKE.ProcessRow(
            1,
            app_pid,
            "app-start",
            executable if app_matches else "/tmp/foreign-app",
        ),
        recorder_pid: SMOKE.ProcessRow(
            app_pid,
            recorder_pid,
            "recorder-start",
            expected_recorder_command if recorder_matches else "/tmp/foreign-recorder",
        ),
    }
    signalled: list[tuple[int, signal.Signals]] = []

    def kill(pid: int, sig: signal.Signals) -> None:
        signalled.append((pid, sig))
        processes.pop(pid, None)

    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(processes))
    monkeypatch.setattr(SMOKE.os, "kill", kill)
    app_birth = _birth(10, 20)
    recorder_birth = _birth(30, 40)
    monkeypatch.setattr(
        SMOKE,
        "_process_birth",
        lambda pid: {app_pid: app_birth, recorder_pid: recorder_birth}.get(pid),
    )
    identity = _recorder_identity(
        command=expected_recorder_command,
        process_start="recorder-start",
        process_birth=recorder_birth,
    )
    SMOKE._cleanup_after_failure(
        app,
        app_identity=_app_identity(app, pid=app_pid, process_birth=app_birth),
        recorder=identity,
        status_path=tmp_path / "status.json",
        pid_path=tmp_path / "pid",
        timeout=0.01,
    )
    assert signalled == expected


def test_installed_smoke_cleanup_attempts_app_after_recorder_signal_failure(
    tmp_path, monkeypatch
):
    app = tmp_path / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    app_pid, recorder_pid = 1234, 4321
    command = "/opt/onoats/bin/onoats bot"
    processes = {
        app_pid: SMOKE.ProcessRow(1, app_pid, "app-start", executable),
        recorder_pid: SMOKE.ProcessRow(
            app_pid, recorder_pid, "recorder-start", command
        ),
    }
    attempted: list[int] = []

    def kill(pid: int, _sig: signal.Signals) -> None:
        attempted.append(pid)
        if pid == recorder_pid:
            raise PermissionError("injected recorder cleanup failure")
        processes.pop(pid, None)

    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(processes))
    app_birth = _birth(10, 20)
    recorder_birth = _birth(30, 40)
    monkeypatch.setattr(
        SMOKE,
        "_process_birth",
        lambda pid: {app_pid: app_birth, recorder_pid: recorder_birth}.get(pid),
    )
    monkeypatch.setattr(SMOKE.os, "kill", kill)
    with pytest.raises(SMOKE.SmokeFailure, match="injected recorder cleanup failure"):
        SMOKE._cleanup_after_failure(
            app,
            app_identity=_app_identity(app, pid=app_pid, process_birth=app_birth),
            recorder=_recorder_identity(
                command=command,
                process_start="recorder-start",
                process_birth=recorder_birth,
            ),
            status_path=tmp_path / "status.json",
            pid_path=tmp_path / "pid",
            timeout=0.01,
        )
    assert attempted == [recorder_pid, recorder_pid, app_pid]


def test_installed_smoke_group_cleanup_survives_reaped_leader_and_rejects_reuse(
    monkeypatch,
):
    member_birth = _birth(50, 60)
    member = SMOKE.ProcessIdentity(
        pid=5002,
        pgid=5001,
        start="member-start",
        command="/capturer/helper",
        process_birth=member_birth,
    )
    group = SMOKE.OwnedProcessGroup(5001, (member,))
    processes = {5002: SMOKE.ProcessRow(1, 5001, "member-start", "/capturer/helper")}
    signalled = []
    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(processes))
    births = {5002: member_birth}
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    assert SMOKE._signal_owned_group(group, signal.SIGKILL) is True
    processes[5002] = SMOKE.ProcessRow(1, 5001, "reused-start", "/capturer/helper")
    births[5002] = _birth(50, 61)
    assert SMOKE._signal_owned_group(group, signal.SIGKILL) is False
    assert signalled == [(5002, signal.SIGKILL)]


@pytest.mark.parametrize("app_state", ["live", "gone", "recycled"])
@pytest.mark.parametrize("recorder_state", ["live", "gone", "recycled"])
@pytest.mark.parametrize("group_state", ["live", "reaped", "recycled"])
def test_installed_smoke_captured_identity_cleanup_whole_state_space(
    tmp_path, monkeypatch, app_state, recorder_state, group_state
):
    """Captured ownership survives app exit; kernel generation gates signals."""
    app = tmp_path / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    app_birth = _birth(10, 100)
    recorder_birth = _birth(20, 200)
    member_birth = _birth(30, 300)
    recycled_birth = _birth(30, 301)  # same second, different kernel generation
    rows: dict[int, object] = {}
    births: dict[int, object] = {}
    if app_state != "gone":
        rows[1234] = SMOKE.ProcessRow(1, 1234, "same-second", executable)
        births[1234] = app_birth if app_state == "live" else recycled_birth
    if recorder_state != "gone":
        rows[4321] = SMOKE.ProcessRow(
            1, 4321, "same-second", "/opt/onoats/bin/onoats bot"
        )
        births[4321] = recorder_birth if recorder_state == "live" else recycled_birth
    if group_state != "reaped":
        rows[5002] = SMOKE.ProcessRow(1, 5001, "same-second", "/capturer/helper")
        births[5002] = member_birth if group_state == "live" else recycled_birth

    recorder = _recorder_identity(
        process_start="same-second", process_birth=recorder_birth
    )
    member = SMOKE.ProcessIdentity(
        pid=5002,
        pgid=5001,
        start="same-second",
        command="/capturer/helper",
        process_birth=member_birth,
    )
    groups = (SMOKE.OwnedProcessGroup(5001, (member,)),)
    pid_signals: list[tuple[int, signal.Signals]] = []

    def kill(pid, sig):
        pid_signals.append((pid, sig))
        rows.pop(pid, None)
        births.pop(pid, None)

    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", kill)
    SMOKE._cleanup_after_failure(
        app,
        app_identity=_app_identity(app, start="same-second", process_birth=app_birth),
        recorder=recorder,
        status_path=tmp_path / "status.json",
        pid_path=tmp_path / "pid",
        groups=groups,
        timeout=0.01,
    )

    assert ((4321, signal.SIGTERM) in pid_signals) is (recorder_state == "live")
    assert ((1234, signal.SIGTERM) in pid_signals) is (app_state == "live")
    assert ((5002, signal.SIGTERM) in pid_signals) is (group_state == "live")
    assert all(pid in {1234, 4321, 5002} for pid, _sig in pid_signals)


@pytest.mark.parametrize(
    ("exit_after", "expected_signals", "expected_final", "raises"),
    [
        ("term", [signal.SIGTERM], "gone", False),
        ("kill", [signal.SIGTERM, signal.SIGKILL], "gone", False),
        ("never", [signal.SIGTERM, signal.SIGKILL], "surviving", True),
    ],
)
def test_installed_smoke_cleanup_target_runs_complete_term_kill_wait_contract(
    monkeypatch, exit_after, expected_signals, expected_final, raises
):
    birth = _birth(90, 900)
    identity = SMOKE.ProcessIdentity(
        pid=6001,
        pgid=6001,
        start="captured-start",
        command="/captured/process",
        process_birth=birth,
    )
    rows = {6001: SMOKE.ProcessRow(1, 6001, "captured-start", "/captured/process")}
    births = {6001: birth}
    signals = []

    def send(target, sig):
        assert target is identity
        signals.append(sig)
        if exit_after == "term" or (exit_after == "kill" and sig == signal.SIGKILL):
            rows.clear()
            births.clear()
        return True

    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    result, failures = SMOKE._cleanup_captured_target(
        "fixture",
        identity,
        matches=SMOKE._identity_matches,
        send=send,
        timeout=0,
    )

    assert signals == expected_signals
    assert result.final_state == expected_final
    assert bool(failures) is raises


def test_installed_smoke_cleanup_reports_survivor_after_attempting_every_target(
    tmp_path, monkeypatch
):
    app = tmp_path / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    app_birth = _birth(10, 10)
    recorder_birth = _birth(20, 20)
    member_birth = _birth(30, 30)
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", executable),
        4321: SMOKE.ProcessRow(1, 4321, "rec-start", "/opt/onoats/bin/onoats bot"),
        5002: SMOKE.ProcessRow(1, 5001, "member-start", "/capturer/helper"),
    }
    births = {1234: app_birth, 4321: recorder_birth, 5002: member_birth}
    signals = []

    def kill(pid, sig):
        signals.append((pid, sig))
        if pid != 4321:
            rows.pop(pid, None)
            births.pop(pid, None)

    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", kill)
    group = SMOKE.OwnedProcessGroup(
        5001,
        (
            SMOKE.ProcessIdentity(
                5002, 5001, "member-start", "/capturer/helper", member_birth
            ),
        ),
    )

    with pytest.raises(SMOKE.SmokeFailure, match="recorder pid 4321 survived SIGKILL"):
        SMOKE._cleanup_after_failure(
            app,
            app_identity=_app_identity(
                app, pid=1234, start="app-start", process_birth=app_birth
            ),
            recorder=_recorder_identity(
                pid=4321,
                command="/opt/onoats/bin/onoats bot",
                process_start="rec-start",
                process_birth=recorder_birth,
            ),
            groups=(group,),
            timeout=0,
        )

    assert (4321, signal.SIGTERM) in signals
    assert (4321, signal.SIGKILL) in signals
    assert (5002, signal.SIGTERM) in signals
    assert (1234, signal.SIGTERM) in signals


def test_installed_smoke_rechecks_kernel_birth_before_each_group_signal(monkeypatch):
    captured = _birth(40, 400)
    births = {5002: captured}
    member = SMOKE.ProcessIdentity(
        pid=5002,
        pgid=5001,
        start="same-second",
        command="/capturer/helper",
        process_birth=captured,
    )
    group = SMOKE.OwnedProcessGroup(5001, (member,))
    rows = {5002: SMOKE.ProcessRow(1, 5001, "same-second", "/capturer/helper")}
    signalled = []

    def kill(pid, sig):
        signalled.append((pid, sig))
        births[5002] = _birth(40, 401)

    monkeypatch.setattr(SMOKE, "_processes", lambda: rows)
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", kill)

    assert SMOKE._signal_owned_group(group, signal.SIGTERM) is True
    assert SMOKE._signal_owned_group(group, signal.SIGKILL) is False
    assert signalled == [(5002, signal.SIGTERM)]


@pytest.mark.parametrize("captured_state", ["live", "gone", "recycled"])
@pytest.mark.parametrize("foreign_member_present", [False, True])
def test_installed_smoke_group_cleanup_signals_only_exact_captured_members(
    monkeypatch, captured_state, foreign_member_present
):
    captured_birth = _birth(70, 700)
    member = SMOKE.ProcessIdentity(
        pid=5002,
        pgid=5001,
        start="captured-start",
        command="/capturer/helper",
        process_birth=captured_birth,
    )
    group = SMOKE.OwnedProcessGroup(5001, (member,))
    rows = {}
    births = {}
    if captured_state != "gone":
        rows[5002] = SMOKE.ProcessRow(1, 5001, "captured-start", "/capturer/helper")
        births[5002] = captured_birth if captured_state == "live" else _birth(70, 701)
    if foreign_member_present:
        rows[5999] = SMOKE.ProcessRow(1, 5001, "foreign-start", "/foreign/helper")
        births[5999] = _birth(80, 800)
    signals = []

    monkeypatch.setattr(SMOKE, "_processes", lambda: dict(rows))
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(
        SMOKE.os,
        "killpg",
        lambda *_args: pytest.fail("group-wide signalling exceeds captured authority"),
    )

    assert SMOKE._signal_owned_group(group, signal.SIGTERM) is (
        captured_state == "live"
    )
    assert signals == ([(5002, signal.SIGTERM)] if captured_state == "live" else [])


def test_installed_smoke_cleanup_attempts_recorder_groups_and_app_independently(
    tmp_path, monkeypatch
):
    app = tmp_path / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    monkeypatch.setattr(SMOKE, "_process_executable", lambda _pid: executable)
    app_birth = _birth(10, 10)
    recorder_birth = _birth(20, 20)
    member_birth = _birth(30, 30)
    rows = {
        1234: SMOKE.ProcessRow(1, 1234, "app-start", executable),
        4321: SMOKE.ProcessRow(1, 4321, "rec-start", "/opt/onoats/bin/onoats bot"),
        5002: SMOKE.ProcessRow(1, 5001, "member-start", "/capturer/helper"),
    }
    births = {1234: app_birth, 4321: recorder_birth, 5002: member_birth}
    attempted: list[tuple[str, int]] = []

    def kill(pid, _sig):
        attempted.append(("pid", pid))
        raise PermissionError(f"pid-{pid}")

    monkeypatch.setattr(SMOKE, "_processes", lambda: rows)
    monkeypatch.setattr(SMOKE, "_process_birth", lambda pid: births.get(pid))
    monkeypatch.setattr(SMOKE.os, "kill", kill)
    group = SMOKE.OwnedProcessGroup(
        5001,
        (
            SMOKE.ProcessIdentity(
                pid=5002,
                pgid=5001,
                start="member-start",
                command="/capturer/helper",
                process_birth=member_birth,
            ),
        ),
    )

    with pytest.raises(SMOKE.SmokeFailure) as raised:
        SMOKE._cleanup_after_failure(
            app,
            app_identity=_app_identity(app, process_birth=app_birth),
            recorder=_recorder_identity(process_birth=recorder_birth),
            status_path=tmp_path / "status.json",
            pid_path=tmp_path / "pid",
            groups=(group,),
            timeout=0.01,
        )
    assert {("pid", 4321), ("pid", 5002), ("pid", 1234)} <= set(attempted)
    message = str(raised.value)
    assert "pid-4321" in message
    assert "pid-5002" in message
    assert "pid-1234" in message


def test_installed_smoke_requires_new_canonical_me_without_exposing_text(
    tmp_path, capsys
):
    session = tmp_path / "pending/session.jsonl"
    session.parent.mkdir(parents=True)
    private_text = "private words must never enter smoke output"
    session.write_text(
        json.dumps({"type": "session_meta", "run_id": RUN_ID})
        + "\n"
        + json.dumps({"type": "utterance", "source": "them", "text": private_text})
        + "\n",
        encoding="utf-8",
    )
    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is None
    with session.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"type": "utterance", "source": "me", "text": private_text})
            + "\n"
        )
    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is True
    assert private_text not in SMOKE.__doc__
    captured = capsys.readouterr()
    assert private_text not in captured.out + captured.err


def _write_run_file(
    path: Path,
    run_id: str | None,
    *entries: dict[str, object],
    header_first: bool = True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {"type": "session_meta"}
    if run_id is not None:
        header["run_id"] = run_id
    lines = [json.dumps(header, separators=(",", ":"))]
    lines.extend(json.dumps(entry, separators=(",", ":")) for entry in entries)
    if not header_first:
        lines[0], lines[1] = lines[1], lines[0]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("source", "text", "expected"),
    [
        ("me", "attested speech", True),
        ("them", "attested speech", None),
        ("me", "   ", None),
        (None, "attested speech", None),
    ],
)
def test_installed_smoke_accepts_only_canonical_me_from_attested_run(
    tmp_path, source, text, expected
):
    _write_run_file(
        tmp_path / "pending/session.jsonl",
        RUN_ID,
        {"type": "utterance", "source": source, "text": text},
    )

    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is expected


def test_installed_smoke_accepts_continuation_file_with_same_attested_id(tmp_path):
    _write_run_file(
        tmp_path / "pending/first.jsonl",
        RUN_ID,
        {"type": "utterance", "source": "them", "text": "other branch"},
    )
    _write_run_file(
        tmp_path / "pending/continuation.jsonl",
        RUN_ID,
        {"type": "utterance", "source": "me", "text": "continuation"},
    )

    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is True


def test_installed_smoke_rejects_renamed_copied_and_hard_linked_old_run(tmp_path):
    active = tmp_path / ".active/old.jsonl"
    _write_run_file(
        active,
        OLD_RUN_ID,
        {"type": "utterance", "source": "me", "text": "historical secret"},
    )
    pending = tmp_path / "pending"
    pending.mkdir()
    renamed = pending / "renamed.jsonl"
    active.rename(renamed)
    copied = pending / "copied.jsonl"
    copied.write_bytes(renamed.read_bytes())
    os.link(renamed, pending / "hard-linked.jsonl")

    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is None


@pytest.mark.parametrize("header", ["missing", "malformed", "non-first"])
def test_installed_smoke_rejects_unattested_jsonl_headers(tmp_path, header):
    path = tmp_path / "pending/session.jsonl"
    path.parent.mkdir(parents=True)
    utterance = {"type": "utterance", "source": "me", "text": "private"}
    if header == "missing":
        path.write_text(json.dumps(utterance) + "\n", encoding="utf-8")
    elif header == "malformed":
        path.write_text("{not-json}\n" + json.dumps(utterance) + "\n", encoding="utf-8")
    else:
        _write_run_file(path, RUN_ID, utterance, header_first=False)

    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is None


def test_installed_smoke_multiple_new_ids_do_not_override_telemetry_attestation(
    tmp_path,
):
    _write_run_file(
        tmp_path / "pending/newer-looking.jsonl",
        OLD_RUN_ID,
        {"type": "utterance", "source": "me", "text": "wrong run"},
    )
    _write_run_file(
        tmp_path / "pending/attested.jsonl",
        RUN_ID,
        {"type": "utterance", "source": "them", "text": "right run, wrong source"},
    )
    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is None


def test_installed_smoke_header_and_utterances_share_one_descriptor(
    tmp_path, monkeypatch
):
    path = tmp_path / "pending/session.jsonl"
    _write_run_file(
        path,
        RUN_ID,
        {"type": "utterance", "source": "them", "text": "original generation"},
    )
    replacement = tmp_path / "replacement.tmp"
    _write_run_file(
        replacement,
        RUN_ID,
        {"type": "utterance", "source": "me", "text": "replacement generation"},
    )
    original_reader = SMOKE._bounded_jsonl_lines
    replaced = False

    def replacing_reader(candidate, **kwargs):
        nonlocal replaced
        for entry in original_reader(candidate, **kwargs):
            if not replaced:
                replaced = True
                os.replace(replacement, path)
            yield entry

    monkeypatch.setattr(SMOKE, "_bounded_jsonl_lines", replacing_reader)

    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is None
    assert replaced is True


@pytest.mark.parametrize(
    ("deadline", "ticks", "entries", "expected"),
    [
        (None, [], [{"source": "me", "text": "early"}], True),
        (1.0, [0.0, 0.0, 0.0], [{"source": "me", "text": "early"}], True),
        (
            1.0,
            [0.0, 0.0, 0.0, 0.0],
            [{"source": "them", "text": "first"}, {"source": "me", "text": "late"}],
            True,
        ),
        (1.0, [0.0, 0.0, 0.0, 0.0], [{"source": "them", "text": "none"}], None),
        (1.0, [1.0], [{"source": "me", "text": "unread"}], "timeout"),
        (
            1.0,
            [0.0, 0.0, 0.0, 1.0],
            [{"source": "them", "text": "first"}, {"source": "me", "text": "late"}],
            "timeout",
        ),
    ],
    ids=[
        "unbounded",
        "future-early",
        "future-late",
        "future-absent",
        "expired",
        "mid-scan",
    ],
)
def test_installed_smoke_transcript_deadline_whole_state_space(
    tmp_path, deadline, ticks, entries, expected
):
    path = tmp_path / "pending/session.jsonl"
    _write_run_file(
        path,
        RUN_ID,
        *(
            {"type": "utterance", "source": entry["source"], "text": entry["text"]}
            for entry in entries
        ),
    )
    values = iter(ticks)
    last = ticks[-1] if ticks else 0.0

    def clock():
        return next(values, last)

    if expected == "timeout":
        with pytest.raises(SMOKE.SmokeFailure, match="timed out"):
            SMOKE._new_me_utterance(tmp_path, RUN_ID, deadline=deadline, clock=clock)
    else:
        assert (
            SMOKE._new_me_utterance(tmp_path, RUN_ID, deadline=deadline, clock=clock)
            is expected
        )


def _sized_utterance_line(size: int) -> bytes:
    empty = json.dumps(
        {"type": "utterance", "source": "me", "text": ""},
        separators=(",", ":"),
    ).encode()
    assert size >= len(empty)
    line = json.dumps(
        {"type": "utterance", "source": "me", "text": "x" * (size - len(empty))},
        separators=(",", ":"),
    ).encode()
    assert len(line) == size
    return line


def test_installed_smoke_jsonl_reader_enforces_exact_one_mib_line_cap(tmp_path):
    cap = SMOKE.JSONL_LINE_LIMIT
    path = tmp_path / "pending/session.jsonl"
    path.parent.mkdir(parents=True)
    header = json.dumps({"type": "session_meta", "run_id": RUN_ID}).encode()
    path.write_bytes(header + b"\n" + _sized_utterance_line(cap) + b"\n")
    assert SMOKE._new_me_utterance(tmp_path, RUN_ID) is True

    path.write_bytes(header + b"\n" + _sized_utterance_line(cap + 1) + b"\n")
    with pytest.raises(SMOKE.SmokeFailure, match="line limit"):
        SMOKE._new_me_utterance(tmp_path, RUN_ID)


def test_installed_smoke_unterminated_oversized_line_is_secret_safe(tmp_path, capsys):
    secret = "NEVER-PRINT-PRIVATE-TRANSCRIPT"
    path = tmp_path / "pending/session.jsonl"
    path.parent.mkdir(parents=True)
    header = json.dumps({"type": "session_meta", "run_id": RUN_ID}).encode()
    path.write_bytes(header + b"\n" + secret.encode() + b"x" * SMOKE.JSONL_LINE_LIMIT)

    with pytest.raises(SMOKE.SmokeFailure) as raised:
        SMOKE._new_me_utterance(tmp_path, RUN_ID)
    assert secret not in str(raised.value)
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


def test_installed_smoke_prelaunch_scan_rejects_unclassifiable_existing_file(
    tmp_path,
):
    path = tmp_path / "pending/existing.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"type":"utterance","source":"me","text":"private"}\n')

    with pytest.raises(SMOKE.SmokeFailure, match="pre-launch"):
        SMOKE._prelaunch_run_ids(tmp_path)


def _exercise_activity_probe(
    tmp_path, monkeypatch, telemetry: dict[str, object]
) -> None:
    app = tmp_path / "Onoats.app"
    executable = app / "Contents/MacOS/Onoats"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    data_dir = tmp_path / "data"
    telemetry_path = data_dir / ".active/onoats.ui.json"
    telemetry_path.parent.mkdir(parents=True)
    telemetry_path.write_text(json.dumps(telemetry), encoding="utf-8")
    recorder = _recorder_identity()

    _stub_release_identity(monkeypatch)
    monkeypatch.setattr(SMOKE, "_verify_signed_app", lambda _app: None)
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: None)
    monkeypatch.setattr(SMOKE.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: {
            1234: SMOKE.ProcessRow(1, 1234, "app-start", str(executable.resolve()))
        },
    )
    monkeypatch.setattr(SMOKE, "_owned_descendant_groups", lambda *_args: ())
    monkeypatch.setattr(SMOKE, "_cleanup_after_failure", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(SMOKE.time, "time", lambda: 1000.0)
    if hasattr(SMOKE, "_process_birth"):
        monkeypatch.setattr(SMOKE, "_process_birth", lambda _pid: _birth(10, 20))

    def fake_wait(stage, _timeout, probe):
        if stage == "signed app launch":
            return 1234
        if stage == "app-owned recorder identity":
            return recorder
        if stage == "fresh non-zero Me activity":
            value = probe()
            if value is None:
                raise SMOKE.SmokeFailure("fresh non-zero Me activity rejected")
            return value
        return True

    monkeypatch.setattr(SMOKE, "wait_for", fake_wait)
    SMOKE.run(
        SimpleNamespace(
            app=app,
            data_dir=data_dir,
            release_identity=tmp_path / "release-identity.json",
            app_timeout=1,
            recording_timeout=1,
            activity_timeout=1,
            stop_timeout=1,
            transcript_timeout=1,
            me_floor=0.01,
        )
    )


def _telemetry(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema": 2,
        "pid": 4321,
        "start_epoch": 900.25,
        "transcript_run_id": RUN_ID,
        "updated_at": 1000.0,
        "audio": {"me": {"level": 0.5, "observed_at": 1000.0}, "them": None},
        "stt": {
            "me": {"state": "ready", "detail": None},
            "them": {"state": "ready", "detail": None},
            "aggregate": "ready",
        },
    }
    value.update(overrides)
    return value


@pytest.mark.parametrize("level", [-0.0, 0.0, 0.01])
def test_installed_smoke_me_floor_is_strictly_greater(tmp_path, monkeypatch, level):
    telemetry = _telemetry(
        audio={"me": {"level": level, "observed_at": 1000.0}, "them": None}
    )
    with pytest.raises(SMOKE.SmokeFailure, match="Me activity rejected"):
        _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


@pytest.mark.parametrize("level", [0.0100001, 1.0])
def test_installed_smoke_accepts_finite_in_range_level_above_floor(
    tmp_path, monkeypatch, level
):
    telemetry = _telemetry(
        audio={"me": {"level": level, "observed_at": 1000.0}, "them": None}
    )
    _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


@pytest.mark.parametrize("level", [-0.000001, 1.0000001, math.nan, math.inf, -math.inf])
def test_installed_smoke_rejects_nonfinite_and_out_of_range_levels(
    tmp_path, monkeypatch, level
):
    telemetry = _telemetry(
        audio={"me": {"level": level, "observed_at": 1000.0}, "them": None}
    )
    with pytest.raises(SMOKE.SmokeFailure, match="Me activity rejected"):
        _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


@pytest.mark.parametrize(
    ("updated_at", "observed_at"),
    [
        (994.999, 1000.0),
        (1000.001, 1000.0),
        (1000.0, 998.999),
        (1000.0, 1000.001),
        (math.nan, 1000.0),
        (1000.0, math.inf),
    ],
)
def test_installed_smoke_rejects_stale_future_and_nonfinite_telemetry_times(
    tmp_path, monkeypatch, updated_at, observed_at
):
    telemetry = _telemetry(
        updated_at=updated_at,
        audio={"me": {"level": 0.5, "observed_at": observed_at}, "them": None},
    )
    with pytest.raises(SMOKE.SmokeFailure, match="Me activity rejected"):
        _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


@pytest.mark.parametrize("field", ["pid", "start_epoch"])
def test_installed_smoke_rejects_telemetry_owner_mismatch(tmp_path, monkeypatch, field):
    telemetry = _telemetry(**{field: 9999})
    with pytest.raises(SMOKE.SmokeFailure, match="ownership"):
        _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


@pytest.mark.parametrize("floor", [math.nan, math.inf, -math.inf, -0.0001, 1.0001])
def test_installed_smoke_rejects_invalid_me_floor_before_any_external_action(
    tmp_path, monkeypatch, floor
):
    touched: list[str] = []
    monkeypatch.setattr(
        SMOKE, "_verify_signed_app", lambda _app: touched.append("verify")
    )
    monkeypatch.setattr(SMOKE, "_one_app_pid", lambda _app: touched.append("discover"))
    monkeypatch.setattr(
        SMOKE.subprocess,
        "run",
        lambda *_args, **_kwargs: touched.append("launch"),
    )
    with pytest.raises(SMOKE.SmokeFailure, match="me-floor"):
        SMOKE.run(
            SimpleNamespace(
                app=tmp_path / "Onoats.app",
                data_dir=tmp_path / "data",
                me_floor=floor,
            )
        )
    assert touched == []


@pytest.mark.parametrize("field", sorted(SMOKE.TIMEOUT_DEFAULTS))
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 0.0, -0.01])
def test_installed_smoke_rejects_every_unbounded_timeout_before_external_action(
    tmp_path, monkeypatch, field, value
):
    touched: list[str] = []
    monkeypatch.setattr(
        SMOKE, "_invalidate_receipt", lambda *_: touched.append("receipt")
    )
    monkeypatch.setattr(
        SMOKE, "_verify_signed_app", lambda *_: touched.append("verify")
    )
    values = dict(SMOKE.TIMEOUT_DEFAULTS)
    values[field] = value
    with pytest.raises(SMOKE.SmokeFailure, match="finite and greater than zero"):
        SMOKE.run(
            SimpleNamespace(
                app=tmp_path / "Onoats.app",
                data_dir=tmp_path / "data",
                release_identity=tmp_path / "identity.json",
                smoke_receipt=tmp_path / "receipt.json",
                me_floor=0.01,
                **values,
            )
        )
    assert touched == []


def test_installed_smoke_consumes_shared_telemetry_freshness_authority(
    tmp_path, monkeypatch
):
    telemetry = _telemetry(
        updated_at=999.0,
        audio={"me": {"level": 0.5, "observed_at": 999.0}, "them": None},
    )
    monkeypatch.setattr(SMOKE, "SNAPSHOT_EXPIRY_SECONDS", 0.5)
    with pytest.raises(SMOKE.SmokeFailure, match="Me activity rejected"):
        _exercise_activity_probe(tmp_path, monkeypatch, telemetry)


def test_native_smoke_loads_contract_from_exact_checkout_source():
    source = SMOKE_PATH.read_text(encoding="utf-8")
    assert (
        'Path(__file__).resolve().parents[1] / "src/onoats_contracts/ui_telemetry.py"'
        in source
    )
    probe = source.split("def nonzero_me()", 1)[1].split(
        "transcript_run_id = wait_for", 1
    )[0]
    assert "UI_TELEMETRY_SCHEMA_VERSION" in probe
    assert "SNAPSHOT_EXPIRY_SECONDS" in probe
    assert "AUDIO_OBSERVATION_EXPIRY_SECONDS" in probe
    assert "<= 5.0" not in probe
    assert "<= 1.0" not in probe


def test_native_smoke_telemetry_filename_is_the_contract_constant():
    """The smoke's telemetry path comes from the shared contract, not a copy."""
    import onoats_contracts.ui_telemetry as contract

    from onoats import ui_telemetry

    assert SMOKE.UI_TELEMETRY_FILENAME == contract.UI_TELEMETRY_FILENAME
    assert ui_telemetry.UI_TELEMETRY_FILENAME is contract.UI_TELEMETRY_FILENAME
    source = SMOKE_PATH.read_text(encoding="utf-8")
    assert contract.UI_TELEMETRY_FILENAME not in source
    assert (
        "telemetry_path = data_dir / ACTIVE_DIRNAME / UI_TELEMETRY_FILENAME" in source
    )


def test_native_smoke_recorder_authority_literals_match_their_python_owners():
    """The smoke's status/PID names and PID marker cannot drift from the owners."""
    from onoats import status
    from onoats._vendor import pid

    assert SMOKE.STATUS_FILENAME == status.STATUS_FILENAME
    assert SMOKE.PID_FILENAME == pid.PID_FILENAME == cli.PID_FILENAME
    assert SMOKE.PID_MARKER == pid.PID_MARKER
    assert SMOKE.ACTIVE_DIRNAME == status._ACTIVE_DIR
    from onoats import runtime

    assert SMOKE.LOCK_FILENAME == runtime.LOCK_FILENAME
    assert status.status_path(Path("/d")) == (
        Path("/d") / SMOKE.ACTIVE_DIRNAME / SMOKE.STATUS_FILENAME
    )
    # Every use goes through the named constants: each literal occurs once,
    # at its definition.
    source = SMOKE_PATH.read_text(encoding="utf-8")
    for literal in (
        status.STATUS_FILENAME,
        pid.PID_FILENAME,
        pid.PID_MARKER,
        runtime.LOCK_FILENAME,
    ):
        assert source.count(f'"{literal}"') == 1, literal
    assert '".active' not in source.replace('ACTIVE_DIRNAME = ".active"', "")


def _write_stopped_status(path: Path, **overrides: object) -> None:
    status: dict[str, object] = {
        "running": False,
        "pid": 4321,
        "start_time": 900.25,
        "exit_reason": "graceful",
        "supervisor_rc": None,
        "last_error": None,
    }
    status.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(status), encoding="utf-8")


def test_installed_smoke_accepts_matching_canonical_graceful_stop(tmp_path):
    status_path = tmp_path / ".active/onoats.status.json"
    _write_stopped_status(status_path)
    assert (
        SMOKE._graceful_stop_evidence(
            status_path, recorder_pid=4321, start_epoch=900.25
        )
        is True
    )


def test_installed_smoke_rejects_matching_crash_stop_immediately(tmp_path):
    status_path = tmp_path / ".active/onoats.status.json"
    _write_stopped_status(
        status_path,
        exit_reason="fatal_error_frame",
        supervisor_rc=1,
        last_error="capture ended",
    )
    with pytest.raises(SMOKE.SmokeFailure, match="canonical graceful exit"):
        SMOKE._graceful_stop_evidence(
            status_path, recorder_pid=4321, start_epoch=900.25
        )


@pytest.mark.parametrize(
    "identity",
    [{"pid": 9999}, {"start_time": 899.0}],
    ids=["foreign-pid", "stale-epoch"],
)
def test_installed_smoke_foreign_or_stale_stop_stays_bounded(tmp_path, identity):
    status_path = tmp_path / ".active/onoats.status.json"
    _write_stopped_status(status_path, **identity)
    ticks = iter((0.0, 0.0, 1.0, 1.0))
    with pytest.raises(SMOKE.SmokeFailure, match="graceful app-owned stop"):
        SMOKE.wait_for(
            "graceful app-owned stop",
            0.5,
            lambda: SMOKE._graceful_stop_evidence(
                status_path, recorder_pid=4321, start_epoch=900.25
            ),
            clock=lambda: next(ticks),
            sleep=lambda _delay: None,
        )


@pytest.mark.stt_ws_integration
def test_live_variant_reuses_fixture_through_full_supervisor_path(
    tmp_path, monkeypatch
):
    fixture_raw = os.environ.get("ONOATS_STT_FIXTURE")
    if not fixture_raw:
        pytest.skip("ONOATS_STT_FIXTURE not set (opt-in full-path live STT proof)")
    fixture = Path(fixture_raw).expanduser()
    if not fixture.is_file():
        pytest.skip(f"ONOATS_STT_FIXTURE is not a file: {fixture}")
    with wave.open(str(fixture), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (
            16000,
            1,
            2,
        ):
            pytest.skip("ONOATS_STT_FIXTURE must be 16 kHz mono PCM16")
        pcm = wav.readframes(wav.getnframes())
    chunk_bytes = 320 * 2
    chunks = [pcm[i : i + chunk_bytes] for i in range(0, len(pcm), chunk_bytes)]
    chunks.extend([bytes(chunk_bytes)] * 150)  # 3 s VAD-closing tail
    if not chunks or not any(pcm):
        pytest.skip("ONOATS_STT_FIXTURE contains no non-zero speech PCM")

    capturer = _write_capturer_fixture(tmp_path, chunks, name="fixture_capturer.py")
    data_dir = tmp_path / "live-data"
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", str(capturer))
    monkeypatch.setenv("STT_SERVICE", "websocket")
    monkeypatch.setenv("ONOATS_DIARIZATION", "0")
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    monkeypatch.setattr(cli, "_SOCKET_WAIT_TIMEOUT_SEC", _FIXTURE_SOCKET_WAIT_SEC)
    monkeypatch.setattr(cli, "_RECORDER_DRAIN_GRACE_SEC", 120.0)

    from onoats.config import load_config

    endpoint = runtime._resolve_stt_ws_target(runtime._ws_env(load_config()))
    try:
        asyncio.run(
            runtime._preflight_stt_ws(endpoint, runtime._display_target(endpoint))
        )
    except runtime.SttPreflightError as exc:
        from onoats._redact import safe_exc_text

        pytest.skip(f"live websocket STT endpoint unavailable: {safe_exc_text(exc)}")

    try:
        rc = cli._run_socket_supervisor([])
    finally:
        runtime._release_instance_lock()
    assert rc == 0, "live fixture must stop gracefully after its VAD tail"
    assert any(entry.get("source") == "me" for entry in _utterances(data_dir)), (
        "real websocket full path produced no durable source=me utterance"
    )


@pytest.mark.parametrize("reader", ["json", "pid"])
@pytest.mark.parametrize(
    "kind",
    ["regular", "oversized", "fifo", "symlink", "directory", "missing", "invalid_utf8"],
)
def test_smoke_control_descriptor_state_space(tmp_path, reader, kind):
    path = tmp_path / "control"
    content = (
        b'{"ok":true}' if reader == "json" else b"4321\nonoats-bot\ncommand\n900.25\n"
    )
    if kind == "regular":
        path.write_bytes(content)
    elif kind == "oversized":
        path.write_bytes(b"x" * (SMOKE.CONTROL_FILE_LIMIT + 1))
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "symlink":
        target = tmp_path / "target"
        target.write_bytes(content)
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    elif kind == "invalid_utf8":
        path.write_bytes(b"\xff")

    # Alarm makes an unsafe FIFO regression fail rather than hang the suite.
    def expired(*_args):
        raise AssertionError("control read blocked")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        result = (
            SMOKE._json(path)
            if reader == "json"
            else SMOKE._pid_file_matches(
                path, pid=4321, start_epoch=900.25, command="command"
            )
        )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert bool(result) is (kind == "regular")


@pytest.mark.parametrize("marker", ["onoats-bot", "foreign", ""])
@pytest.mark.parametrize("command", ["command", "foreign", ""])
@pytest.mark.parametrize("pid", [4321, 9999])
@pytest.mark.parametrize("epoch", [900.25, 901.25])
def test_smoke_pid_identity_state_space(tmp_path, marker, command, pid, epoch):
    path = tmp_path / "pid"
    path.write_text(f"4321\n{marker}\ncommand\n900.25\n")
    assert SMOKE._pid_file_matches(
        path, pid=pid, start_epoch=epoch, command=command
    ) is (
        marker == "onoats-bot"
        and command == "command"
        and pid == 4321
        and epoch == 900.25
    )


@pytest.mark.parametrize("kernel", ["matching", "foreign", "missing"])
@pytest.mark.parametrize("argv", ["matching", "foreign"])
def test_smoke_kernel_app_identity_state_space(tmp_path, monkeypatch, kernel, argv):
    app = tmp_path / "Onoats.app"
    executable = str((app / "Contents/MacOS/Onoats").resolve())
    command = executable if argv == "matching" else "/foreign"
    monkeypatch.setattr(
        SMOKE,
        "_processes",
        lambda: {1234: SMOKE.ProcessRow(1, 1234, "app-start", command)},
    )
    monkeypatch.setattr(SMOKE, "_process_birth", lambda _pid: _birth(10, 20))
    monkeypatch.setattr(
        SMOKE,
        "_process_executable",
        lambda _pid: (
            executable
            if kernel == "matching"
            else "/foreign"
            if kernel == "foreign"
            else None
        ),
    )
    assert SMOKE._one_app_pid(app) == (1234 if kernel == "matching" else None)
    calls = []
    monkeypatch.setattr(SMOKE.os, "kill", lambda *args: calls.append(args))
    assert SMOKE._signal_app(
        app, _app_identity(app, command=command), signal.SIGTERM
    ) is (kernel == "matching")
    assert bool(calls) is (kernel == "matching")
