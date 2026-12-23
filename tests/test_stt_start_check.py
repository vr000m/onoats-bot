"""A Start is refused, before any capture, when the STT could never transcribe.

And Whisper says so when it stops transcribing during a recording.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import types
from http import HTTPStatus

import pytest

from onoats import cli, runtime, status
from onoats.config import OnoatsConfig
from onoats.stt import whisper_download
from onoats.stt.whisper_download import WhisperModelError, ensure_whisper_model

KEY = "k" * 40
# Taken here: conftest replaces it for every test.
_CHECK = runtime.check_stt_at_start


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    monkeypatch.setattr(runtime, "check_stt_at_start", _CHECK)
    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", KEY)
    monkeypatch.setattr(runtime, "_vocabulary_bias", lambda: ["onoats"])


def _config(service, **stt):
    return OnoatsConfig(raw={"stt": {"service": service, **stt}})


# --- Deepgram ---------------------------------------------------------------


async def _check_against(monkeypatch, answer):
    """Run the check against a local server; returns the requests it got."""
    from _deepgram import require_own_websocket

    require_own_websocket()
    from pipecat.services.deepgram.stt import DeepgramSTTService
    from websockets.asyncio.server import serve

    requests = []
    done = asyncio.Event()

    async def process_request(connection, request):
        requests.append(request)
        if answer == "stall":
            await done.wait()
            return None
        if answer is not None:
            return connection.respond(HTTPStatus(answer), "no")

    async def handler(ws):
        await ws.wait_closed()

    async with serve(handler, "127.0.0.1", 0, process_request=process_request) as srv:
        port = srv.sockets[0].getsockname()[1]
        real = DeepgramSTTService.__init__

        def init(self, **kwargs):
            real(self, **kwargs)
            self._url = f"ws://127.0.0.1:{port}/v1/listen"

        monkeypatch.setattr(DeepgramSTTService, "__init__", init)
        try:
            await runtime.check_stt_at_start(_config("deepgram"))
        finally:
            done.set()
            srv.close(close_connections=True)
    return requests


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (401, "rejected the API key"),
        (403, "does not allow model 'nova-3"),
        (400, "HTTP 400"),
    ],
)
def test_a_permanent_deepgram_refusal_stops_the_start(monkeypatch, answer, says):
    with pytest.raises(runtime.SttStartCheckError, match=says) as info:
        asyncio.run(_check_against(monkeypatch, answer))
    assert KEY not in str(info.value)
    # A chained connection error would put the request, key included, in a traceback.
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("answer", [None, 402, 429, 503])
def test_deepgram_trouble_that_can_pass_does_not_stop_the_start(monkeypatch, answer):
    assert asyncio.run(_check_against(monkeypatch, answer))


def test_a_silent_deepgram_does_not_hold_the_start(monkeypatch):
    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "CHECK_TIMEOUT_SEC", 0.2)
    began = time.monotonic()
    asyncio.run(_check_against(monkeypatch, "stall"))
    assert time.monotonic() - began < 5


def test_the_deepgram_check_sends_the_recordings_request(monkeypatch):
    """A different request could pass here and be refused in the recording."""
    from urllib.parse import parse_qsl, urlsplit

    request = asyncio.run(_check_against(monkeypatch, None))[0]
    service = asyncio.run(
        runtime._create_stt_service(config=_config("deepgram"))
    ).service
    service._sample_rate = runtime.PIPELINE_SAMPLE_RATE
    sent = parse_qsl(urlsplit(request.path).query)
    assert sent == [(name, str(value)) for name, value in service._query_params()]
    assert ("keyterm", "onoats") in sent and ("sample_rate", "16000") in sent


def test_a_check_that_cannot_run_does_not_stop_the_start(monkeypatch):
    """A pipecat that renamed a private name the check uses is no refusal."""
    from _deepgram import require_own_websocket

    require_own_websocket()
    from pipecat.services.deepgram.stt import DeepgramSTTService

    def renamed(self):
        raise AttributeError("'DeepgramSTTService' has no attribute '_connect_ws'")

    monkeypatch.setattr(DeepgramSTTService, "_connect_websocket", renamed)
    asyncio.run(runtime.check_stt_at_start(_config("deepgram")))


def test_a_missing_deepgram_key_stops_the_start(monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    monkeypatch.setattr(OnoatsConfig, "get_secret", lambda self, name: None)
    with pytest.raises(runtime.SttStartCheckError, match="DEEPGRAM_API_KEY"):
        asyncio.run(runtime.check_stt_at_start(_config("deepgram")))


# --- Whisper model download --------------------------------------------------


def _ensure(monkeypatch, script, *, downloaded=False):
    monkeypatch.setattr(whisper_download, "_is_downloaded", lambda *a: downloaded)
    monkeypatch.setattr(whisper_download, "_DOWNLOAD_MLX", script)
    notes = []
    coro = ensure_whisper_model(
        "org/model", mlx=True, on_download=lambda: notes.append(1)
    )
    return coro, notes


def test_a_downloaded_model_starts_no_download(monkeypatch):
    coro, notes = _ensure(monkeypatch, "raise SystemExit(3)", downloaded=True)
    asyncio.run(coro)
    assert notes == []


def test_a_missing_model_is_downloaded(monkeypatch, tmp_path):
    out = tmp_path / "env.json"
    monkeypatch.setenv("HF_TOKEN", "hf")
    monkeypatch.setenv("https_proxy", "http://proxy")
    coro, notes = _ensure(
        monkeypatch,
        "import json, os, sys; "
        f"open({str(out)!r}, 'w').write(json.dumps([sys.argv[1], dict(os.environ)]))",
    )
    asyncio.run(coro)
    model, env = json.loads(out.read_text())
    assert model == "org/model" and notes == [1]
    assert env["HF_TOKEN"] == "hf" and env["https_proxy"] == "http://proxy"
    assert "DEEPGRAM_API_KEY" not in env


def test_a_failed_download_gives_its_last_line(monkeypatch):
    coro, _ = _ensure(monkeypatch, "raise ValueError('hub unreachable')")
    with pytest.raises(WhisperModelError, match="^ValueError: hub unreachable$"):
        asyncio.run(coro)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_stop_kills_the_download_and_its_helpers(monkeypatch, tmp_path):
    out = tmp_path / "pids"
    coro, _ = _ensure(
        monkeypatch,
        "import os, subprocess, sys, time; "
        "h = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(out)!r} + '.new', 'w').write(f'{{os.getpid()}} {{h.pid}}'); "
        f"os.rename({str(out)!r} + '.new', {str(out)!r}); time.sleep(60)",
    )

    async def stop_midway():
        task = asyncio.create_task(coro)
        deadline = time.monotonic() + 20
        while not out.exists():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    asyncio.run(stop_midway())

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 10
    while any(map(alive, map(int, out.read_text().split()))):
        assert time.monotonic() < deadline, "the download outlived the Stop"
        time.sleep(0.02)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_download_ends_when_the_recorder_is_killed(tmp_path):
    """SIGTERM before the recorder has handlers, or SIGKILL, runs no cleanup."""
    import signal
    import subprocess

    out = tmp_path / "pid"
    script = (
        "import os, time; "
        f"open({str(out)!r} + '.new', 'w').write(str(os.getpid())); "
        f"os.rename({str(out)!r} + '.new', {str(out)!r}); time.sleep(60)"
    )
    recorder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import asyncio, sys\n"
            "from onoats.stt import whisper_download as w\n"
            "w._is_downloaded = lambda *a: False\n"
            "w._DOWNLOAD_MLX = sys.argv[1]\n"
            "asyncio.run(w.ensure_whisper_model('org/m', mlx=True, "
            "on_download=lambda: None))\n",
            script,
        ]
    )
    try:
        deadline = time.monotonic() + 20
        while not out.exists():
            assert time.monotonic() < deadline and recorder.poll() is None
            time.sleep(0.02)
        recorder.kill()
        recorder.wait()
        child = int(out.read_text())
        deadline = time.monotonic() + 10
        while True:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            if time.monotonic() > deadline:
                os.kill(child, signal.SIGKILL)
                pytest.fail("the download outlived its recorder")
            time.sleep(0.05)
    finally:
        if recorder.poll() is None:
            recorder.kill()


def test_a_cpu_model_not_in_an_older_hubs_cache_is_downloaded(monkeypatch):
    """Before huggingface_hub 1.0, "not in the cache" is also a ValueError."""

    class LocalEntryNotFoundError(FileNotFoundError, ValueError):
        pass

    error = [LocalEntryNotFoundError("not cached")]

    def download_model(model, *, local_files_only):
        raise error[0]

    module = types.ModuleType("faster_whisper")
    module.download_model = download_model
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    assert whisper_download._is_downloaded("org/model", False) is False
    error[0] = ValueError("Invalid model size 'huge'")
    with pytest.raises(ValueError, match="Invalid model size"):
        whisper_download._is_downloaded("huge", False)


def test_a_stop_during_a_model_load_still_exits_cleanly():
    """A call left running must not fail the bounded loop teardown (rc 1)."""
    import contextlib
    import threading

    from onoats._event_loop import run_bounded_event_loop

    release = threading.Event()
    exits = []

    async def stop_during_the_call():
        call = asyncio.ensure_future(
            whisper_download.run_in_own_thread(release.wait, 30)
        )
        await asyncio.sleep(0.05)
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await call
        return 0

    try:
        rc = run_bounded_event_loop(
            stop_during_the_call(),
            cancel_timeout=1.0,
            hard_exit=exits.append,
            on_cleanup_failure=lambda: None,
        )
    finally:
        release.set()
    assert (rc, exits) == (0, [])


def test_a_call_in_its_own_thread_gives_its_result_or_error():
    async def both():
        assert await whisper_download.run_in_own_thread(divmod, 7, b=2) == (3, 1)

    def divmod(a, *, b):
        return a // b, a % b

    asyncio.run(both())

    async def fails():
        await whisper_download.run_in_own_thread(int, "x")

    with pytest.raises(ValueError):
        asyncio.run(fails())


@pytest.mark.parametrize("weights", ["weights.safetensors", "weights.npz"])
def test_an_mlx_model_counts_as_downloaded_with_config_and_weights(
    monkeypatch, weights
):
    hub = pytest.importorskip("huggingface_hub")
    have = {"config.json", weights}
    monkeypatch.setattr(
        hub, "try_to_load_from_cache", lambda repo, name: "p" if name in have else None
    )
    assert whisper_download._is_downloaded("org/model", True)
    have.remove(weights)
    assert not whisper_download._is_downloaded("org/model", True)


# --- The supervisor ----------------------------------------------------------


def test_a_refused_start_never_spawns_the_capturer(monkeypatch, tmp_path):
    async def refuse(model, *, mlx, on_download):
        on_download()
        seen.append(status.read_status(tmp_path))
        raise WhisperModelError("offline")

    seen = []
    spawned = tmp_path / "spawned"
    capturer = tmp_path / "capturer"
    capturer.write_text(f"#!/bin/sh\ntouch {spawned}\n")
    capturer.chmod(0o755)
    monkeypatch.setattr(whisper_download, "ensure_whisper_model", refuse)
    monkeypatch.setattr(cli, "_resolve_data_dir", lambda: tmp_path)
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", str(capturer))
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)

    assert cli._run_socket_supervisor([], config=_config("whisper")) == 1
    assert not spawned.exists()
    # The panel shows the note while it waits, then the reason.
    assert seen[0].running and seen[0].warning.startswith("Downloading the Whisper")
    assert status.parse_warning_branches(seen[0].warning) == {}
    record = status.read_status(tmp_path)
    assert (record.running, record.exit_reason) == (False, "stt-check-failed")
    assert "could not be downloaded" in record.last_error


def test_stopping_a_download_leaves_a_clean_stopped_record(monkeypatch, tmp_path):
    async def session():
        downloading = asyncio.Event()

        async def hang(model, *, mlx, on_download):
            on_download()
            downloading.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(whisper_download, "ensure_whisper_model", hang)
        run = asyncio.create_task(
            cli._supervise_socket_session_inner([], config=_config("whisper"))
        )
        await asyncio.wait_for(downloading.wait(), 20)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    monkeypatch.setattr(cli, "_resolve_data_dir", lambda: tmp_path)
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/nonexistent")
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    asyncio.run(session())
    record = status.read_status(tmp_path)
    assert (record.running, record.warning, record.last_error) == (False, None, None)
    assert (record.exit_reason, record.supervisor_rc) == ("graceful", 0)


@pytest.mark.parametrize("mode", ["dual", "single"])
def test_a_recorder_without_a_supervisor_checks_before_any_device(
    monkeypatch, tmp_path, mode
):
    from onoats import __main__ as single
    from onoats import dual
    from onoats.config import audio_devices

    async def refuse(cfg, *, on_wait=None):
        raise runtime.SttStartCheckError("no")

    def touched(*_a, **_k):
        raise AssertionError("a device was selected before the check")

    monkeypatch.setattr(runtime, "check_stt_at_start", refuse)
    monkeypatch.setattr(audio_devices, "select_input_device", touched)
    monkeypatch.setattr(dual, "_build_portaudio_transports", touched)
    monkeypatch.setenv("AUDIO_SOURCE", "portaudio")
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    run = dual.run_onoats_dual if mode == "dual" else single.run_onoats
    with pytest.raises(runtime.SttStartCheckError):
        asyncio.run(run())


# --- Whisper during a recording ----------------------------------------------


def _whisper(monkeypatch, tmp_path, transcribe):
    """The recorder's MLX service on a fake ``mlx_whisper``, and its panel states."""
    module = types.ModuleType("mlx_whisper")
    module.transcribe = transcribe
    monkeypatch.setitem(sys.modules, "mlx_whisper", module)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    status.write_running(
        tmp_path, pid=os.getpid(), audio_source="socket", stt_label="whisper"
    )
    states = []
    result = asyncio.run(
        runtime._create_stt_service(
            config=_config("whisper"),
            data_dir=tmp_path,
            branch_instance="mic",
            on_ready=lambda: states.append("ready"),
            on_failed=lambda detail: states.append("failed"),
        )
    )
    return result.service, states


def _warning(data_dir):
    record = status.read_status(data_dir)
    return status.parse_warning_branches(record.warning).get("stt-mic")


@pytest.fixture
def needs_whisper():
    pytest.importorskip("faster_whisper")


def test_whisper_shows_failed_until_a_line_works(monkeypatch, tmp_path, needs_whisper):
    outcome = [RuntimeError("boom")]

    def transcribe(audio, **kwargs):
        if outcome[0] is not None:
            raise outcome[0]
        return {"segments": []}

    service, states = _whisper(monkeypatch, tmp_path, transcribe)
    assert states == []  # nothing has shown that the model works

    async def line():
        async for _ in service.run_stt(b"\0\0" * 1600):
            pass

    asyncio.run(line())
    asyncio.run(line())
    assert states == ["failed"]
    assert "Whisper is not transcribing" in _warning(tmp_path)
    outcome[0] = None
    asyncio.run(line())  # silence, no text: the decode still worked
    assert states == ["failed", "ready"]
    assert _warning(tmp_path) is None


@pytest.mark.parametrize("error", [None, OSError("corrupt file")])
def test_whisper_loads_its_model_before_anyone_speaks(
    monkeypatch, tmp_path, needs_whisper, error
):
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineTask

    models = []

    def transcribe(audio, **kwargs):
        models.append(kwargs["path_or_hf_repo"])
        if error is not None:
            raise error
        return {"segments": []}

    service, states = _whisper(monkeypatch, tmp_path, transcribe)

    async def session():
        task = PipelineTask(Pipeline([service]), idle_timeout_secs=None)
        run = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
        deadline = time.monotonic() + 20
        while not states:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        await task.cancel()
        await asyncio.wait_for(run, 20)

    asyncio.run(session())
    assert states == ["ready" if error is None else "failed"]
    assert models == [service._settings.model]
    assert (_warning(tmp_path) is None) == (error is None)


def test_a_late_load_does_not_overwrite_a_lines_outcome(
    monkeypatch, tmp_path, needs_whisper
):
    fail = [True]

    def transcribe(audio, **kwargs):
        if fail[0]:
            raise RuntimeError("boom")
        return {"segments": []}

    service, states = _whisper(monkeypatch, tmp_path, transcribe)

    async def go():
        async for _ in service.run_stt(b"\0\0" * 1600):
            pass
        fail[0] = False
        await service._load_model()

    asyncio.run(go())
    assert states == ["failed"]


@pytest.mark.parametrize("service", ["whisper", "websocket"])
def test_the_panel_starts_at_starting(service):
    assert runtime._initial_stt_state(service) == "starting"
