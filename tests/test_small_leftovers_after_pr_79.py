"""Four small things that review of PRs 77-79 left open.

A device name nobody has, a device pick that cannot be made without a terminal,
the way ``onoats model`` ends, and which Whisper names count as published.
"""

from __future__ import annotations

import importlib
import itertools
import os
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest
from loguru import logger

from onoats import init
from onoats.config import ConfigError, audio_devices, load_config, stt_model_owner
from onoats.stt import whisper_model

_KEY = "sk-live-0123456789abcdef"


class _FakePortAudio:
    """PortAudio's device list, with one device for each thing that can be wrong."""

    DEVICES = [
        {"name": "Built-in Mic", "maxInputChannels": 1, "maxOutputChannels": 0},
        {"name": "Speakers", "maxInputChannels": 0, "maxOutputChannels": 2},
        {"name": "Loopback", "maxInputChannels": 2, "maxOutputChannels": 2},
        {"name": "Slow Mic", "maxInputChannels": 1, "maxOutputChannels": 0},
    ]
    default_input: int | None = 0

    def __init__(self):
        self.terminated = False

    def get_device_count(self):
        return len(self.DEVICES)

    def get_device_info_by_index(self, index):
        return {**self.DEVICES[index], "index": index, "defaultSampleRate": 16000.0}

    def get_default_input_device_info(self):
        if self.default_input is None:
            raise OSError("No Default Input Device Available")
        return self.get_device_info_by_index(self.default_input)

    def is_format_supported(self, rate, *, input_device, **kwargs):
        if self.DEVICES[input_device]["name"] == "Slow Mic":
            raise ValueError("Invalid sample rate")
        return True

    def terminate(self):
        self.terminated = True


@pytest.fixture
def fake_pyaudio(monkeypatch, tmp_path):
    module = SimpleNamespace(PyAudio=_FakePortAudio, paInt16=8)
    monkeypatch.setitem(sys.modules, "pyaudio", module)
    monkeypatch.setattr(audio_devices, "require_portaudio", lambda: None)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("MIC_INPUT_DEVICE", "SYSTEM_INPUT_DEVICE", "INPUT_DEVICE"):
        monkeypatch.delenv(name, raising=False)
    return module


@pytest.fixture
def warnings_logged():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
    yield lines
    logger.remove(sink)


# problem: what the setting holds, and what the warning says of it.
_PROBLEMS = {
    "name of no device": (_KEY, "matches no input device that works at 16000Hz"),
    "name of an output": ("Speakers", "matches no input device that works at 16000Hz"),
    "name, wrong rate": ("Slow Mic", "matches no input device that works at 16000Hz"),
    "index of no device": (9, "(9) is not the index of a device"),
    "index of an output": (1, "([1] Speakers) has no input channels"),
    "index, wrong rate": (3, "([3] Slow Mic) does not support 16000Hz"),
}
_LAST_USED = {"mic": "The last used microphone", "system": "The last used system input"}
_GOOD = {"mic": "Built-in Mic", "system": "Loopback"}


def _device_cells():
    """caller x branch x source x problem, without what a caller cannot be given."""
    sources = {
        "bot": ("env", "file", "last used"),
        "bot-single": ("env", "last used"),
        "init": ("flag", "env", "file"),
    }
    for caller, arm, problem in itertools.product(sources, _GOOD, _PROBLEMS):
        for source in sources[caller]:
            by_name = problem.startswith("name")
            # bot-single has one input, and reads and saves an index.
            if caller == "bot-single" and (arm == "system" or by_name):
                continue
            # The dual picker saves names.
            if caller == "bot" and source == "last used" and not by_name:
                continue
            yield caller, arm, source, problem


def _run_picker(caller, flags=()):
    """What the caller chose: indexes, or the ``[devices]`` that init wrote."""
    if caller == "bot-single":
        value = os.environ.get("INPUT_DEVICE")
        return audio_devices.select_input_device(int(value) if value else None)
    if caller == "init":
        assert init.main([*flags, "--non-interactive", "--no-preflight"]) == 0
        cfg = load_config()
        return cfg.file_device("mic") or None, cfg.file_device("system") or None
    cfg = load_config()  # as dual._build_portaudio_transports does
    return audio_devices.select_dual_input_devices(
        cfg.mic_device or None,
        cfg.system_device or None,
        mic_source=cfg.mic_device_source,
        system_source=cfg.system_device_source,
    )


@pytest.mark.parametrize(("caller", "arm", "source", "problem"), list(_device_cells()))
def test_a_warning_says_where_an_unusable_device_came_from_and_only_that_it_is_not_used(
    fake_pyaudio, warnings_logged, monkeypatch, capsys, caller, arm, source, problem
):
    """The other branch has a good device in the file. So has this one, where the bad
    one is a flag's or the environment's: the file's setting must not be blamed."""
    bad, said = _PROBLEMS[problem]
    single = caller == "bot-single"
    folder = audio_devices._device_state_dir()
    folder.mkdir(parents=True)
    in_file = dict(_GOOD)
    flags = []
    if source == "flag":
        flags = [f"--{arm}", str(bad)]
        label = f"--{arm}"
    elif source == "env":
        label = "INPUT_DEVICE" if single else f"{arm.upper()}_INPUT_DEVICE"
        monkeypatch.setenv(label, str(bad))
    elif source == "file":
        in_file[arm] = bad
        label = f"[devices].{arm}"
    else:
        label = _LAST_USED[arm]
        del in_file[arm]
        names = {**_GOOD, arm: bad}
        audio_devices._last_dual_device_file().write_text(
            f"{names['mic']}\n{names['system']}\n"
        )
        audio_devices._last_device_file().write_text(f"{bad}\n")
    (folder / "config.toml").write_text(
        "[devices]\n" + "".join(f"{k} = {v!r}\n" for k, v in in_file.items())
    )

    if caller == "bot" and arm == "system":
        with pytest.raises(ConfigError, match="No system loopback input selected"):
            _run_picker(caller)
    elif caller == "init":
        kept = {**_GOOD, arm: None}
        assert _run_picker(caller, flags) == (kept["mic"], kept["system"])
        assert f"note: [devices].{arm} is left unset." in capsys.readouterr().out
    else:
        assert _run_picker(caller) == (0 if single else (0, 2))

    (warning,) = warnings_logged
    text = warning.split(" - ", 1)[1].strip()
    named = bad if source == "last used" and isinstance(bad, str) else None
    subject = f"{label} ({named})" if named else label
    assert text == f"{subject} {said}, so it is not used"


# (system device there, default microphone): what `bot` says; None: it records.
_NO_SYSTEM = "No system loopback input selected"
_NO_MIC = "There is no default microphone"
_SLOW = "does not support 16000Hz"
_FALLBACKS = [
    ("bot", True, 0, None),
    ("bot", True, None, _NO_MIC),
    ("bot", True, 3, _SLOW),
    ("bot", True, 2, "resolved to the same input device"),
    ("bot", False, 0, _NO_SYSTEM),
    ("bot", False, None, _NO_SYSTEM),
    ("bot", False, 3, _NO_SYSTEM),
    ("bot-single", False, 0, None),
    ("bot-single", False, None, _NO_MIC),
    ("bot-single", False, 3, _SLOW),
]


@pytest.mark.parametrize(("caller", "system", "default", "error"), _FALLBACKS)
def test_a_device_problem_the_user_can_fix_is_one_line_that_names_a_setting(
    fake_pyaudio, monkeypatch, caller, system, default, error
):
    """The entrypoints print a ConfigError as one line; anything else is a traceback."""
    monkeypatch.setattr(_FakePortAudio, "default_input", default)
    if system:
        monkeypatch.setenv("SYSTEM_INPUT_DEVICE", "Loopback")
    if error is None:
        assert _run_picker(caller) == ((0, 2) if caller == "bot" else 0)
        return
    with pytest.raises(ConfigError, match=error) as info:
        _run_picker(caller)
    text = str(info.value)
    assert "INPUT_DEVICE" in text and "\n" not in text
    assert ("[devices]" in text) is (caller == "bot")
    assert "No Default Input Device Available" not in text


@pytest.mark.parametrize("entrypoint", ["onoats.dual", "onoats.__main__"])
def test_no_default_microphone_ends_the_command_in_one_line(
    fake_pyaudio, monkeypatch, tmp_path, capsys, entrypoint
):
    """`bot` and `bot-single`: the exit code, and the reason in the status file."""
    from onoats import status

    monkeypatch.setattr(_FakePortAudio, "default_input", None)
    monkeypatch.setenv("SYSTEM_INPUT_DEVICE", "Loopback")
    monkeypatch.setenv("AUDIO_SOURCE", "portaudio")
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("ONOATS_DIARIZATION", "0")
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "data"))
    local_audio = SimpleNamespace(
        LocalAudioTransport=None, LocalAudioTransportParams=None
    )
    monkeypatch.setitem(sys.modules, "pipecat.transports.local.audio", local_audio)
    assert importlib.import_module(entrypoint).main([]) == 1
    err = capsys.readouterr().err
    assert "There is no default microphone." in err
    assert "Traceback" not in err
    record = status.read_status(tmp_path / "data")
    assert record.last_error.startswith("There is no default microphone.")


def test_one_device_for_both_branches_is_a_config_error(fake_pyaudio):
    with pytest.raises(ConfigError, match="separate devices"):
        audio_devices._ensure_distinct_dual_inputs(0, 0, _FakePortAudio())


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT")
def test_ctrl_c_during_onoats_model_download_ends_the_process_itself(tmp_path):
    """The lookup is still in native code when the command is over. Only the hard exit
    tells: a daemon thread does not always abort the interpreter's own shutdown."""
    script = r"""
import ctypes, os, sys
from onoats import _event_loop, cli, config
from onoats.stt import whisper_download, whisper_model
def stuck(*args, **kwargs):
    os.write(1, b"in the call\n")  # sys.stdout is held back here
    ctypes.CDLL(None).sleep(60)
def hard_exit(code):
    os.write(1, b"hard exit")
    os._exit(code)
config.load_dev_env = lambda: None
whisper_model.mlx_installed = lambda: True
whisper_download.model_folder = stuck
_event_loop.OWN_CALL_GRACE_SECONDS = 0.1
_event_loop._HARD_EXIT = hard_exit
sys.exit(cli.main(["model", "download"]))
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline() == "in the call\n"
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)
    finally:
        process.kill()
    assert (process.returncode, out) == (130, "hard exit"), err
    assert err == "onoats model: download stopped\n"


@pytest.mark.parametrize("name", ["large-v3", "turbo", "Systran/faster-whisper-base"])
def test_a_published_name_is_shown_as_it_is(name):
    assert whisper_model.published_or(name, "other") == name


@pytest.mark.parametrize("name", ["Large-V3", "TURBO", _KEY])
def test_only_the_exact_published_name_is_shown(name):
    """The loaders match exactly too: a miscased name falls back to the default (MLX)
    or is refused (CPU), so a message must not say that it names a model."""
    assert whisper_model.published_or(name, "other") == "other"


@pytest.mark.parametrize("name", ["Large-V3", "TURBO"])
def test_ownership_ignores_case_on_purpose(name):
    """The menu and its Swift mirror must not hand a miscased Whisper name to Deepgram."""
    assert stt_model_owner(name) == "whisper"
