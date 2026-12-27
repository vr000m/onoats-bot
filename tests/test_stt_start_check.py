"""A Start is refused, before any capture, when the STT could never transcribe.

And Whisper says so when it stops transcribing during a recording.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import types
from http import HTTPStatus

import pytest

from onoats import cli, runtime, status
from onoats._event_loop import run_in_own_thread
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


@pytest.fixture
def warnings():
    """What is logged at WARNING and above, as a sink gets it."""
    import onoats.__main__  # noqa: F401  its first import removes every sink
    from loguru import logger

    lines = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def _config(service, **stt):
    return OnoatsConfig(raw={"stt": {"service": service, **stt}})


# --- Deepgram ---------------------------------------------------------------


async def _check_against(monkeypatch, answer, check=None):
    """Run ``check`` (default: the check at Start) against a local server.

    Returns the requests it got.
    """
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
            await (check or runtime.check_stt_at_start)(_config("deepgram"))
        finally:
            done.set()
            srv.close(close_connections=True)
    return requests


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (401, "rejected the API key"),
        (403, "does not allow the model nova-3"),
        (400, "HTTP 400"),
    ],
)
def test_a_permanent_deepgram_refusal_stops_the_start(monkeypatch, answer, says):
    with pytest.raises(runtime.SttStartCheckError, match=says) as info:
        asyncio.run(_check_against(monkeypatch, answer))
    assert KEY not in str(info.value)
    # A chained connection error would put the request, key included, in a traceback.
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize(
    ("model", "phrase"),
    [
        ("nova-3-medical", "the model nova-3-medical"),
        ("SECRET-model", "the model you configured"),
    ],
)
@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (403, "Deepgram does not allow {} with this API key. Check"),
        (400, "Check {}, the language and the dictionary."),
    ],
)
def test_a_refusal_names_only_a_published_model(
    monkeypatch, answer, says, model, phrase
):
    monkeypatch.setenv("STT_MODEL", model)
    with pytest.raises(runtime.SttStartCheckError) as info:
        asyncio.run(_check_against(monkeypatch, answer))
    assert says.format(phrase) in str(info.value)
    assert "SECRET" not in str(info.value)


@pytest.mark.parametrize("answer", [None, 402, 429, 503])
def test_deepgram_trouble_that_can_pass_does_not_stop_the_start(monkeypatch, answer):
    assert asyncio.run(_check_against(monkeypatch, answer))


def test_a_silent_deepgram_does_not_hold_the_start(monkeypatch):
    from onoats.stt import deepgram_service

    monkeypatch.setattr(deepgram_service, "CHECK_TIMEOUT_SEC", 0.2)
    began = time.monotonic()
    asyncio.run(_check_against(monkeypatch, "stall"))
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("end", ["out of time", "stop"])
def test_a_close_that_is_cut_short_leaves_no_connection(monkeypatch, end):
    from onoats.stt import deepgram_service
    from websockets.asyncio.connection import Connection

    if end == "out of time":
        monkeypatch.setattr(deepgram_service, "CHECK_TIMEOUT_SEC", 0.5)
    opened = []
    closing = asyncio.Event()

    async def hangs(self, *args, **kwargs):
        opened.append(self)
        closing.set()
        await asyncio.sleep(60)

    async def check(config):
        with monkeypatch.context() as patch:
            patch.setattr(Connection, "close", hangs)
            task = asyncio.create_task(runtime.check_stt_at_start(config))
            await closing.wait()
            if end == "stop":
                task.cancel()
            await asyncio.wait({task})
            assert task.cancelled() == (end == "stop")
        await asyncio.wait_for(opened[0].wait_closed(), 2)

    asyncio.run(_check_against(monkeypatch, None, check))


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


def test_a_renamed_private_name_gives_a_warning(monkeypatch, warnings):
    """Whether pipecat can be checked is read from its version, not from the name."""
    from pipecat.services.deepgram.stt import DeepgramSTTService

    async def check(config):
        for name in ("_query_params", "_connect_websocket"):
            with monkeypatch.context() as patch:
                patch.delattr(DeepgramSTTService, name)
                await runtime.check_stt_at_start(config)
            assert "the check at Start could not run" in warnings.pop()

    asyncio.run(_check_against(monkeypatch, 401, check))


@pytest.mark.parametrize("answer", ["path", "netloc", "cut", 403, 407, 502])
def test_a_proxys_refusal_does_not_stop_the_start(monkeypatch, answer, warnings):
    """A word is a proxy URL that is malformed.

    websockets quotes it whole (``path``). urllib quotes the part before the first
    slash if it has a character like U+FF0F, which can end inside the password (``cut``).
    """
    from _deepgram import require_own_websocket

    require_own_websocket()
    pytest.importorskip("websockets", minversion="15")
    from pipecat.services.deepgram.stt import DeepgramSTTService

    real = DeepgramSTTService.__init__

    def init(self, **kwargs):
        real(self, **kwargs)
        self._url = "ws://deepgram.invalid/v1/listen"

    monkeypatch.setattr(DeepgramSTTService, "__init__", init)
    asked = []

    async def refuse(reader, writer):
        asked.append(await reader.readline())
        writer.write(f"HTTP/1.1 {answer} No\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    async def check():
        server = await asyncio.start_server(refuse, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        url = f"http://user:PASSWORD@127.0.0.1:{port}"
        url = {
            "path": f"{url}/path",
            "netloc": url.replace("D@", "D\uff0f@"),
            "cut": url.replace("D@", "D\uff0f/PASSWORD@"),
        }.get(answer, url)
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.setenv(name, url)
        for name in ("no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)
        async with server:
            await runtime.check_stt_at_start(_config("deepgram"))

    asyncio.run(check())
    connects = isinstance(answer, int)
    assert [line.split()[0] for line in asked] == ([b"CONNECT"] if connects else [])
    assert len(warnings) >= 1
    assert not [line for line in warnings if "PASSWORD" in line]


@pytest.mark.parametrize("answer", [401, 403, 400])
def test_a_key_pasted_as_the_model_is_never_shown(
    monkeypatch, tmp_path, capsys, answer, warnings
):
    from onoats.start_record import run_start

    config = _config("deepgram", deepgram={"model": KEY})

    async def check(_config):
        await run_start(
            lambda record: record.check_stt(config),
            tmp_path,
            audio_source="socket",
            acquire_lock=lambda: None,
        )

    with pytest.raises(runtime.SttStartCheckError) as info:
        asyncio.run(_check_against(monkeypatch, answer, check))
    shown = [str(info.value), status.read_status(tmp_path).last_error, *warnings]
    shown += capsys.readouterr()
    assert len(warnings) >= 1
    assert not [text for text in shown if KEY in text]
    snapshot = runtime.RecorderSessionConfig.capture(config)
    assert KEY not in runtime.stt_banner(snapshot)  # the status record's STT label


@pytest.mark.parametrize("entry", ["supervisor", "dual", "single"])
@pytest.mark.parametrize("fails", ["packages", "download", "load"])
def test_a_key_pasted_as_the_whisper_model_is_never_shown(
    monkeypatch, tmp_path, capsys, warnings, entry, fails
):
    """Not in a note, a refusal, the log or on the terminal of any entrypoint."""
    from onoats import __main__ as single
    from onoats import dual

    data_dir = tmp_path / "data"
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("STT_MODEL", f"org/{KEY}")
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/nonexistent")
    monkeypatch.setenv("AUDIO_SOURCE", "socket" if entry == "supervisor" else "")
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: False)
    monkeypatch.setattr(
        runtime,
        "_whisper_packages_missing",
        lambda: f"no {KEY}." if fails == "packages" else None,
    )
    notes = []

    async def ensure(model, *, mlx, on_download):
        assert model == f"org/{KEY}"
        on_download()
        notes.append(status.read_status(data_dir).warning)
        if fails == "download":
            raise WhisperModelError(
                whisper_download._download_failure(model, "OSError")
            )

    async def record(*_a, **_k):  # a text of the recorder's own, before it records
        raise runtime.SttPreflightError(f"The model org/{KEY} could not be loaded.")

    monkeypatch.setattr(whisper_download, "ensure_whisper_model", ensure)
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    monkeypatch.setattr(dual, "_record_dual", record)
    monkeypatch.setattr(single, "_record_single", record)
    if entry == "supervisor":
        monkeypatch.setattr(cli, "_run_recorder_with_capturer", record)
        monkeypatch.setattr(cli, "_wait_for_sockets", _passes)
        monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/usr/bin/true")
    run = {
        "supervisor": cli._run_socket_supervisor,
        "dual": dual.main,
        "single": single.main,
    }[entry]
    assert run([]) == 1
    if fails != "packages":
        assert "Downloading the configured Whisper model before" in notes[0]
    held = status.status_path(data_dir).read_text()
    printed = capsys.readouterr()
    # The download's own texts leave the name out; the others only have it masked.
    instead = "configured Whisper model" if fails == "download" else "[REDACTED]"
    assert instead in held and instead in printed.err
    shown = [*notes, held, printed.out, printed.err, *warnings]
    assert not [text for text in shown if KEY in text]


def test_an_unknown_mlx_model_name_is_never_shown(monkeypatch, tmp_path, warnings):
    """It can be a Hugging Face token, which no log mask knows."""
    token = "hf_" + "PlantedToken" * 3
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("STT_MODEL", token)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    monkeypatch.setattr(runtime, "_whisper_packages_missing", lambda: None)
    asked, notes = [], []

    async def ensure(model, *, mlx, on_download):
        asked.append((model, mlx))
        on_download()

    monkeypatch.setattr(whisper_download, "ensure_whisper_model", ensure)
    asyncio.run(runtime.check_stt_at_start(OnoatsConfig(raw={}), on_wait=notes.append))
    assert asked == [("mlx-community/whisper-large-v3-turbo", True)]
    assert any("unknown; using large-v3-turbo" in text for text in warnings)
    assert not [text for text in [*warnings, *notes] if token in text]


@pytest.mark.parametrize(
    ("caller", "child"), [(None, "1"), ("0", "0"), ("1", "1"), ("", "")]
)
def test_every_download_child_runs_without_xet_unless_the_caller_chose(
    monkeypatch, caller, child
):
    """The recorder's download at Start and `onoats model download` share this child.
    hf_xet rejects a custom root certificate and stalls."""
    if caller is None:
        monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)
    else:
        monkeypatch.setenv("HF_HUB_DISABLE_XET", caller)
    script = "_report(repr(os.environ.get('HF_HUB_DISABLE_XET')))"
    assert asyncio.run(whisper_download._run_child(script, "org/m")) == repr(child)
    assert os.environ.get("HF_HUB_DISABLE_XET") == caller


async def _passes(*_args, **_kwargs):
    return True


def test_language_and_vocabulary_are_resolved_once_per_service(monkeypatch):
    calls = []
    language, vocabulary = runtime._resolve_stt_language, runtime._vocabulary_bias
    monkeypatch.setattr(
        runtime,
        "_resolve_stt_language",
        lambda cfg: calls.append("language") or language(cfg),
    )
    monkeypatch.setattr(
        runtime, "_vocabulary_bias", lambda: calls.append("vocabulary") or vocabulary()
    )
    asyncio.run(runtime._create_stt_service(config=_config("deepgram")))
    assert sorted(calls) == ["language", "vocabulary"]


def test_a_missing_deepgram_key_stops_the_start(monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    monkeypatch.setattr(OnoatsConfig, "get_secret", lambda self, name: None)
    with pytest.raises(runtime.SttStartCheckError, match="DEEPGRAM_API_KEY"):
        asyncio.run(runtime.check_stt_at_start(_config("deepgram")))


# --- Whisper packages --------------------------------------------------------


@pytest.mark.parametrize("mlx", ["works", "missing", "broken"])
@pytest.mark.parametrize("cpu", ["works", "missing", "broken"])
@pytest.mark.parametrize("apple", [False, True])
@pytest.mark.parametrize("pipecat_needs_them", [False, True])
def test_a_whisper_package_that_cannot_be_imported_stops_the_start(
    monkeypatch, tmp_path, apple, mlx, cpu, pipecat_needs_them
):
    """pipecat 1.3 imports without them; 1.19 does not.

    A broken package is there, but a package that it needs is not.
    """
    name = "pipecat.services.whisper.stt"
    states = {"faster_whisper": cpu, "mlx_whisper": mlx}
    monkeypatch.setattr(sys, "platform", "darwin" if apple else "linux")
    monkeypatch.setattr("platform.machine", lambda: "arm64" if apple else "x86_64")
    for package, state in states.items():
        monkeypatch.delitem(sys.modules, package, raising=False)
        if state != "broken":
            # None: an import fails, as for a package that is not installed.
            module = types.ModuleType(package) if state == "works" else None
            monkeypatch.setitem(sys.modules, package, module)
        folder = tmp_path / package
        folder.mkdir()
        (folder / "__init__.py").write_text("import not_installed_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    needed = [cpu] + [mlx] * apple
    real_import = runtime.importlib.import_module

    def import_module(module, *args):
        if module != name:
            return real_import(module, *args)
        if pipecat_needs_them and needed != ["works"] * len(needed):
            raise ModuleNotFoundError("Missing module: http://user:SECRET@host")
        return types.ModuleType(name)

    monkeypatch.setattr(runtime.importlib, "import_module", import_module)
    checked = []

    async def model_is_here(model, *, mlx, on_download):
        checked.append(model)

    monkeypatch.setattr(whisper_download, "ensure_whisper_model", model_is_here)
    monkeypatch.setattr(runtime, "_whisper_model", lambda cfg: ("org/model", apple))
    # Where MLX Whisper does not work, pipecat 1.3 uses the CPU service.
    uses_mlx = apple and mlx == "works"
    refused = (
        needed != ["works"] * len(needed)
        if pipecat_needs_them
        else not uses_mlx and cpu != "works"
    )
    if not refused:
        asyncio.run(runtime.check_stt_at_start(_config("whisper")))
        assert checked == ["org/model"]
        return
    with pytest.raises(runtime.SttStartCheckError) as info:
        asyncio.run(runtime.check_stt_at_start(_config("whisper")))
    said = str(info.value)
    assert checked == [] and "SECRET" not in said
    assert ("faster-whisper" in said) == (cpu == "missing")
    no_mlx = apple and mlx == "missing"
    assert ("mlx-whisper" in said) == ("onoats[macos]" in said) == no_mlx
    assert ("cannot be loaded (ModuleNotFoundError)" in said) == (
        cpu != "missing" and not no_mlx
    )
    assert "uv tool install" in said and "internet" not in said
    # Both commands remove the extras they do not name, PyAudio's among them.
    if "uv sync" in said:
        assert "every extra you already use" in said and "portaudio" in said


def test_a_broken_whisper_package_stops_the_start(monkeypatch, needs_whisper):
    def broken(name, *args):
        raise OSError("dlopen failed")

    monkeypatch.setattr(runtime, "load_hub", lambda: None)
    monkeypatch.setattr(runtime.importlib, "import_module", broken)
    monkeypatch.setattr(runtime.importlib.util, "find_spec", lambda name: object())
    with pytest.raises(runtime.SttStartCheckError, match="cannot be loaded .OSError"):
        asyncio.run(runtime.check_stt_at_start(_config("whisper")))


def test_a_missing_huggingface_hub_gets_the_install_advice(monkeypatch, needs_whisper):
    """No ``HF_`` setting is to blame for a package that is missing or broken."""
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    monkeypatch.setattr(runtime.importlib.util, "find_spec", lambda name: object())
    with pytest.raises(runtime.SttStartCheckError) as info:
        asyncio.run(runtime.check_stt_at_start(_config("whisper")))
    said = str(info.value)
    assert "cannot be loaded (ModuleNotFoundError)" in said
    assert "uv tool install" in said and "HF_" not in said


def test_the_packages_are_not_imported_after_huggingface_hub_failed(
    monkeypatch, needs_whisper
):
    """They would import it again, and it prints the setting when that fails."""

    def fails():
        raise runtime.HubUnavailableError(ValueError("SECRET"))

    imported = []
    monkeypatch.setattr(runtime, "load_hub", fails)
    monkeypatch.setattr(runtime.importlib, "import_module", imported.append)
    monkeypatch.setattr(runtime.importlib.util, "find_spec", lambda name: object())
    said = runtime._whisper_packages_missing()
    assert imported == []
    assert "check the HF_ settings" in said and "SECRET" not in said


# --- Whisper model download --------------------------------------------------


def _ensure(monkeypatch, script, *, before=None, after="folder"):
    """``before`` and ``after`` the download: what is on this computer."""
    found = iter([before, after])
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: next(found))
    monkeypatch.setattr(whisper_download, "_DOWNLOAD_MLX", script)
    notes = []
    coro = ensure_whisper_model(
        "org/model", mlx=True, on_download=lambda: notes.append(1)
    )
    return coro, notes


def test_a_downloaded_model_starts_no_download(monkeypatch):
    coro, notes = _ensure(monkeypatch, "raise SystemExit(3)", before="folder")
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


@pytest.mark.parametrize(
    ("error", "says"),
    [
        ("RepositoryNotFoundError", "STT_MODEL"),
        ("GatedRepoError", "HF_TOKEN"),
        ("HFValidationError", "STT_MODEL"),
        ("InvalidURL", "HTTPS_PROXY"),
        ("UnsupportedProtocol", "HF_ENDPOINT"),
        ("ValueError", "HTTPS_PROXY"),
        ("LocalEntryNotFoundError", "internet connection"),
        ("ConnectError", "internet connection"),
        ("OSError", "disk space"),
        (None, "ended unexpectedly"),  # without a Python error
    ],
)
def test_a_failed_download_says_what_to_do_and_never_quotes_the_error(
    monkeypatch, error, says
):
    script = "raise SystemExit(3)"
    if error is not None:
        script = f"raise type({error!r}, (Exception,), {{}})('http://user:SECRET@host')"
    coro, _ = _ensure(monkeypatch, script)
    with pytest.raises(WhisperModelError) as info:
        asyncio.run(coro)
    said = str(info.value)
    assert says in said and "SECRET" not in said
    failed = says in ("internet connection", "disk space", "ended unexpectedly")
    assert ("internet connection" in said) == failed


@pytest.mark.parametrize("kind", ["InvalidURL", "OSError"])
def test_a_failed_download_takes_the_phrase_for_the_model_as_it_is(monkeypatch, kind):
    monkeypatch.setattr(whisper_download, "described", lambda _model: "model X")
    assert " model X, " in whisper_download._download_failure("org/model", kind)


def test_a_model_that_is_still_incomplete_after_the_download_is_refused(monkeypatch):
    coro, notes = _ensure(monkeypatch, "pass", after=None)
    with pytest.raises(WhisperModelError, match="still missing after the download"):
        asyncio.run(coro)
    assert notes == [1]


def _ensure_in_a_new_process(model, mlx, env):
    """The real check and the real Hugging Face library; returns all it prints."""
    import subprocess

    script = (
        "import asyncio, sys\n"
        "from onoats.stt.whisper_download import *\n"
        "from onoats.stt.whisper_download import WhisperModelError\n"
        "try:\n"
        "    asyncio.run(ensure_whisper_model(sys.argv[1], mlx=sys.argv[2] == '1',"
        " on_download=lambda: print('downloading')))\n"
        "    print('passed')\n"
        "except WhisperModelError as exc: print('refused:', exc)\n"
    )
    keep = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    run = subprocess.run(
        [sys.executable, "-c", script, model, "1" if mlx else "0"],
        env=keep | {"HF_HUB_OFFLINE": "1"} | env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return run.stdout + run.stderr


@pytest.mark.parametrize("mlx", [True, False])
@pytest.mark.parametrize("complete", [False, True])
def test_a_partly_downloaded_model_does_not_pass_offline(tmp_path, mlx, complete):
    """Offline the library returns an incomplete folder and reports no error."""
    pytest.importorskip("huggingface_hub" if mlx else "faster_whisper")
    repo = tmp_path / "hub" / "models--org--model"
    snapshot = repo / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text("a" * 40)
    (snapshot / "config.json").write_text("{}")
    if complete:
        for name in (
            ("weights.npz",)
            if mlx
            else ("model.bin", "vocabulary.txt", "tokenizer.json")
        ):
            (snapshot / name).write_text("")
    said = _ensure_in_a_new_process("org/model", mlx, {"HF_HOME": str(tmp_path)})
    if complete:
        assert said == "passed\n"
    else:
        assert said.startswith("downloading\nrefused: ") and "model" in said


@pytest.mark.parametrize("mlx", [True, False])
@pytest.mark.parametrize(
    "proxy", ["http://user:S3C/RET@127.0.0.1:9", "foo://user:S3C@127.0.0.1:9"]
)
def test_a_malformed_proxy_url_is_not_quoted(tmp_path, mlx, proxy):
    """httpx says "Invalid port: 'S3C'". Nothing is contacted: the URL is refused."""
    pytest.importorskip("huggingface_hub" if mlx else "faster_whisper")
    said = _ensure_in_a_new_process(
        "org/model",
        mlx,
        {"HF_HOME": str(tmp_path), "HF_HUB_OFFLINE": "0"}
        | dict.fromkeys(("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"), proxy),
    )
    assert "refused:" in said and "HTTPS_PROXY" in said
    assert "S3C" not in said and "internet" not in said


HELPERS = {
    "no helper": "",
    "spawned": (
        "h = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"
        ".pid\n"
    ),
    "forked": "h = os.fork()\nif h == 0:\n    time.sleep(60)\n    os._exit(0)\n",
}
DOWNLOAD_ENDS = {
    "works": ("", None),
    "fails": ("raise OSError('no')", "disk space"),
    "exits": ("os._exit(3)", "ended unexpectedly"),
    "crashes": ("os.kill(os.getpid(), 9)", "ended unexpectedly"),
    "stalls": ("time.sleep(60)", "longer than"),
    "is stopped": ("time.sleep(60)", None),
}


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _wait_for(condition, what):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("helper", HELPERS)
@pytest.mark.parametrize("end", DOWNLOAD_ENDS)
def test_a_download_ends_with_its_whole_group(monkeypatch, tmp_path, end, helper):
    """However it ends: no helper lives on, or holds up the Start.

    And the group is signalled only while its id is taken: the child, dead or alive,
    must not have been waited for yet.
    """
    last, says = DOWNLOAD_ENDS[end]
    out = tmp_path / "pids"
    coro, _ = _ensure(
        monkeypatch,
        "import os, subprocess, sys, time\nh = 0\n"
        + HELPERS[helper]
        + f"open({str(out)!r} + '.new', 'w').write(f'{{os.getpid()}} {{h}}')\n"
        + f"os.rename({str(out)!r} + '.new', {str(out)!r})\n"
        + last,
    )
    signalled = []
    killpg = os.killpg

    def kill_group(pgid, sig):
        signalled.append(not _gone(pgid))
        killpg(pgid, sig)

    monkeypatch.setattr(whisper_download.os, "killpg", kill_group)
    if end == "stalls":
        monkeypatch.setattr(whisper_download, "DOWNLOAD_LIMIT_SEC", 3.0)

    async def run():
        task = asyncio.create_task(coro)
        if end == "is stopped":
            await run_in_own_thread(_wait_for, out.exists, "no download")
            task.cancel()
        await asyncio.wait_for(task, 20)

    began = time.monotonic()
    if end == "is stopped":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run())
    elif says is None:
        asyncio.run(run())
    else:
        with pytest.raises(WhisperModelError, match=says):
            asyncio.run(run())
    assert time.monotonic() - began < 15
    assert signalled == [True]
    child, helper_pid = map(int, out.read_text().split())
    assert _gone(child)  # and reaped
    if helper_pid:
        _wait_for(lambda: _gone(helper_pid), "a helper outlived the download")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_download_ends_when_the_recorder_is_killed(tmp_path):
    """SIGKILL runs no cleanup."""
    import subprocess

    out = tmp_path / "pid"
    script = (
        "import os, subprocess, sys, time; "
        "h = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(out)!r} + '.new', 'w').write(f'{{os.getpid()}} {{h.pid}}'); "
        f"os.rename({str(out)!r} + '.new', {str(out)!r}); time.sleep(60)"
    )
    recorder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import asyncio, sys\n"
            "from onoats.stt import whisper_download as w\n"
            "w.model_folder = lambda *a, **k: None\n"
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
        for pid in map(int, out.read_text().split()):
            _wait_for(lambda pid=pid: _gone(pid), "the download outlived its recorder")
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
    assert whisper_download.model_folder("org/model", mlx=False) is None
    error[0] = ValueError("Invalid model size 'huge'")
    with pytest.raises(WhisperModelError, match="STT_MODEL") as info:
        whisper_download.model_folder("huge", mlx=False)
    assert "huge" not in str(info.value)  # it can be a secret


def test_a_stop_during_a_model_load_still_exits_cleanly():
    """A call left running must not fail the bounded loop teardown (rc 1)."""
    import contextlib
    import threading

    from onoats._event_loop import run_bounded_event_loop

    release = threading.Event()
    exits = []

    async def stop_during_the_call():
        call = asyncio.ensure_future(run_in_own_thread(release.wait, 30))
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
        assert await run_in_own_thread(divmod, 7, b=2) == (3, 1)

    def divmod(a, *, b):
        return a // b, a % b

    asyncio.run(both())

    async def fails():
        await run_in_own_thread(int, "x")

    with pytest.raises(ValueError):
        asyncio.run(fails())


MLX_FILES = ("config.json", "weights.safetensors", "weights.npz")
CPU_FILES = (
    "model.bin",
    "vocabulary.txt",
    "vocabulary.json",
    "tokenizer.json",
    "config.json",
)


@pytest.mark.parametrize("local", [False, True], ids=["cached", "folder"])
@pytest.mark.parametrize("mlx", [True, False])
def test_a_model_is_here_only_with_all_the_files_it_needs(
    monkeypatch, tmp_path, mlx, local
):
    """Every set of files, in the cache and in a folder named in the setting."""
    from itertools import product

    names = MLX_FILES if mlx else CPU_FILES
    for n, present in enumerate(product([False, True], repeat=len(names))):
        folder = tmp_path / str(n)
        folder.mkdir()
        have = {name for name, there in zip(names, present, strict=True) if there}
        for name in have:
            (folder / name).write_text("")
        hub = types.ModuleType("huggingface_hub")
        hub.hf_hub_download = hub.snapshot_download = None
        hub.try_to_load_from_cache = None
        hub.try_to_load_from_cache = lambda repo, name, folder=folder: (
            str(folder / name) if (folder / name).exists() else None
        )
        faster = types.ModuleType("faster_whisper")
        faster.download_model = lambda model, local_files_only, folder=folder: str(
            folder
        )
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
        monkeypatch.setitem(sys.modules, "faster_whisper", faster)
        loads = False
        if mlx:
            complete = "config.json" in have and len(have) > 1
        else:
            loads = "model.bin" in have and any("vocab" in name for name in have)
            complete = loads and "tokenizer.json" in have
        model = str(folder) if local else "org/model"
        if complete:
            assert whisper_download.model_folder(model, mlx=mlx) == str(folder)
        elif local and not loads:  # a download cannot help
            with pytest.raises(WhisperModelError, match="complete model"):
                whisper_download.model_folder(model, mlx=mlx)
        else:
            assert whisper_download.model_folder(model, mlx=mlx) is None


@pytest.mark.parametrize("multilingual", [False, True])
@pytest.mark.parametrize("file", ["vocabulary.txt", "vocabulary.json"])
@pytest.mark.parametrize(
    "cached", ["", "openai/whisper-tiny", "openai/whisper-tiny.en"]
)
def test_a_cpu_model_without_a_tokenizer_needs_the_one_faster_whisper_takes(
    monkeypatch, tmp_path, multilingual, file, cached
):
    """faster-whisper would ask Hugging Face for it at every load, with no limit."""
    _tiny_whisper(tmp_path, multilingual, file)
    ctranslate2 = pytest.importorskip("ctranslate2")
    # The rule in whisper_download is the one CTranslate2 has.
    loaded = ctranslate2.models.Whisper(str(tmp_path))
    assert loaded.is_multilingual == multilingual
    assert whisper_download.english_only(str(tmp_path)) == (not multilingual)

    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = hub.snapshot_download = None
    hub.try_to_load_from_cache = None
    hub.try_to_load_from_cache = lambda repo, name: (
        "/cache/tokenizer.json" if (repo, name) == (cached, "tokenizer.json") else None
    )
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    takes = "openai/whisper-tiny" if multilingual else "openai/whisper-tiny.en"
    found = whisper_download.model_folder(str(tmp_path), mlx=False)
    assert found == (str(tmp_path) if cached == takes else None)


def _tiny_whisper(folder, multilingual, file):
    """The smallest Whisper model that CTranslate2 loads; its weights are zeros."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("ctranslate2")
    from ctranslate2.specs import whisper_spec

    words = ["a", "b", "<|endoftext|>", "<|startoftranscript|>", "<|en|>"]
    words += ["<|transcribe|>", "<|nospeech|>", "<|notimestamps|>", "<|0.00|>"]
    if multilingual:
        words.insert(2, "")
    size = 8

    def zeros(*shape):
        return np.zeros(shape, np.float32)

    def norm(spec):
        spec.gamma, spec.beta = zeros(size), zeros(size)

    def linear(spec, outputs, inputs):
        spec.weight, spec.bias = zeros(outputs, inputs), zeros(outputs)

    def layer(spec, attentions):
        for attention, outputs in attentions:
            norm(attention.layer_norm)
            for part, width in zip(attention.linear, outputs, strict=True):
                linear(part, width * size, size)
        norm(spec.ffn.layer_norm)
        linear(spec.ffn.linear_0, size, size)
        linear(spec.ffn.linear_1, size, size)

    spec = whisper_spec.WhisperSpec(1, 1, 1, 1)
    encoder, decoder = spec.encoder, spec.decoder
    for conv, inputs in ((encoder.conv1, 80), (encoder.conv2, size)):
        conv.weight, conv.bias = zeros(size, inputs, 3), zeros(size)
    encoder.position_encodings.encodings = zeros(1500, size)
    decoder.position_encodings.encodings = zeros(448, size)
    decoder.embeddings.weight = decoder.projection.weight = zeros(len(words), size)
    norm(encoder.layer_norm)
    norm(decoder.layer_norm)
    layer(encoder.layer[0], [(encoder.layer[0].self_attention, (3, 1))])
    block = decoder.layer[0]
    layer(block, [(block.self_attention, (3, 1)), (block.attention, (1, 2, 1))])
    spec.config.suppress_ids = spec.config.suppress_ids_begin = []
    spec.config.lang_ids = spec.config.alignment_heads = []
    spec.register_vocabulary(words)
    spec.validate()
    spec.save(str(folder))
    if file == "vocabulary.txt":
        (folder / "vocabulary.json").unlink()
        (folder / file).write_text("\n".join(words) + "\n")


@pytest.mark.parametrize("fails", ["", "model", "tokenizer"])
@pytest.mark.parametrize("given", ["name", "folder"])
@pytest.mark.parametrize("multilingual", [False, True])
@pytest.mark.parametrize("here", ["in the folder", "needed", "other", "none"])
def test_only_a_tokenizer_that_the_model_needs_is_downloaded(
    monkeypatch, tmp_path, given, multilingual, here, fails
):
    """``here``: which tokenizer is on this computer. No other can refuse the Start."""
    needed, other = "openai/whisper-tiny.en", "openai/whisper-tiny"
    if multilingual:
        needed, other = other, needed
    folder, cache, asked = tmp_path / "model", tmp_path / "cache", tmp_path / "asked"
    folder.mkdir()
    cache.mkdir()
    asked.write_text("")
    (folder / "vocabulary.txt").write_text("a\n\nb\n" if multilingual else "a\nb\n")
    if given == "folder":
        (folder / "model.bin").write_text("")
    if here == "in the folder":
        (folder / "tokenizer.json").write_text("{}")
    if here in ("needed", "other"):
        repo = needed if here == "needed" else other
        (cache / repo.replace("/", "--")).write_text("{}")

    def download_model(model, *, local_files_only):
        assert (model, local_files_only) == ("org/model", True)
        return str(folder)

    faster = types.ModuleType("faster_whisper")
    faster.download_model = download_model
    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = hub.snapshot_download = None
    hub.try_to_load_from_cache = None
    hub.try_to_load_from_cache = lambda repo, name: (
        str(path) if (path := cache / repo.replace("/", "--")).exists() else None
    )
    monkeypatch.setitem(sys.modules, "faster_whisper", faster)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    # The real child, with a file in place of each download.
    script = (
        "import sys\nname = sys.argv[1]\n"
        f"open({str(asked)!r}, 'a').write(name + '\\n')\n"
        "if {fail}: raise OSError('no')\n"
        "open({path}, 'w').close()\n"
    )
    monkeypatch.setattr(
        whisper_download,
        "_DOWNLOAD_CPU",
        script.format(fail=fails == "model", path=repr(str(folder / "model.bin"))),
    )
    monkeypatch.setattr(
        whisper_download,
        "_DOWNLOAD_TOKENIZER",
        script.format(
            fail=fails == "tokenizer",
            path=f"{str(cache)!r} + '/' + name.replace('/', '--')",
        ),
    )
    model = "org/model" if given == "name" else str(folder)
    expected = ["org/model"] * (given == "name")
    refused = fails == "model" and given == "name"
    if here in ("other", "none") and not refused:
        expected.append(needed)
        refused = fails == "tokenizer"
    run = ensure_whisper_model(model, mlx=False, on_download=lambda: None)
    if refused:
        with pytest.raises(WhisperModelError, match="disk space"):
            asyncio.run(run)
    else:
        asyncio.run(run)
    assert asked.read_text().split() == expected


def test_the_downloads_ask_for_what_they_are_given(monkeypatch):
    asked = []
    faster = types.ModuleType("faster_whisper")
    faster.download_model = lambda *args: asked.append(args)
    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = hub.snapshot_download = None
    hub.try_to_load_from_cache = None
    hub.hf_hub_download = lambda *args: asked.append(args)
    hub.snapshot_download = lambda *, repo_id: asked.append((repo_id,))
    monkeypatch.setitem(sys.modules, "faster_whisper", faster)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setattr(sys, "argv", ["-c", "org/x"])
    for name in ("_DOWNLOAD_CPU", "_DOWNLOAD_MLX", "_DOWNLOAD_TOKENIZER"):
        exec(getattr(whisper_download, name), {})
    assert asked == [("org/x",), ("org/x",), ("org/x", "tokenizer.json")]


def test_all_downloads_of_a_model_share_one_limit(monkeypatch):
    monkeypatch.setattr(whisper_download, "DOWNLOAD_LIMIT_SEC", 4.0)
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: None)
    monkeypatch.setattr(
        whisper_download, "_tokenizer_to_download", lambda model: "org/t"
    )
    script = "import time; time.sleep(2.5)"
    monkeypatch.setattr(whisper_download, "_DOWNLOAD_CPU", script)
    monkeypatch.setattr(whisper_download, "_DOWNLOAD_TOKENIZER", script)
    began = time.monotonic()
    with pytest.raises(WhisperModelError, match="longer than an hour"):
        asyncio.run(ensure_whisper_model("org/m", mlx=False, on_download=lambda: None))
    assert 3.5 < time.monotonic() - began < 15


# --- The supervisor ----------------------------------------------------------


def test_a_refused_start_never_spawns_the_capturer(monkeypatch, tmp_path):
    async def refuse(model, *, mlx, on_download):
        on_download()
        seen.append(status.read_status(tmp_path))
        raise WhisperModelError("The model could not be downloaded.")

    seen = []
    spawned = tmp_path / "spawned"
    capturer = tmp_path / "capturer"
    capturer.write_text(f"#!/bin/sh\ntouch {spawned}\n")
    capturer.chmod(0o755)
    monkeypatch.setattr(whisper_download, "ensure_whisper_model", refuse)
    monkeypatch.setattr(runtime, "_whisper_packages_missing", lambda: None)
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
        monkeypatch.setattr(runtime, "_whisper_packages_missing", lambda: None)
        run = asyncio.create_task(
            cli._supervise_socket_session([], config=_config("whisper"))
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
    monkeypatch.setattr(audio_devices, "require_portaudio", lambda: None)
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


@pytest.mark.parametrize("mlx", [True, False])
def test_whisper_loads_from_the_folder_that_was_checked(
    monkeypatch, tmp_path, needs_whisper, mlx
):
    """Given a name, the packages contact Hugging Face at every load."""
    from pipecat.services.whisper.stt import WhisperSTTService

    monkeypatch.setitem(sys.modules, "mlx_whisper", types.ModuleType("mlx_whisper"))
    sys.modules["mlx_whisper"].transcribe = lambda audio, **kwargs: {"segments": []}
    monkeypatch.setattr(WhisperSTTService, "_load", lambda self: None)
    monkeypatch.setattr(runtime, "_whisper_model", lambda cfg: ("org/model", mlx))
    monkeypatch.setattr(runtime, "_mlx_available", lambda: mlx)
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: "/folder")
    service = asyncio.run(
        runtime._create_stt_service(config=_config("whisper"))
    ).service
    assert service._settings.model == "/folder"


@pytest.mark.parametrize("own", [True, False])
def test_a_failed_cpu_load_quotes_only_the_models_own_errors(
    monkeypatch, needs_whisper, own
):
    from pipecat.services.whisper.stt import WhisperSTTService

    error = RuntimeError("Unable to open file 'model.bin'") if own else None

    def load(self):
        raise error or LookupError("Invalid port: 'S3C'")

    monkeypatch.setattr(WhisperSTTService, "_load", load)
    monkeypatch.setattr(runtime, "_whisper_model", lambda cfg: ("org/model", False))
    monkeypatch.setattr(runtime, "_mlx_available", lambda: False)
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: "/folder")
    with pytest.raises(RuntimeError) as info:
        asyncio.run(runtime._create_stt_service(config=_config("whisper")))
    if own:
        assert info.value is error
    else:
        assert isinstance(info.value, runtime.SttPreflightError)
        assert "LookupError" in str(info.value) and "S3C" not in str(info.value)
        assert info.value.__suppress_context__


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


@pytest.mark.parametrize("section", ["stt", "audio", "storage"])
@pytest.mark.parametrize("source", ["socket", "portaudio"])
@pytest.mark.parametrize("entry", ["bot", "supervisor", "dual", "single"])
def test_a_section_that_is_not_a_table_refuses_the_start_in_one_line(
    monkeypatch, tmp_path, capsys, entry, source, section
):
    """``bot`` with ``socket`` is how the app starts it, with its own data folder."""
    from onoats import __main__ as single
    from onoats import dual

    data_dir = tmp_path / "data"
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'{section} = "SECRET"\n')
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AUDIO_SOURCE", source)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/usr/bin/true")
    monkeypatch.delenv("STT_SERVICE", raising=False)
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    run = {
        "bot": lambda rest: cli.main(["bot", *rest]),
        "supervisor": cli._run_socket_supervisor,
        "dual": dual.main,
        "single": single.main,
    }[entry]
    assert run([]) == 1
    err = capsys.readouterr().err
    text = f"{section} in config.toml is not a [{section}] table"
    assert text in err.splitlines()
    assert "Traceback" not in err and "SECRET" not in err
    record = status.read_status(data_dir)
    assert not record.running and record.last_error == text


_SERVICES = 'STT_SERVICE or [stt].service must be "whisper", "websocket" or "deepgram"'
_SOURCES = 'AUDIO_SOURCE or [audio].source must be "portaudio" or "socket"'


@pytest.mark.parametrize("where", ["env", "file"])
@pytest.mark.parametrize("diarization", ["0", "1"])
@pytest.mark.parametrize(
    ("entry", "source", "service", "text"),
    [
        ("bot", "socket", "hf_SECRET", _SERVICES),
        ("bot", "portaudio", "hf_SECRET", _SERVICES),
        ("single", "portaudio", "hf_SECRET", _SERVICES),
        # `bot-single` reads no audio source: it always records with PortAudio.
        ("bot", "hf_SECRET", "whisper", _SOURCES),
        ("dual", "hf_SECRET", "whisper", _SOURCES),
        ("bot", "hf_SECRET", "hf_SECRET", _SERVICES),
    ],
)
def test_an_unknown_service_or_source_refuses_the_start_without_its_value(
    monkeypatch, tmp_path, capsys, entry, source, service, text, diarization, where
):
    """It can be a pasted key. Nothing that can download or capture runs first."""
    from loguru import logger

    from onoats import __main__ as single
    from onoats import dual

    async def too_late(*_args, **_kwargs):
        pytest.fail("the Start went on")

    data_dir = tmp_path / "data"
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/usr/bin/true")
    monkeypatch.setenv("ONOATS_DIARIZATION", diarization)
    for name, value in (("AUDIO_SOURCE", source), ("STT_SERVICE", service)):
        if where == "env":
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    if where == "file":
        config.write_text(
            f'[audio]\nsource = "{source}"\n[stt]\nservice = "{service}"\n'
        )
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    monkeypatch.setattr(runtime, "check_stt_at_start", too_late)
    monkeypatch.setattr(runtime, "_preflight_diarization", too_late)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", too_late)
    monkeypatch.setattr(dual, "_record_dual", too_late)
    monkeypatch.setattr(single, "_record_single", too_late)
    run = {
        "bot": lambda: cli.main(["bot"]),
        "dual": lambda: dual.main([]),
        "single": lambda: single.main([]),
    }[entry]
    logged = []
    sink = logger.add(logged.append, level="TRACE")
    try:
        assert run() == 1
    finally:
        logger.remove(sink)
    out, err = capsys.readouterr()
    assert text in err.splitlines()
    written = (data_dir / ".active" / status.STATUS_FILENAME).read_text()
    shown = out + err + "".join(logged) + written
    # The settings are read in lower case.
    assert "secret" not in shown.lower() and "Traceback" not in shown
    record = status.read_status(data_dir)
    assert not record.running and record.last_error == text
    # The service is checked first, when the source is not read yet.
    known = "socket" if (entry, source) == ("bot", "socket") else "portaudio"
    assert record.audio_source == ("" if text == _SOURCES else known)


_IGNORED = [
    ("ONOATS_AUDIO_HEARTBEAT_SEC", "tuning", "audio_heartbeat_sec"),
    ("ONOATS_DIARIZATION", "stt", "diarization"),
    ("ONOATS_DIARIZATION_IDLE_REMINT_SEC", "stt", "diarization_idle_remint_sec"),
    ("ONOATS_DIARIZATION_OTHER_SPEAKER_SEC", "stt", "diarization_other_speaker_sec"),
    ("STT_LAUNCHD_LABEL", "stt", "launchd_label"),
]


@pytest.mark.parametrize(
    ("env", "table", "key", "value", "where"),
    # With "!" it is no launchd label either.
    [
        (*setting, "hf_SECRET!", where)
        for setting in _IGNORED
        for where in ("env", "file")
    ]
    # Only the file can hold another type.
    + [("STT_LAUNCHD_LABEL", "stt", "launchd_label", ["hf_SECRET"], "file")],
)
def test_an_ignored_setting_is_logged_without_its_value(
    monkeypatch, env, table, key, value, where
):
    """The Start goes on with the default. The value can be a pasted key."""
    from loguru import logger

    import onoats.config as config_module

    monkeypatch.setattr(config_module, "_warned_diarization_values", set())
    raw = {}
    monkeypatch.delenv(env, raising=False)
    if where == "file":
        raw = {table: {key: value}}
    else:
        monkeypatch.setenv(env, value)
    logged = []
    sink = logger.add(logged.append, level="TRACE")
    try:
        runtime.RecorderSessionConfig.capture(OnoatsConfig(raw=raw))
    finally:
        logger.remove(sink)
    shown = "".join(logged)
    assert "WARNING" in shown
    assert key in shown or env in shown
    assert "secret" not in shown.lower()


_PORT = "STT_WS_PORT or [stt].ws_port must be a number"
_INDEX = "INPUT_DEVICE must be a device index from `onoats devices`"


@pytest.mark.parametrize(
    ("entry", "source", "env", "stt", "text"),
    [
        (entry, source, env, stt, _PORT)
        for entry, source in (
            ("bot", "portaudio"),
            ("bot", "socket"),
            ("bot-single", "portaudio"),
        )
        for env, stt in (
            ({"STT_WS_PORT": "hf_SECRET"}, {}),
            ({}, {"ws_port": '"hf_SECRET"'}),
            ({}, {"ws_port": '["hf_SECRET"]'}),
        )
    ]
    + [("bot-single", "portaudio", {"INPUT_DEVICE": "hf_SECRET"}, {}, _INDEX)],
)
def test_a_number_that_is_not_one_refuses_the_start_without_its_value(
    monkeypatch, tmp_path, capsys, entry, source, env, stt, text
):
    from loguru import logger

    from onoats import __main__ as single
    from onoats import dual

    async def too_late(*_args, **_kwargs):
        pytest.fail("the Start went on")

    data_dir = tmp_path / "data"
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    keys = {"service": '"websocket"', "ws_host": '"127.0.0.1"', **stt}
    config.write_text("[stt]\n" + "".join(f"{k} = {v}\n" for k, v in keys.items()))
    monkeypatch.setenv("ONOATS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ONOATS_CAPTURER_BIN", "/usr/bin/true")
    monkeypatch.setenv("AUDIO_SOURCE", source)
    for name in ("STT_SERVICE", "STT_WS_URI", "STT_WS_SOCKET", "STT_WS_HOST"):
        monkeypatch.delenv(name, raising=False)
    for name in ("STT_WS_PORT", "INPUT_DEVICE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    monkeypatch.setattr(runtime, "check_stt_at_start", too_late)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", too_late)
    monkeypatch.setattr(dual, "_record_dual", too_late)
    monkeypatch.setattr(single, "_record_single", too_late)
    logged = []
    sink = logger.add(logged.append, level="TRACE")
    try:
        assert cli.main([entry]) == 1
    finally:
        logger.remove(sink)
    out, err = capsys.readouterr()
    assert text in err.splitlines()
    written = (data_dir / ".active" / status.STATUS_FILENAME).read_text()
    shown = out + err + "".join(logged) + written
    assert "SECRET" not in shown and "Traceback" not in shown
    assert status.read_status(data_dir).last_error == text


def test_an_unknown_log_level_is_reported_without_its_value(tmp_path):
    """It is read when the module is imported, so in a process of its own."""
    done = subprocess.run(
        [sys.executable, "-c", "import onoats.__main__"],
        env={**os.environ, "LOG_LEVEL": "hf_SECRET", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "LOG_LEVEL is not a log level; using INFO" in done.stderr
    assert "SECRET" not in done.stdout + done.stderr


def test_an_ignored_timeout_is_logged_without_its_value(monkeypatch):
    from loguru import logger

    monkeypatch.setenv("SHUTDOWN_DRAIN_TIMEOUT_SEC", "hf_SECRET")
    logged = []
    sink = logger.add(logged.append, level="TRACE")
    try:
        assert runtime._env_float("SHUTDOWN_DRAIN_TIMEOUT_SEC", 8.0) == 8.0
    finally:
        logger.remove(sink)
    shown = "".join(logged)
    assert "SHUTDOWN_DRAIN_TIMEOUT_SEC" in shown and "SECRET" not in shown


@pytest.mark.parametrize(
    ("section", "command"),
    [
        ("storage", "bot"),
        ("storage", "bot-single"),
        ("storage", "status"),
        ("storage", "stop"),
        ("audio", "bot"),
        ("audio", "bot-single"),
        ("speakers", "convert"),
    ],
)
def test_a_section_that_is_not_a_table_is_never_a_traceback(
    monkeypatch, tmp_path, capsys, command, section
):
    config = tmp_path / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'{section} = "SECRET"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)
    assert cli.main([command]) == 1
    err = capsys.readouterr().err
    assert f"{section} in config.toml is not a [{section}] table" in err
    assert "Traceback" not in err and "SECRET" not in err


@pytest.mark.parametrize(
    "argv",
    [
        ["deepgram-key", "status"],
        ["devices"],
        ["diarizer", "status", "--json"],
        ["init", "--non-interactive", "--no-preflight"],
        ["model", "status", "--json"],
    ],
    ids=lambda argv: argv[0],
)
def test_a_broken_storage_section_stops_no_command_without_a_data_folder(
    monkeypatch, tmp_path, capsys, argv
):
    from onoats.config.audio_devices import PortAudioMissingError
    from onoats.stt import diarization_model

    config = tmp_path / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('storage = "SECRET"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    monkeypatch.setattr("onoats.config._DEV_ENV_PATH", tmp_path / "none")
    monkeypatch.setattr(diarization_model, "weights_cached", lambda: False)
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: None)
    monkeypatch.setattr("onoats.stt.whisper_model.mlx_required", lambda: False)

    def no_portaudio():
        raise PortAudioMissingError("no PortAudio here")

    # `devices` would list the devices of this machine; its own error is enough.
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", no_portaudio)
    rc = cli.main(argv)
    out, err = capsys.readouterr()
    assert "storage in config.toml" not in err and "SECRET" not in out + err
    if argv == ["devices"]:
        assert (rc, err) == (1, "onoats devices: no PortAudio here\n")
    else:
        assert rc == 0 and out


@pytest.mark.parametrize("entry", ["bot", "supervisor", "dual", "single", "convert"])
def test_a_module_entrypoint_shows_a_broken_section_in_one_line(
    monkeypatch, tmp_path, capsys, entry
):
    from onoats import __main__ as single
    from onoats import convert, dual

    section = "speakers" if entry == "convert" else "categories"
    config = tmp_path / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'{section} = "SECRET"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    monkeypatch.delenv("ONOATS_CATEGORIES", raising=False)
    run = {
        "bot": lambda rest: cli.main(["bot", *rest]),
        "supervisor": cli._run_socket_supervisor,
        "dual": dual.main,
        "single": single.main,
        "convert": convert.main,
    }[entry]
    argv = ["--once"] if entry == "convert" else ["--category", "seminars"]
    assert run(argv) == 1
    err = capsys.readouterr().err
    assert f"{section} in config.toml is not a [{section}] table" in err
    assert "Traceback" not in err and "SECRET" not in err
    # The app reads this tag, and then points at [categories].
    assert ("ONOATS-ERROR invalid-category" in err) == (entry != "convert")


@pytest.mark.parametrize(
    ("service", "model", "shown"),
    [
        ("whisper", "", "default"),
        ("whisper", "large-v3", "large-v3"),
        ("whisper", "org/SECRET", "custom"),
        ("whisper", "hf_SECRET", "custom"),
        ("deepgram", "nova-3-medical", "nova-3-medical"),
        ("deepgram", "SECRET", "custom"),
    ],
)
def test_the_banner_shows_a_published_model_name_only(
    monkeypatch, service, model, shown
):
    monkeypatch.delenv("STT_MODEL", raising=False)
    monkeypatch.delenv("STT_SERVICE", raising=False)
    config = _config(service, **{service: {"model": model}})
    label = runtime.RecorderSessionConfig.capture(config).display_label
    assert label == f"{service} / model={shown}"


@pytest.mark.parametrize("stamped", [False, True])
@pytest.mark.parametrize(
    ("model", "shown"), [("nova-3-medical", "nova-3-medical"), ("SECRET", "custom")]
)
def test_the_log_names_a_published_deepgram_model_only(
    monkeypatch, tmp_path, model, shown, stamped
):
    monkeypatch.delenv("STT_MODEL", raising=False)
    monkeypatch.delenv("STT_SERVICE", raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", KEY)
    lines = []
    sink = runtime.logger.add(lines.append, level="DEBUG", format="{message}")
    try:
        asyncio.run(
            runtime._create_stt_service(
                config=_config("deepgram", deepgram={"model": model}),
                stamp_segment_samples=stamped,
            )
        )
    finally:
        runtime.logger.remove(sink)
    assert [line for line in lines if f"STT: deepgram (model={shown}," in line]
    assert not [line for line in lines if "SECRET" in line]


@pytest.mark.parametrize("kind", ["OSError", "ValueError"])
def test_a_failed_download_names_a_published_model_only(kind):
    assert "SECRET" not in whisper_download._download_failure("org/SECRET", kind)
    assert "large-v3" in whisper_download._download_failure("large-v3", kind)
