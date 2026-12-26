"""Import-leak guard: onoats entrypoints must not pull koda / heavy deps.

Importing the recorder entrypoints (``onoats.runtime`` and ``onoats.__main__``)
must NOT drag ``shared.*`` (koda), ``anthropic``, ``fastapi``, ``google.genai``,
``aiosqlite``, or ``mlx_whisper`` into ``sys.modules``. These would re-couple
onoats to koda or load the SQLite / LLM / MLX stacks the recorder never uses.
"""

from __future__ import annotations

import os
import subprocess
import sys

_FORBIDDEN = ["shared", "anthropic", "fastapi", "aiosqlite", "mlx_whisper", "mlx_audio"]


def _import_in_subprocess(module: str, forbidden: list[str]) -> None:
    """Import ``module`` in a clean interpreter and assert no forbidden module loaded."""
    checks = "; ".join(
        f"assert not any(m=={f!r} or m.startswith({f + '.'!r}) for m in sys.modules), "
        f"{f!r} + ' leaked into sys.modules'"
        for f in forbidden
    )
    # google.genai is the LLM client; google.* (protobuf etc.) is pulled by
    # pipecat transitively, so only forbid the genai subpackage specifically.
    code = (
        f"import {module}, sys; {checks}; "
        "assert 'google.genai' not in sys.modules, 'google.genai leaked'"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"importing {module} leaked a forbidden module:\n{result.stderr}"
    )


# Loaded only once a service that needs them is chosen.
_STT_BACKENDS = [
    "faster_whisper",
    "mlx",
    "deepgram",
    "pipecat.services.whisper",
    "pipecat.services.deepgram",
]


def test_runtime_import_is_clean():
    _import_in_subprocess("onoats.runtime", _FORBIDDEN + _STT_BACKENDS)


def test_main_import_is_clean():
    _import_in_subprocess("onoats.__main__", _FORBIDDEN + _STT_BACKENDS)


def test_cli_and_dual_import_loads_no_stt_backend():
    for module in ("onoats.cli", "onoats.dual"):
        _import_in_subprocess(module, _FORBIDDEN + _STT_BACKENDS)


def test_flag_off_websocket_build_loads_no_stt_backend():
    code = f"""
import asyncio, sys
from onoats import runtime
from onoats.config import OnoatsConfig
from onoats.dual import _build_dual_pipeline
from pipecat.processors.frame_processor import FrameProcessor

class P(FrameProcessor):
    pass

class T:
    def input(self):
        return P()

async def no_preflight(*a, **k):
    return None

runtime._preflight_stt_ws = no_preflight
cfg = OnoatsConfig(raw={{"stt": {{"service": "websocket", "ws_socket": "/tmp/x.sock"}}}})

async def build():
    mic = (await runtime._create_stt_service(config=cfg)).service
    system = (
        await runtime._create_stt_service(config=cfg, stamp_segment_samples=False)
    ).service
    _build_dual_pipeline(T(), T(), P(), P(), mic, system, P(), P(), diarization=False)

asyncio.run(build())
forbidden = {_STT_BACKENDS + ["mlx_whisper", "mlx_audio"]!r}
bad = [m for m in sys.modules if any(m == f or m.startswith(f + ".") for f in forbidden)]
assert not bad, f"loaded by a flag-off websocket build: {{bad}}"
"""
    env = {k: v for k, v in os.environ.items() if k != "STT_SERVICE"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr


def test_flag_off_deepgram_build_loads_no_segmented_module():
    code = """
import asyncio, sys
from onoats import runtime
from onoats.config import OnoatsConfig

runtime._vocabulary_bias = list
cfg = OnoatsConfig(raw={"stt": {"service": "deepgram", "diarization": True}})

async def build():
    for stamp in ({}, {"stamp_segment_samples": False}):
        await runtime._create_stt_service(config=cfg, **stamp)

asyncio.run(build())
assert "onoats.stt.deepgram_service" in sys.modules
assert "onoats.stt.deepgram_stamped" not in sys.modules
"""
    env = {k: v for k, v in os.environ.items() if k != "STT_SERVICE"}
    env["DEEPGRAM_API_KEY"] = "k" * 40
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr


def test_config_and_categories_import_is_clean():
    _import_in_subprocess("onoats.config", _FORBIDDEN)
    _import_in_subprocess("onoats.categories", _FORBIDDEN)


def test_deepgram_does_not_import_the_websocket_service():
    """They share only the connection events; ``stt_server`` is not needed here."""
    _import_in_subprocess(
        "onoats.stt.deepgram_service",
        [*_FORBIDDEN, "stt_server", "onoats.stt.websocket_stt_service"],
    )


def test_dual_and_diarization_modules_import_clean_and_build_flag_off():
    """Importing onoats.dual + the diarization processors, then building the dual
    pipeline with the flag OFF, must never load ``mlx_audio`` (production factory
    imports it lazily on the worker thread, and only with the flag on)."""
    code = """
import sys
import onoats.dual
import onoats.processors.diarization_feeder
import onoats.processors.diarization_labeler
import onoats.stt.diarization_timeline
from pipecat.processors.frame_processor import FrameProcessor
from onoats.dual import _build_dual_pipeline

class P(FrameProcessor):
    pass

class T:
    def input(self):
        return P()

_build_dual_pipeline(T(), T(), P(), P(), P(), P(), P(), P(), diarization=False)
bad = [m for m in sys.modules if m == 'mlx_audio' or m.startswith('mlx_audio.')]
assert not bad, f'mlx_audio leaked: {bad}'
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


_HEAVY = ["pipecat", "mlx", "mlx_audio", "stt_server", "websockets"]


def test_cli_and_status_json_import_without_heavy_deps():
    _import_in_subprocess("onoats.cli", _HEAVY)
    _import_in_subprocess("onoats.status_json", _HEAVY)


def test_status_json_command_runs_without_heavy_deps(tmp_path):
    """The whole ``status --json`` path, not just the import, stays light.

    A non-websocket service never resolves an endpoint, so ``stt_server`` (reached
    lazily through ``onoats.stt.endpoint``) must not load either.
    """
    code = f"""
import io, contextlib, json, sys
from onoats import app_view, cli, effective
app_view.read_app_cli_path = lambda *a, **k: (
    effective.Resolved("/x/onoats", "app-default"), None
)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = cli.main(["status", "--json"])
assert rc == 0, rc
json.loads(buf.getvalue())
heavy = {_HEAVY!r}
bad = [m for m in sys.modules if any(m == h or m.startswith(h + ".") for h in heavy)]
assert not bad, f"heavy modules loaded by status --json: {{bad}}"
"""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ONOATS_DATA_DIR": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "STT_SERVICE": "whisper",
    }
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr


# CLI-only modules: ``effective`` swaps the process-wide ``os.environ``, so the
# recorder path must never load them (AGENTS.md, "Not leaves").
_CLI_ONLY = ["onoats.effective", "onoats.app_view", "onoats.status_json"]


def test_recorder_entrypoints_never_load_cli_only_modules():
    for module in ("onoats.runtime", "onoats.dual", "onoats.__main__"):
        _import_in_subprocess(module, _CLI_ONLY)


def test_segment_spans_import_loads_no_stt_backend():
    _import_in_subprocess(
        "onoats.stt.segment_spans",
        [
            "pipecat.services.whisper",
            "pipecat.services.deepgram",
            "faster_whisper",
            "mlx_whisper",
            "deepgram",
            "mlx",
            "mlx_audio",
        ],
    )


def test_entrypoint_imports_never_load_pyaudio():
    """PortAudio is an extra: nothing that runs on the socket path may import it."""
    for module in ("onoats.cli", "onoats.dual", "onoats.runtime", "onoats.__main__"):
        _import_in_subprocess(module, ["pyaudio"])


def test_version_command_runs_without_heavy_deps(tmp_path):
    """``onoats --version`` is what the app runs to check an install: keep it cheap."""
    code = f"""
import io, contextlib, re, sys
from onoats import cli

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = cli.main(["--version"])
assert rc == 0, rc
assert re.fullmatch(r"onoats [0-9]+[.][0-9]+[.][0-9]+\\n", buf.getvalue()), buf.getvalue()
heavy = {_HEAVY + ["pyaudio", "onoats.runtime", "mlx_whisper"]!r}
bad = [m for m in sys.modules if any(m == h or m.startswith(h + ".") for h in heavy)]
assert not bad, f"heavy modules loaded by --version: {{bad}}"
"""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
    }
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr


def test_whisper_model_leaf_and_download_module_import_no_backend():
    """The model commands import these two before anything runs."""
    leaf_forbidden = [*_HEAVY, "huggingface_hub", "faster_whisper", "mlx_whisper"]
    _import_in_subprocess("onoats.stt.whisper_model", leaf_forbidden)
    _import_in_subprocess("onoats.stt.whisper_download", leaf_forbidden)
