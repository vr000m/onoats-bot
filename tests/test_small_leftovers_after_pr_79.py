"""Four small things that review of PRs 77-79 left open.

A device name nobody has, a device pick that cannot be made without a terminal,
the way ``onoats model`` ends, and which Whisper names count as published.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from loguru import logger

from onoats import cli, init
from onoats.config import ConfigError, audio_devices, stt_model_owner
from onoats.stt import whisper_model

_KEY = "sk-live-0123456789abcdef"


class _FakePortAudio:
    """Two input devices, both of which take every rate."""

    DEVICES = [
        {"name": "Built-in Mic", "maxInputChannels": 1, "maxOutputChannels": 0},
        {"name": "Speakers", "maxInputChannels": 0, "maxOutputChannels": 2},
    ]

    def __init__(self):
        self.terminated = False

    def get_device_count(self):
        return len(self.DEVICES)

    def get_device_info_by_index(self, index):
        return {**self.DEVICES[index], "index": index, "defaultSampleRate": 16000.0}

    def get_default_input_device_info(self):
        return self.get_device_info_by_index(0)

    def is_format_supported(self, *args, **kwargs):
        return True

    def terminate(self):
        self.terminated = True


@pytest.fixture
def fake_pyaudio(monkeypatch, tmp_path):
    module = SimpleNamespace(PyAudio=_FakePortAudio, paInt16=8)
    monkeypatch.setitem(sys.modules, "pyaudio", module)
    monkeypatch.setattr(audio_devices, "require_portaudio", lambda: None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return module


@pytest.fixture
def warnings_logged():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize("setting", ["MIC_INPUT_DEVICE", "SYSTEM_INPUT_DEVICE"])
def test_a_device_name_nobody_has_is_not_repeated(
    fake_pyaudio, warnings_logged, setting
):
    """It can be a key pasted into the wrong setting, and nothing masks an unknown key."""
    assert audio_devices.validate_audio_device(_KEY, setting, need_input=True) is None
    text = "".join(warnings_logged)
    assert setting in text
    assert _KEY not in text
    assert "sk-" not in text


@pytest.mark.parametrize(
    ("source", "named", "not_named"),
    [
        ("from env", "SYSTEM_INPUT_DEVICE", "[devices].system"),
        ("from config", "[devices].system", "SYSTEM_INPUT_DEVICE"),
    ],
)
def test_the_warning_names_the_setting_that_gave_the_device(
    fake_pyaudio, warnings_logged, monkeypatch, source, named, not_named
):
    """Without the text, the setting is all that says where to look."""
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(ConfigError, match=r"\[devices\]\.system"):
        audio_devices.select_dual_input_devices(
            "Built-in Mic", _KEY, mic_source=source, system_source=source
        )
    text = "".join(warnings_logged)
    assert named in text
    assert not_named not in text
    assert _KEY not in text


def test_init_says_which_device_it_drops(fake_pyaudio, warnings_logged):
    argv = ["--mic", "Built-in Mic", "--system", _KEY, "--no-preflight"]
    assert init.main(argv) == 0
    text = "".join(warnings_logged)
    assert "[devices].system" in text
    assert "[devices].mic" not in text
    assert _KEY not in text


def test_no_system_device_without_a_terminal_is_a_config_error_not_a_traceback(
    fake_pyaudio, monkeypatch
):
    """``onoats bot`` prints a ConfigError as one line and stores it in the status."""
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(ConfigError, match="SYSTEM_INPUT_DEVICE"):
        audio_devices.select_dual_input_devices(
            None, None, mic_source="from env", system_source="from env"
        )


def test_one_device_for_both_branches_is_a_config_error(fake_pyaudio):
    with pytest.raises(ConfigError, match="separate devices"):
        audio_devices._ensure_distinct_dual_inputs(0, 0, _FakePortAudio())


def test_onoats_model_ends_through_exit_code_of(monkeypatch):
    """A call left running in its own thread must not hold the process (as for
    ``onoats diarizer``): the command's code reaches ``exit_code_of`` and back."""
    from onoats import _event_loop

    seen: list[int] = []
    real = _event_loop.exit_code_of

    def spy(entrypoint):
        code = real(entrypoint)
        seen.append(code)
        return code

    monkeypatch.setattr(_event_loop, "exit_code_of", spy)
    monkeypatch.setattr(cli, "_run_model", lambda args: 7)
    assert cli._cmd_model(["status"]) == 7
    assert seen == [7]


def test_ctrl_c_in_onoats_model_is_still_130_through_exit_code_of(monkeypatch, capsys):
    def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_model", interrupted)
    assert cli._cmd_model(["download"]) == 130
    assert capsys.readouterr().err.strip() == "onoats model: download stopped"


@pytest.mark.parametrize("name", ["large-v3", "turbo", "Systran/faster-whisper-base"])
def test_a_published_name_is_shown_as_it_is(name):
    assert whisper_model.published_or(name, "other") == name


@pytest.mark.parametrize("name", ["Large-V3", "TURBO", _KEY])
def test_only_the_exact_published_name_is_shown(name):
    """Exactly what the loaders accept: a miscased name falls back to the default
    (MLX) or is refused (CPU), so a message must not say that it names a model."""
    assert whisper_model.published_or(name, "other") == "other"


@pytest.mark.parametrize("name", ["Large-V3", "TURBO"])
def test_ownership_ignores_case_on_purpose(name):
    """The menu and its Swift mirror must not hand a miscased Whisper name to Deepgram."""
    assert stt_model_owner(name) == "whisper"
