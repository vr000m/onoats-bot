"""Small things that review of PRs 77-79 left open.

A device name nobody has, a device pick that cannot be made without a terminal,
the way ``onoats model`` ends, and which Whisper names count as published.
"""

from __future__ import annotations

import importlib
import itertools
import json
import os
import select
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
    for entrypoint in ("onoats.dual", "onoats.__main__"):
        importlib.import_module(entrypoint)  # the first import removes every sink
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
    "negative index": (-1, "(-1) is not the index of a device"),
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
        single = importlib.import_module("onoats.__main__")
        return audio_devices.select_input_device(single._input_device())
    if caller == "init":
        assert init.main([*flags, "--non-interactive", "--no-preflight"]) == 0
        cfg = load_config()
        return cfg.file_device("mic"), cfg.file_device("system")
    dual = importlib.import_module("onoats.dual")
    transport = SimpleNamespace(
        LocalAudioTransport=lambda params: params,
        LocalAudioTransportParams=lambda **params: params["input_device_index"],
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "pipecat.transports.local.audio", transport)
        mic, system, *devices = dual._build_portaudio_transports(load_config())
    assert [mic, system] == devices
    return mic, system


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


class _AllInputs(_FakePortAudio):
    """Every index below the count works, so a value read as the wrong one shows."""

    DEVICES = [
        {"name": name, "maxInputChannels": 1, "maxOutputChannels": 0}
        for name in ("First", "Second", "Loopback", "Default")
    ]
    default_input = 3


# What is typed, and what the warning says; "" if it is a device, None if it is unset.
_NOT_AN_INDEX = "(-1) is not the index of a device"
_NO_MATCH = "matches no input device that works at 16000Hz"
_NEITHER = "is neither a device name nor an index"
_IN_TOML = {
    "0": "",
    '"0"': "",
    "-1": _NOT_AN_INDEX,
    '"-1"': _NOT_AN_INDEX,
    '""': None,
    '"  "': None,
    "true": _NEITHER,
    "false": _NEITHER,
    "0.0": _NEITHER,
    "[]": _NEITHER,
}
_AS_TEXT = {
    "0": "",
    "-1": _NOT_AN_INDEX,
    "": None,
    "  ": None,
    "true": _NO_MATCH,
    "false": _NO_MATCH,
}


def _value_cells():
    for arm in _GOOD:
        for caller, source in (
            ("bot", "env"),
            ("bot", "file"),
            ("init", "env"),
            ("init", "file"),
            ("init", "flag"),
            ("bot-single", "env"),
        ):
            if caller == "bot-single" and arm == "system":
                continue
            for value in _IN_TOML if source == "file" else _AS_TEXT:
                yield caller, arm, source, value


def _write_devices(**devices):
    """config.toml with these ``[devices]``, each given as TOML text."""
    folder = audio_devices._device_state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.toml").write_text(
        "[devices]\n" + "".join(f"{k} = {v}\n" for k, v in devices.items())
    )


@pytest.mark.parametrize(("caller", "arm", "source", "value"), list(_value_cells()))
def test_index_zero_is_a_device_and_a_boolean_a_blank_or_a_negative_index_is_none(
    fake_pyaudio, warnings_logged, monkeypatch, capsys, caller, arm, source, value
):
    """The other branch has the loopback; this one is set nowhere but in ``source``.
    `init` drops a value of the wrong type with a note of its own, not a warning."""
    fake_pyaudio.PyAudio = _AllInputs
    other = "system" if arm == "mic" else "mic"
    in_file = {other: '"Loopback"'}
    flags = []
    if source == "flag":
        flags = [f"--{arm}", value]
        label = f"--{arm}"
    elif source == "env":
        label = "INPUT_DEVICE" if caller == "bot-single" else f"{arm}_INPUT_DEVICE"
        label = label.upper()
        monkeypatch.setenv(label, value)
    else:
        in_file[arm] = value
        label = f"[devices].{arm}"
    _write_devices(**in_file)
    said = (_IN_TOML if source == "file" else _AS_TEXT)[value]

    if caller == "bot-single":
        if said == _NO_MATCH:  # it takes an index only
            with pytest.raises(ConfigError, match="INPUT_DEVICE must be a device ind"):
                _run_picker(caller)
            return
        assert _run_picker(caller) == (0 if said == "" else 3)
    elif caller == "bot" and arm == "system" and said != "":
        with pytest.raises(ConfigError, match="No system loopback input selected"):
            _run_picker(caller)
    else:
        got = dict(zip(_GOOD, _run_picker(caller, flags)))
        if caller == "bot":
            assert got == {arm: 0 if said == "" else 3, other: 2}
        else:
            kept = 0 if value == "0" and source == "file" else "0"
            assert got == {arm: kept if said == "" else None, other: "Loopback"}
            assert type(got[arm]) is type(kept if said == "" else None)
            dropped = said == _NEITHER
            out = capsys.readouterr().out
            assert (f"note: [devices].{arm} {_DROPPED}" in out) is dropped
            unusable = bool(said) and not dropped
            assert (f"note: [devices].{arm} is left unset." in out) is unusable
            said = said if unusable else None
    warned = [line.split(" - ", 1)[1].strip() for line in warnings_logged]
    assert warned == ([f"{label} {said}, so it is not used"] if said else [])


_DROPPED = "is neither a device name nor an index, so it is not carried into"
_NOT_NOW = "note: it is written to [devices].{} all the same."


@pytest.fixture
def at_a_terminal(monkeypatch):
    """What the person types, by the start of the prompt; Enter for the rest."""
    answers: dict[str, list[str]] = {}
    asked: list[str] = []

    def answer(prompt=""):
        asked.append(prompt)
        typed = next((a for start, a in answers.items() if start in prompt), [])
        return typed.pop(0) if typed else ""

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", answer)
    return SimpleNamespace(answers=answers, asked=asked)


@pytest.mark.parametrize("arm", _GOOD)
@pytest.mark.parametrize("value", [*_IN_TOML, '"Gone"'])
def test_guided_init_offers_the_saved_device_and_enter_keeps_it(
    fake_pyaudio, at_a_terminal, warnings_logged, capsys, arm, value
):
    """What names no device is dropped with a note. What cannot be used now is kept,
    with a warning: it may only be unplugged."""
    fake_pyaudio.PyAudio = _AllInputs
    _write_devices(**{arm: value})
    assert init.main(["--no-preflight"]) == 0
    said = {**_IN_TOML, '"Gone"': _NO_MATCH}[value]
    label = f"[devices].{arm}"
    # An index is written as its device's name.
    raw = {"-1": -1, '"-1"': "-1", '"Gone"': "Gone"}.get(value)
    assert load_config().file_device(arm) == ("First" if said == "" else raw)
    prompts = dict(zip(_GOOD, at_a_terminal.asked))
    shown = None if said in (None, _NEITHER) else value.strip('"')
    ending = f"(index or name) [{shown}]: " if shown else "(index or name): "
    assert prompts[arm].endswith(ending)
    out = capsys.readouterr().out
    assert (f"note: [devices].{arm} {_DROPPED}" in out) is (said == _NEITHER)
    assert (_NOT_NOW.format(arm) in out) is (raw is not None)
    warned = [line.split(" - ", 1)[1].strip() for line in warnings_logged]
    assert warned == ([f"{label} {said}, so it is not used"] if raw is not None else [])


@pytest.mark.parametrize(
    ("typed", "written", "refused"),
    [
        (["0", "0", "FIRST", "fir", "2"], ("First", "Loopback"), 3),
        (["first", "0", ""], ("first", None), 1),
        (["9", "0"], (None, "First"), 0),
        (["Gone", "Gone", "2"], ("Gone", "Loopback"), 1),
        (["Gone", "Gone too"], ("Gone", "Gone too"), 0),
    ],
)
def test_guided_init_asks_until_the_two_devices_differ(
    fake_pyaudio, at_a_terminal, warnings_logged, capsys, typed, written, refused
):
    fake_pyaudio.PyAudio = _AllInputs
    at_a_terminal.answers["device"] = list(typed)
    assert init.main(["--no-preflight"]) == 0
    cfg = load_config()
    assert (cfg.file_device("mic"), cfg.file_device("system")) == written
    out = capsys.readouterr().out
    assert out.count("resolved to the same device") == refused
    assert ("invalid index 9, keeping none" in out) is (typed[0] == "9")
    # One that cannot be used is reported each time, and never by the name typed.
    assert len(warnings_logged) == sum(name.startswith("Gone") for name in typed)
    assert "Gone" not in "".join(warnings_logged)


def test_guided_init_writes_the_index_of_a_device_whose_name_cannot_stand_for_it(
    fake_pyaudio, at_a_terminal, monkeypatch
):
    """A blank name reads as unset, and a number as another device's index."""
    names = [{**_AllInputs.DEVICES[0], "name": name} for name in ("", "3", "C", "D")]
    monkeypatch.setattr(_AllInputs, "DEVICES", names)
    fake_pyaudio.PyAudio = _AllInputs
    at_a_terminal.answers["device"] = ["0", "1"]
    assert init.main(["--no-preflight"]) == 0
    cfg = load_config()
    assert (cfg.file_device("mic"), cfg.file_device("system")) == (0, 1)
    assert _run_picker("bot") == (0, 1)


def _named(monkeypatch, fake_pyaudio, *names):
    devices = [{**_AllInputs.DEVICES[0], "name": name} for name in names]
    monkeypatch.setattr(_AllInputs, "DEVICES", devices)
    fake_pyaudio.PyAudio = _AllInputs


@pytest.mark.parametrize("saved_by", ["init", "init, Enter", "bot"])
@pytest.mark.parametrize(
    ("names", "mic", "form"),
    [
        # The first one is what the name finds, also when the numbers move.
        (("USB", "usb", "Loopback", "D"), 0, "USB"),
        (("USB", "usb", "Loopback", "D"), 1, 1),
        # Exactly this name goes before a longer one that holds it.
        (("USB Pro", "USB", "Loopback", "D"), 1, "USB"),
        # Read back without its spaces, it is the other one's exact name.
        (("USB", " USB ", "Loopback", "D"), 1, 1),
        (("A", "0", "Loopback", "D"), 1, 1),
        (("A", "", "Loopback", "D"), 1, 1),
        (("A", "B", "Loopback", "D"), 1, "B"),
    ],
)
def test_the_device_that_was_chosen_is_the_one_used_next_time_or_none_is(
    fake_pyaudio, at_a_terminal, monkeypatch, capsys, saved_by, names, mic, form
):
    """`bot` remembers no number: it can be another microphone's by then."""
    _named(monkeypatch, fake_pyaudio, *names)
    by_number = isinstance(form, int)
    if saved_by == "bot":
        audio_devices._device_state_dir().mkdir(parents=True, exist_ok=True)
        audio_devices._last_dual_device_file().write_text("D\nLoopback\n")
        at_a_terminal.answers.update({"microphone": [str(mic)], "system input": ["2"]})
        assert _run_picker("bot") == (mic, 2)
        lines = audio_devices._last_dual_device_file().read_text()
        assert lines == ("" if by_number else f"{form}\nLoopback\n")
        if by_number:
            return
    else:
        entered = saved_by == "init, Enter"
        _write_devices(**({"mic": mic} if entered else {}))
        at_a_terminal.answers.update(
            {"Me (": [] if entered else [str(mic)], "Them (": ["2"]}
        )
        assert init.main(["--no-preflight"]) == 0
        assert load_config().file_device("mic") == form
        assert ("so its number is saved" in capsys.readouterr().out) is by_number
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert _run_picker("bot") == (mic, 2)


# Device 3 does not take the pipeline's rate, so nothing can choose it by name.
@pytest.mark.parametrize("caller", ["init", "bot"])
@pytest.mark.parametrize(
    ("names", "typed"),
    [
        (("USB", "B", "Loopback", "USB"), "0"),
        (("USB  Mic", "B", "Loopback", "USB Mic Pro"), "USB Mic"),
    ],
)
def test_an_input_that_cannot_be_recorded_changes_nothing(
    fake_pyaudio, at_a_terminal, monkeypatch, capsys, caller, names, typed
):
    _with_names(monkeypatch, *names)
    _write_devices(**({"mic": json.dumps(names[0])} if caller == "init" else {}))
    if caller == "init":
        at_a_terminal.answers.update({"Me (": [typed], "Them (": ["2"]})
        assert init.main(["--no-preflight"]) == 0
        assert load_config().file_device("mic") == names[0]
        assert "[3]" not in capsys.readouterr().out
    else:
        at_a_terminal.answers.update({"microphone": ["0"], "system input": ["2"]})
        assert _run_picker("bot") == (0, 2)
        lines = audio_devices._last_dual_device_file().read_text()
        assert lines == f"{names[0]}\nLoopback\n"


def test_guided_init_says_that_it_saved_a_number_only_if_it_did(
    fake_pyaudio, at_a_terminal, monkeypatch, capsys
):
    _named(monkeypatch, fake_pyaudio, "USB", "USB", "Loopback")
    at_a_terminal.answers["device"] = ["1", "1", "2"]
    assert init.main(["--no-preflight"]) == 0
    assert capsys.readouterr().out.count("so its number is saved") == 1


@pytest.mark.parametrize("later", [("New", "First", "Loopback"), ("Loopback",)])
def test_guided_init_saves_the_device_it_listed_when_the_list_changes_meanwhile(
    fake_pyaudio, at_a_terminal, monkeypatch, later
):
    _named(monkeypatch, fake_pyaudio, "First", "Second", "Loopback")
    listed = init._enumerate_inputs()

    def list_then_change():
        _named(monkeypatch, fake_pyaudio, *later)
        return listed

    monkeypatch.setattr(init, "_enumerate_inputs", list_then_change)
    at_a_terminal.answers.update({"Me (": ["0"], "Them (": ["2"]})
    assert init.main(["--no-preflight"]) == 0
    cfg = load_config()
    assert (cfg.file_device("mic"), cfg.file_device("system")) == ("First", "Loopback")


@pytest.mark.parametrize(
    ("names", "typed", "index"),
    [
        (("USB  Mic", "USB Mic", "Loopback", "D"), "usb mic", 1),
        (("USB  Mic", "USB Mic", "Loopback", "D"), "USB Mic", 1),
        (("USB  Mic", "USB Mic", "Loopback", "D"), "", 0),
        # The lookup finds a name that holds the text, too.
        (("USB  Mic", "USB Mic Pro", "Loopback", "D"), "USB Mic", 1),
        # Nothing else has this name, so it is the one that was offered.
        (("USB  Mic", "B", "Loopback", "D"), "USB Mic", 0),
    ],
)
def test_a_typed_name_is_the_offered_device_only_if_no_other_device_has_it(
    fake_pyaudio, at_a_terminal, monkeypatch, names, typed, index
):
    _named(monkeypatch, fake_pyaudio, *names)
    _write_devices(mic='"USB  Mic"')
    at_a_terminal.answers.update({"Me (": [typed], "Them (": ["2"]})
    assert init.main(["--no-preflight"]) == 0
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert _run_picker("bot") == (index, 2)


@pytest.mark.parametrize("arm", _GOOD)
@pytest.mark.parametrize("chosen", ["flag", "typed", "Enter", "not here"])
@pytest.mark.parametrize("env", ["Default", "Gone", "  ", None])
def test_init_says_when_the_environment_goes_before_a_device_chosen_here(
    fake_pyaudio, at_a_terminal, warnings_logged, monkeypatch, capsys, arm, chosen, env
):
    """A warning about the offered device names the variable that gave it."""
    fake_pyaudio.PyAudio = _AllInputs
    name = f"{arm.upper()}_INPUT_DEVICE"
    if env is not None:
        monkeypatch.setenv(name, env)
    label = {"mic": "Me (", "system": "Them ("}[arm]
    at_a_terminal.answers[label] = ["Second"] if chosen == "typed" else []
    flags = [f"--{arm}", "Second"] if chosen == "flag" else []
    scripted = ["--non-interactive"] if chosen in ("flag", "not here") else []
    assert init.main([*flags, *scripted, "--no-preflight"]) == 0
    note = f"note: {name} is set, so `onoats bot` reads it before [devices].{arm}"
    is_set = env in ("Default", "Gone")
    out = capsys.readouterr().out
    assert (note in out) is (is_set and chosen != "not here")
    assert "_INPUT_DEVICE is set" not in out.replace(note, "")
    warned = [line.split(" - ", 1)[1].strip() for line in warnings_logged]
    offered = env == "Gone" and chosen in ("Enter", "not here")
    assert warned == ([f"{name} {_NO_MATCH}, so it is not used"] if offered else [])


@pytest.mark.parametrize(
    "in_file", [{}, {"mic": '"Old"'}, {"mic": '"A"', "system": '"A"'}]
)
def test_guided_init_with_no_input_device_follows_the_rules_without_pyaudio(
    fake_pyaudio, at_a_terminal, monkeypatch, capsys, in_file
):
    """It keeps the file's devices, never one that only the environment gives."""
    monkeypatch.setattr(_AllInputs, "DEVICES", [])
    fake_pyaudio.PyAudio = _AllInputs
    monkeypatch.setenv("MIC_INPUT_DEVICE", "Env mic")
    monkeypatch.setenv("SYSTEM_INPUT_DEVICE", "Env mic")
    _write_devices(**in_file)
    assert init.main(["--no-preflight"]) == 0
    out = capsys.readouterr().out
    assert "note: no input device was found" in out
    saved = {arm: name.strip('"') for arm, name in in_file.items()}
    equal = len(saved) == 2
    want = (saved.get("mic"), saved.get("system"))
    cfg = load_config()
    got = (cfg.file_device("mic"), cfg.file_device("system"))
    assert got == ((want[0], None) if equal else want)
    assert ("so Them is left unset" in out) is equal
    assert "_INPUT_DEVICE is set" not in out
    assert not [p for p in at_a_terminal.asked if "device (index" in p]


# Every way to name device 0, and device 2. As text, 0 and "0" are the same.
_FIRST = [0, "0", "First", "first", "Fir"]
_OTHER = [2, "2", "Loopback", "loop"]
_PAIR_SOURCES = {
    "bot": ("env", "file"),
    "init": ("flag", "env", "file"),
    "guided init": ("env", "file"),
    "init without PyAudio": ("flag", "file"),
}


@pytest.mark.parametrize(
    ("caller", "mic_source", "system_source"),
    [
        (caller, *pair)
        for caller, sources in _PAIR_SOURCES.items()
        for pair in itertools.product(sources, repeat=2)
    ],
)
def test_one_device_for_both_branches_is_found_however_it_is_named(
    fake_pyaudio, monkeypatch, capsys, request, caller, mic_source, system_source
):
    """By the device, not by the text. Without PyAudio only equal text is the same.
    What init accepts, `bot` must accept."""
    fake_pyaudio.PyAudio = _AllInputs
    checked = caller != "init without PyAudio"
    monkeypatch.setattr(audio_devices, "portaudio_available", lambda: checked)
    if caller == "guided init":
        request.getfixturevalue("at_a_terminal")
    path = audio_devices._device_state_dir() / "config.toml"
    sources = {"mic": mic_source, "system": system_source}
    label = {
        "flag": "--{}",
        "env": "{}_INPUT_DEVICE",
        "file": "[devices].{}",
    }
    named = [
        label[s].format(arm.upper() if s == "env" else arm)
        for arm, s in sources.items()
    ]
    for mic, system in itertools.product(_FIRST, [*_FIRST, *_OTHER]):
        cell = (mic, system)
        given = {"mic": mic, "system": system}
        flags, in_file = [], {}
        for arm, source in sources.items():
            if source == "file":
                in_file[arm] = repr(given[arm])
                continue
            given[arm] = str(given[arm])  # a flag and the environment give text
            if source == "flag":
                flags += [f"--{arm}", given[arm]]
            else:
                monkeypatch.setenv(f"{arm.upper()}_INPUT_DEVICE", given[arm])
        _write_devices(**in_file)
        before = path.read_text()
        same = system in _FIRST
        if not checked:
            same = isinstance(given["mic"], str) and given["mic"] == given["system"]

        if caller == "bot":
            if same:
                with pytest.raises(ConfigError, match=r"same input device \[0\] First"):
                    _run_picker("bot")
            else:
                assert _run_picker("bot") == (0, 2), cell
            continue
        scripted = [] if caller == "guided init" else ["--non-interactive"]
        rc = init.main([*flags, *scripted, "--no-preflight"])
        said = capsys.readouterr()
        text = f"{named[0]} and {named[1]} are the same device ({given['mic']})"
        if same and caller != "guided init" and (checked or flags):
            assert (rc, said.err) == (1, f"Error: {text}.\n"), cell
            assert path.read_text() == before, cell
            continue
        assert (rc, said.err) == (0, ""), cell
        cfg = load_config()
        got = {arm: cfg.file_device(arm) for arm in given}
        if caller == "guided init":
            assert ("resolved to the same device" in said.out) is same, cell
            names = {"0": "First", "2": "Loopback"}
            given = {arm: names.get(str(v), v) for arm, v in given.items()}
        else:
            assert (f"note: {text}, so Them is left unset." in said.out) is same, cell
        want = {**given, "system": None} if same else given
        assert got == want, cell
        assert [type(v) for v in got.values()] == [type(v) for v in want.values()], cell
        if checked and not same:
            with monkeypatch.context() as patch:
                for arm in given:
                    patch.delenv(f"{arm.upper()}_INPUT_DEVICE", raising=False)
                assert _run_picker("bot") == (0, 2), cell


@pytest.mark.parametrize("arm", _GOOD)
@pytest.mark.parametrize("value", [*_IN_TOML, '"Slow\\n\\tMic"'])
def test_onoats_status_shows_a_configured_device_and_where_it_came_from(
    fake_pyaudio, monkeypatch, tmp_path, capsys, arm, value
):
    from onoats import cli

    for name in ("AUDIO_SOURCE", "ONOATS_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    _write_devices(**{arm: value})
    assert cli.main(["status", "--data-dir", str(tmp_path / "data")]) in (0, 1)
    unset = "<system default>" if arm == "mic" else "<not configured>"
    said = _IN_TOML.get(value, "")
    if said is None:
        shown = f"{unset} (default)"
    elif said == _NEITHER:
        shown = "<not used: neither a device name nor an index> (from config)"
    else:
        shown = value.strip('"').replace("\\n\\t", " ") + " (from config)"
    lines = capsys.readouterr().out.splitlines()
    assert f"  configured {arm} (PortAudio): {shown}" in lines


_TWO_LINES = "Slow\n\tMic\x1b"


def _with_names(monkeypatch, *names):
    """The devices of the list, with the last ones renamed."""
    devices = [dict(device) for device in _FakePortAudio.DEVICES]
    for device, name in zip(devices[-len(names) :], names):
        device["name"] = name
    monkeypatch.setattr(_FakePortAudio, "DEVICES", devices)
    monkeypatch.setattr(
        _FakePortAudio,
        "is_format_supported",
        lambda self, rate, *, input_device, **kwargs: (
            input_device != 3 or (_ for _ in ()).throw(ValueError("rate"))
        ),
    )


@pytest.mark.parametrize("caller", ["bot", "bot-single"])
def test_an_error_shows_a_device_name_with_a_newline_on_one_line(
    fake_pyaudio, monkeypatch, caller
):
    _with_names(monkeypatch, _TWO_LINES)
    monkeypatch.setattr(_FakePortAudio, "default_input", 3)
    monkeypatch.setenv("SYSTEM_INPUT_DEVICE", "Loopback")
    with pytest.raises(ConfigError) as info:
        _run_picker(caller)
    assert "device [3] Slow Mic does not support" in str(info.value)


def test_one_device_for_both_branches_shows_its_name_on_one_line(
    fake_pyaudio, monkeypatch
):
    _with_names(monkeypatch, _TWO_LINES)
    with pytest.raises(ConfigError) as info:
        audio_devices._ensure_distinct_dual_inputs(3, 3, _FakePortAudio())
    assert "[3] Slow Mic. Choose" in str(info.value)


@pytest.mark.parametrize(
    ("names", "query", "said"),
    [
        # Of the last three devices, 1 takes no input and 3 has the wrong rate.
        ((_TWO_LINES, "A", "B"), 1, "S ([1] Slow Mic) has no input channels"),
        (("A", "B", _TWO_LINES), 3, "S ([3] Slow Mic) does not support 16000Hz"),
        (("A", "B", _TWO_LINES), _TWO_LINES, "S (Slow Mic) matches no input device"),
        (
            (_TWO_LINES, "A", _TWO_LINES + " 2", "B"),
            "Slow\n",
            "Device query 'Slow' matched multiple devices for input selection: "
            "Slow Mic, Slow Mic 2. Using [0].",
        ),
    ],
)
def test_a_warning_shows_a_device_name_with_a_newline_on_one_line(
    fake_pyaudio, warnings_logged, monkeypatch, names, query, said
):
    _with_names(monkeypatch, *names)
    audio_devices.validate_audio_device(query, "S", show_name=True)
    (warning,) = warnings_logged
    text = warning.split(" - ", 1)[1]
    assert text.startswith(said) and text.count("\n") == 1


@pytest.mark.parametrize("caller", ["bot", "bot-single", "init", "devices"])
def test_a_list_shows_a_device_name_with_a_newline_on_one_line(
    fake_pyaudio, at_a_terminal, monkeypatch, capsys, caller
):
    """Each device is one line. What is matched, chosen and saved is the real name."""
    from onoats import cli

    _with_names(monkeypatch, _TWO_LINES, "A", "Loopback", "B")
    _write_devices(mic=json.dumps(_TWO_LINES))
    at_a_terminal.answers.update({"Them": ["2"], "system input": ["2"]})
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    if caller == "init":
        assert init.main(["--no-preflight"]) == 0
        cfg = load_config()
        assert (cfg.file_device("mic"), cfg.file_device("system")) == (
            _TWO_LINES,
            "Loopback",
        )
        assert "device (index or name) [Slow Mic]: " in at_a_terminal.asked[0]
    elif caller == "devices":
        assert cli.main(["devices"]) == 0
    else:
        audio_devices._last_device_file().write_text("0\n")
        assert _run_picker(caller) == ((0, 2) if caller == "bot" else 0)
    out = capsys.readouterr().out
    # The device that a setting gave is not the last used one.
    first = {"bot": "Microphone: [0] Slow Mic (from config)\n"}
    assert first.get(caller, "\n  [0] Slow Mic") in out
    assert ("Last used: IN=[0] Slow Mic\n" in out) is (caller == "bot-single")
    assert "Last microphone" not in out and "Slow\n" not in out


def test_a_flag_gives_a_device_name_with_a_newline_as_it_is(fake_pyaudio, monkeypatch):
    _with_names(monkeypatch, _TWO_LINES, "A", "Loopback", "B")
    assert init.main(["--mic", _TWO_LINES, "--no-preflight"]) == 0
    assert load_config().file_device("mic") == _TWO_LINES


# The last-used files: what they hold, and what is used of it.
@pytest.mark.parametrize(
    ("caller", "saved", "used"),
    [
        ("bot", b"First\nLoopback\n", (0, 2)),
        ("bot", b"Fir\nst\nLoopback\n", None),  # a name with a line break
        ("bot", b"First\nLoop\nback\n", None),
        ("bot", b"First\n", None),
        ("bot", b"\xff\n\xff\n", None),
        ("bot-single", b"1\n", 1),
        ("bot-single", b"1\n2\n", 1),  # an older version added an output device
        ("bot-single", b"First\n", 3),
        ("bot-single", b"\xff\n", 3),
        ("bot-single", b"", 3),
    ],
)
def test_a_last_used_file_gives_its_devices_or_none(
    fake_pyaudio, warnings_logged, caller, saved, used
):
    fake_pyaudio.PyAudio = _AllInputs
    audio_devices._device_state_dir().mkdir(exist_ok=True)
    dual = audio_devices._last_dual_device_file()
    single = audio_devices._last_device_file()
    (dual if caller == "bot" else single).write_bytes(saved)
    if used is None:
        with pytest.raises(ConfigError, match="No system loopback input selected"):
            _run_picker(caller)
    else:
        assert _run_picker(caller) == used
        kept = dual.read_text() if caller == "bot" else single.read_text()
        assert kept == ("First\nLoopback\n" if caller == "bot" else f"{used}\n")
    assert warnings_logged == []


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
        assert select.select([process.stdout], [], [], 60)[0], "it did not start"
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
