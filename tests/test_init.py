"""Guided + non-interactive `onoats init`."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import stat
import tomllib

import pytest

from onoats import config as _onoats_config

from onoats import init as init_mod


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("KODA_DATA_DIR", raising=False)
    for var in (
        "ONOATS_SPEAKER_ME",
        "ONOATS_SPEAKER_THEM",
        "ONOATS_CATEGORIES",
        "STT_SERVICE",
        "STT_MODEL",
        "DEEPGRAM_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    # The devices are faked here, so whether this machine has PyAudio does not matter.
    monkeypatch.setattr("onoats.config.audio_devices.portaudio_available", lambda: True)
    return tmp_path


def _load_toml(path):
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _patch_inputs(monkeypatch, answers):
    """Feed a queue of answers to input(); raise if exhausted."""
    it = iter(answers)

    def fake_input(prompt=""):
        try:
            return next(it)
        except StopIteration:  # pragma: no cover - test bug guard
            raise AssertionError(f"unexpected extra prompt: {prompt!r}")

    monkeypatch.setattr("builtins.input", fake_input)


def _force_tty(monkeypatch, value=True):
    monkeypatch.setattr("sys.stdin.isatty", lambda: value)


def _patch_devices(monkeypatch, inputs):
    monkeypatch.setattr(init_mod, "_enumerate_inputs", lambda: inputs)


# ---------------------------------------------------------------------------
# Non-interactive
# ---------------------------------------------------------------------------


def test_non_interactive_writes_valid_config(_isolate_env, monkeypatch):
    # No prompts must fire.
    monkeypatch.setattr(
        "builtins.input",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("blocked on input")),
    )
    rc = init_mod.main(
        [
            "--categories",
            "work,personal",
            "--me-name",
            "Varun",
            "--stt",
            "deepgram",
            "--deepgram-key",
            "x" * 40,
            "--no-preflight",
        ]
    )
    assert rc == 0

    from onoats.config import config_toml_path, secrets_env_path

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["service"] == "deepgram"
    assert cfg["speakers"]["me"] == "Varun"
    assert set(cfg["categories"]["set"]) == {"work", "personal", "uncategorized"}

    # secrets.env written 0600 with the key
    spath = secrets_env_path()
    assert spath.exists()
    mode = stat.S_IMODE(spath.stat().st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"
    assert "DEEPGRAM_API_KEY" in spath.read_text()

    # dictionary seeded
    from onoats._vendor.dictionary import resolve_dictionary_path

    assert resolve_dictionary_path().exists()


def test_non_interactive_no_tty_does_not_block(_isolate_env, monkeypatch):
    """A non-TTY stdin with no flags must still write a default config."""
    _force_tty(monkeypatch, value=False)
    monkeypatch.setattr(
        "builtins.input",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("blocked on input")),
    )
    rc = init_mod.main(["--no-preflight"])
    assert rc == 0
    from onoats.config import config_toml_path

    cfg = _load_toml(config_toml_path())
    # default STT backend + default category
    assert cfg["stt"]["service"] == "whisper"
    assert cfg["categories"]["set"] == ["uncategorized"]


def test_non_interactive_rejects_same_device(_isolate_env, monkeypatch):
    # validate_audio_device returns a truthy index → name resolves to itself
    monkeypatch.setattr(
        "onoats.config.audio_devices.validate_audio_device",
        lambda q, label, need_input=False: 0,
    )
    rc = init_mod.main(
        ["--mic", "Same Device", "--system", "Same Device", "--no-preflight"]
    )
    assert rc == 1


def test_idempotent_rerun_preserves_values(_isolate_env, monkeypatch):
    assert (
        init_mod.main(["--categories", "work", "--me-name", "Ann", "--no-preflight"])
        == 0
    )
    # Simulate a hand-edited (or wizard-written) language, then re-run with no
    # flags (non-TTY) — must keep the prior categories + me-name + language.
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            '[stt]\nservice = "', '[stt]\nlanguage = "auto"\nservice = "'
        )
    )
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert "work" in cfg["categories"]["set"]
    assert cfg["speakers"]["me"] == "Ann"
    assert cfg["stt"]["language"] == "auto"


def test_rerun_preserves_launchd_label_and_app_section(_isolate_env, monkeypatch):
    """Round-2 finding 12: `onoats init` regenerates config.toml from only the
    field set it prompts for, so a re-run silently DROPPED a hand-configured
    `[stt].launchd_label` and the whole `[app]` section — disabling STT
    self-healing and launch-at-login on a routine rerun."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "[stt]\n",
            '[stt]\nlaunchd_label = "pipecat.stt-server.nemotron"\n',
        )
        + "\n[app]\nlaunch_at_login = true\n"
    )

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["launchd_label"] == "pipecat.stt-server.nemotron"
    assert cfg["app"]["launch_at_login"] is True


def test_rerun_preserves_ws_host_and_port(_isolate_env, monkeypatch):
    """`onoats init` only prompts for `ws_socket`, so a re-run used to drop a
    hand-set loopback TCP endpoint (`ws_host` + `ws_port`) and silently fall
    back to the built-in default."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "[stt]\n", '[stt]\nws_host = "127.0.0.1"\nws_port = 9865\n'
        )
    )

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["ws_host"] == "127.0.0.1"
    assert cfg["stt"]["ws_port"] == 9865


def test_rerun_warns_when_ws_socket_outranks_ws_host_port(
    _isolate_env, monkeypatch, capsys
):
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "[stt]\n",
            '[stt]\nws_socket = "/tmp/old.sock"\nws_host = "127.0.0.1"\nws_port = 9865\n',
        )
    )

    _force_tty(monkeypatch, value=False)
    capsys.readouterr()
    assert init_mod.main(["--no-preflight"]) == 0

    assert "ws_socket is set alongside ws_host/ws_port" in capsys.readouterr().out
    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["ws_socket"] == "/tmp/old.sock"  # warned, not rewritten


@pytest.mark.parametrize(
    "stt_lines",
    [
        'ws_host = "127.0.0.1"\n',  # lone host
        "ws_port = 9865\n",  # lone port
        'ws_host = "127.0.0.1"\nws_port = 0\n',  # out of range
        'ws_host = "127.0.0.1"\nws_port = true\n',  # bool is not a port
        'ws_host = ""\nws_port = 9865\n',  # blank host
        'ws_host = "127.0.0.1"\nws_port = "\u00b2"\n',  # isdigit() but not int()able
    ],
)
def test_rerun_drops_an_invalid_ws_endpoint(
    _isolate_env, monkeypatch, capsys, stt_lines
):
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text().replace("[stt]\n", "[stt]\n" + stt_lines))

    capsys.readouterr()  # drain the first run's output
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0
    assert "ignoring invalid [stt].ws_host/ws_port" in capsys.readouterr().out

    cfg = _load_toml(config_toml_path())
    assert "ws_host" not in cfg["stt"] and "ws_port" not in cfg["stt"]


def test_preflight_probes_the_configured_ws_host_and_port(monkeypatch):
    """`_run_preflight` must hand a config.toml loopback endpoint to the resolver,
    not fall through to the built-in default."""
    from onoats import runtime

    for var in ("STT_WS_URI", "STT_WS_SOCKET", "STT_WS_HOST", "STT_WS_PORT"):
        monkeypatch.delenv(var, raising=False)
    seen = {}

    async def fake_probe(kwargs, target, **_):
        seen["kwargs"] = kwargs
        seen["target"] = target

    monkeypatch.setattr(runtime, "_preflight_stt_ws", fake_probe)
    init_mod._run_preflight(
        {"service": "websocket", "ws_host": "127.0.0.1", "ws_port": 9865}, {}
    )
    assert (seen["kwargs"]["host"], seen["kwargs"]["port"]) == ("127.0.0.1", 9865)
    assert seen["target"] == "127.0.0.1:9865"


@pytest.mark.parametrize("where", ["env", "file"])
def test_init_does_not_show_an_unknown_service(monkeypatch, capsys, where):
    """It can be a pasted key. The file keeps what it has."""
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    file = "hf_planted" if where == "file" else "whisper"
    path.write_text(f'[stt]\nservice = "{file}"\n')
    if where == "env":
        monkeypatch.setenv("STT_SERVICE", "hf_planted")
    argv = ["--non-interactive", "--no-preflight", "--stt-model", "m"]
    assert init_mod.main(argv) == 0
    out, err = capsys.readouterr()
    assert "ignoring --stt-model: the configured STT service is unknown." in out
    assert f"STT backend: {'unknown' if where == 'file' else 'whisper'}\n" in out
    assert "planted" not in out + err
    assert _load_toml(path)["stt"]["service"] == file


def test_preflight_reports_a_port_that_is_no_number_without_it(monkeypatch, capsys):
    """It does not abort `onoats init`. The value can be a pasted key."""
    import onoats.init as init_mod

    for var in ("STT_WS_URI", "STT_WS_SOCKET", "STT_WS_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STT_WS_PORT", "hf_SECRET")
    init_mod._run_preflight({"service": "websocket"}, {})
    out, err = capsys.readouterr()
    assert "STT_WS_PORT or [stt].ws_port must be a number" in err
    assert "SECRET" not in out + err


def test_rerun_preserves_a_quoted_launch_at_login_value(_isolate_env, monkeypatch):
    """Round-3 finding 7 (superseded by the deep-review verbatim-preservation
    fix): a `launch_at_login = "false"` (a spelling `ConfigStore.readValue`
    accepts, since it strips surrounding quotes, and which `tomllib` hands
    back as a string) must survive a rerun rather than being dropped —
    silently RE-ENABLING a login item the user had explicitly disabled, since
    absent means "take no action" and leaves an existing registration alone.
    `[app]` is now round-tripped as the original source text verbatim (see
    `_extract_raw_section`), so the quoted spelling is preserved exactly
    rather than normalized to a bare boolean — Python never reads this
    section at runtime, so there is nothing to normalize it FOR.
    """
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text() + '\n[app]\nlaunch_at_login = "false"\n')

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    # Preserved verbatim, quotes and all — still present, still resolves to
    # the same (Swift-side) meaning of FALSE either way.
    assert cfg["app"]["launch_at_login"] == "false"


def test_rerun_preserves_the_app_section_byte_for_byte(_isolate_env, monkeypatch):
    """Deep-review finding: Python re-rendering `[app]` from the parsed dict
    had to model `ConfigStore.readValue`'s (the Swift reader) exact quote-
    and whitespace-trimming semantics — an unversioned, undocumented
    contract shared between two independent parsers with no shared schema
    or cross-language test. `[app]` is now round-tripped as the literal
    source text (`_extract_raw_section`), so it survives a rerun byte for
    byte, INCLUDING a key Python's renderer has never heard of — proving
    the fix no longer needs to know anything about Swift's parsing rules at
    all."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    app_block = '[app]\nlaunch_at_login = "false"\nsome_future_swift_only_key = 42\n'
    path.write_text(path.read_text() + "\n" + app_block)

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    raw = path.read_text()
    assert app_block.strip() in raw

    cfg = _load_toml(config_toml_path())
    assert cfg["app"]["launch_at_login"] == "false"
    assert cfg["app"]["some_future_swift_only_key"] == 42


@pytest.mark.parametrize(
    "value", ['"""\n[oops]\n"""', "[\n[1, 2],\n[3]\n]", '[\n["a"]\n]  # note']
)
@pytest.mark.parametrize(
    "after",
    ["", "[stt]", "[stt.deepgram] # note", "[ stt . deepgram ]", '["stt"]', "[[x]]"],
)
def test_extract_raw_section_ends_at_the_next_real_header(value, after):
    """A line inside a multi-line value is not a header, and a header is one
    however it is spelled: a table copied by mistake would be defined twice."""
    block = f"[app] # mine\nlaunch_at_login = true\nweird = {value}"
    text = f"{block}\n\n{after}\n" + ('model = "m"\n' if after else "")
    assert init_mod._extract_raw_section(text, "app") == block


def test_extract_raw_section_of_a_broken_section_is_absent():
    assert init_mod._extract_raw_section("[app]\nx = \n[stt]\ny = 1\n", "app") is None


def test_extract_raw_section_accepts_a_normal_single_line_section():
    text = '[app]\nlaunch_at_login = "false"\nsome_future_swift_only_key = 42\n'
    assert init_mod._extract_raw_section(text, "app") == text.rstrip("\n")


def test_rerun_preserves_an_unrecognized_launch_at_login_value(
    _isolate_env, monkeypatch
):
    """Same root cause as above: an unrecognized spelling (Python-style
    `True`) is treated as absent by the Swift reader, but deleting the user's
    line is strictly worse than round-tripping it — the value is preserved
    verbatim so a typo is still visible and fixable in the file."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text() + '\n[app]\nlaunch_at_login = "True"\n')

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["app"]["launch_at_login"] == "True"


def test_rerun_keeps_a_whitespace_padded_launch_at_login_inert(
    _isolate_env, monkeypatch
):
    """Round-4 finding 2: a quoted, whitespace-padded value like
    `launch_at_login = " false "` reads back on the Swift side as the
    literal string " false " (`ConfigStore.readValue` trims OUTSIDE a quoted
    value but preserves whitespace INSIDE one) — which its exact "true"/
    "false" check treats as unrecognized, i.e. absent/inert, same as any
    other typo. The carry-over used to `.strip()` before comparing, so it
    normalized this to bare `false` on rerun — a spelling the Swift side
    DOES recognize, turning a previously-inert value into a real unregister
    on next app launch. It must round-trip verbatim (still inert) instead.
    """
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text() + '\n[app]\nlaunch_at_login = " false "\n')

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    # Preserved verbatim (still the padded string, not normalized to the
    # bare boolean `false`) — exactly as inert on the Swift side as before.
    assert cfg["app"]["launch_at_login"] == " false "


def test_rerun_escapes_a_control_character_in_launch_at_login(
    _isolate_env, monkeypatch
):
    """Round-4 finding 3: an existing `[app].launch_at_login` string that
    contains a raw control character (as `tomllib` hands back for a TOML
    string that itself used a `\\n` escape) must be re-escaped, not emitted
    literally — `_toml_escape` previously only escaped backslash and quote,
    so a raw newline broke out of its own quoted string, producing a
    config.toml that `tomllib` then refuses to parse on the next load."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    # A TOML basic string containing an escaped newline — tomllib hands
    # this back to Python as the two-character... actually one-character
    # (U+000A) real newline, not the two-character sequence "\n".
    path.write_text(path.read_text() + '\n[app]\nlaunch_at_login = "bad\\nvalue"\n')

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    # The regenerated file must still be valid TOML (this alone would raise
    # tomllib.TOMLDecodeError before the fix, since a raw newline inside a
    # basic string is a syntax error).
    cfg = _load_toml(config_toml_path())
    assert cfg["app"]["launch_at_login"] == "bad\nvalue"
    # And the raw file must not contain a literal, unescaped newline inside
    # the quoted value.
    raw = path.read_text()
    line = next(ln for ln in raw.splitlines() if ln.startswith("launch_at_login"))
    assert "\\n" in line


def test_rerun_escapes_a_del_character_in_launch_at_login(_isolate_env, monkeypatch):
    """Round-5 finding 1: TOML's basic-string grammar forbids U+007F (DEL)
    literal, in addition to the U+0000-U+001F range — `_toml_escape`'s final
    escape condition only checked `ord(c) < 0x20`, so a stored value
    containing a DEL byte (e.g. `tomllib`'s decode of a source string that
    itself used a `\\u007f` escape) round-tripped straight through unescaped,
    producing a `config.toml` that is itself invalid TOML on the next
    `tomllib` parse."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text() + '\n[app]\nlaunch_at_login = "bad\\u007fvalue"\n')

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    # The regenerated file must still be valid TOML (this alone would raise
    # tomllib.TOMLDecodeError before the fix, since a raw DEL byte inside a
    # basic string is forbidden).
    cfg = _load_toml(config_toml_path())
    assert cfg["app"]["launch_at_login"] == "bad\x7fvalue"
    raw = path.read_text()
    line = next(ln for ln in raw.splitlines() if ln.startswith("launch_at_login"))
    assert "\x7f" not in line
    assert "\\u007f" in line


def test_rerun_carries_a_whitespace_padded_launchd_label(_isolate_env, monkeypatch):
    """Round-5 finding 2: `OnoatsConfig.stt_launchd_label` (the runtime
    reader) strips whitespace before allowlist-validating a label, so a
    stored `" pipecat.stt-server "` resolves and self-heals correctly at
    runtime. The `onoats init` carry-over validated the RAW, unstripped
    string instead — disagreeing with the runtime reader — so it rejected
    and silently DROPPED the same value on every `onoats init` rerun,
    disabling self-healing the user had working."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "[stt]\n",
            '[stt]\nlaunchd_label = " pipecat.stt-server.nemotron "\n',
        )
    )

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["launchd_label"] == "pipecat.stt-server.nemotron"


def test_rerun_drops_a_schema_invalid_launchd_label(_isolate_env, monkeypatch):
    """Round-3 finding 8: the carry-over copied `[stt].launchd_label` into the
    regenerated file WITHOUT running it through `validate_launchd_label`,
    unlike the runtime reader (`OnoatsConfig.stt_launchd_label`), which treats
    a non-conforming value as absent. Such a value is therefore already inert
    at runtime; copying it through unchecked could corrupt the regenerated
    config.toml (a raw newline breaks out of its own line) or crash
    `_toml_escape` (a non-string TOML value)."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    # A label with a shell-ish character the allowlist rejects.
    path.write_text(
        path.read_text().replace("[stt]\n", '[stt]\nlaunchd_label = "bad label;rm"\n')
    )

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert "launchd_label" not in cfg["stt"]


def test_rerun_drops_a_non_string_launchd_label(_isolate_env, monkeypatch):
    """Same fix, the shape that used to raise: `_toml_escape` calls
    `str.replace`, so a TOML integer stored under `launchd_label` crashed
    `onoats init` outright once the round-2 carry-over started copying it."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text().replace("[stt]\n", "[stt]\nlaunchd_label = 42\n"))

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert "launchd_label" not in cfg["stt"]


def test_rerun_carries_an_empty_launchd_label_silently(
    _isolate_env, monkeypatch, capsys
):
    """Round-6 finding 2: an empty/whitespace-only `[stt].launchd_label` is
    "absent", not "malformed" — `OnoatsConfig.stt_launchd_label` (the runtime
    reader) normalizes it via `val or None` *before* calling
    `validate_launchd_label`, so it never warns for this value. The carry-over
    used to call `validate_launchd_label(carried_label.strip())` directly,
    which fails the label regex on `""` and both logs a spurious "malformed"
    warning and prints a misleading note here, on every `onoats init` re-run
    of an install that simply never set a label."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace("[stt]\n", '[stt]\nlaunchd_label = "   "\n')
    )

    _force_tty(monkeypatch, value=False)
    capsys.readouterr()  # drain output from the first run above
    assert init_mod.main(["--no-preflight"]) == 0

    out = capsys.readouterr().out.lower()
    assert "malformed" not in out
    assert "launchd_label" not in out

    cfg = _load_toml(config_toml_path())
    assert "launchd_label" not in cfg["stt"]


def test_rerun_without_the_new_keys_writes_no_empty_app_section(
    _isolate_env, monkeypatch
):
    assert init_mod.main(["--no-preflight"]) == 0
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path_for_test())
    assert "app" not in cfg
    assert "launchd_label" not in cfg["stt"]


def config_toml_path_for_test():
    from onoats.config import config_toml_path

    return config_toml_path()


def test_section_header_name_tolerates_whitespace_variant():
    """Codex finding (round 4): both TOML (`tomllib.loads("[ app ]\\n...")`
    parses fine) and the Swift `ConfigStore` reader trim whitespace inside
    the brackets of a section header (comment in ConfigStore.swift:
    "tolerate hand-edited [ stt ]"). `_section_header_name` must agree,
    matching `[app]` and `[ app ]` (and other interior-whitespace spellings)
    identically."""
    assert init_mod._section_header_name("[app]") == "app"
    assert init_mod._section_header_name("[ app ]") == "app"
    assert init_mod._section_header_name("[  app  ]") == "app"
    assert init_mod._section_header_name("[stt]") == "stt"
    assert init_mod._section_header_name("not a header") is None


def test_rerun_carries_an_app_section_with_whitespace_variant_header(
    _isolate_env, monkeypatch
):
    """Codex finding (round 4, unreconciled): `_extract_raw_section`'s
    exact-string header comparison (`line.strip() == "[app]"`) did not
    tolerate a hand-edited `[ app ]` header, even though both TOML and the
    Swift `ConfigStore` reader accept it — so re-running `onoats init`
    against a config using that spelling silently dropped the entire `[app]`
    block (including `launch_at_login`), reverting an installed launch-at-
    login preference with no warning. Verified this fails pre-fix: with the
    old exact-string check, `start` is never found for `[ app ]`, so
    `app_raw_block` is `None` and the whole section is omitted."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text() + "\n[ app ]\nlaunch_at_login = true\n")

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["app"]["launch_at_login"] is True


# ---------------------------------------------------------------------------
# Interactive — local vs hosted branch
# ---------------------------------------------------------------------------


def test_interactive_hosted_branch(_isolate_env, monkeypatch):
    _force_tty(monkeypatch)
    _patch_devices(
        monkeypatch,
        [(0, "Built-in Mic", 16000), (1, "BlackHole 2ch", 16000)],
    )
    _patch_inputs(
        monkeypatch,
        [
            "0",  # Me device (index)
            "1",  # Them device (index)
            "n",  # local STT? no → hosted Deepgram
            "",  # Deepgram model (default)
            "y" * 40,  # Deepgram API key
            "work,personal",  # categories
            "Varun",  # me name
            "Them",  # them label
            "",  # data dir (default XDG)
        ],
    )
    rc = init_mod.main(["--no-preflight"])
    assert rc == 0

    from onoats.config import config_toml_path, secrets_env_path

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["service"] == "deepgram"
    assert cfg["devices"]["mic"] == "Built-in Mic"
    assert cfg["devices"]["system"] == "BlackHole 2ch"
    assert cfg["speakers"]["me"] == "Varun"
    assert set(cfg["categories"]["set"]) == {"work", "personal", "uncategorized"}
    assert "DEEPGRAM_API_KEY" in secrets_env_path().read_text()


def test_interactive_local_websocket_branch_runs_preflight(_isolate_env, monkeypatch):
    _force_tty(monkeypatch)
    _patch_devices(monkeypatch, [(0, "Mic", 16000), (1, "BlackHole", 16000)])
    _patch_inputs(
        monkeypatch,
        [
            "Mic",  # Me by name
            "BlackHole",  # Them by name
            "y",  # local STT? yes
            "y",  # use websocket socket? yes
            "/tmp/stt.sock",  # socket path
            "auto",  # STT language → [stt].language
            "",  # categories (none)
            "Me",  # me name
            "Them",  # them label
            "",  # data dir (default XDG)
        ],
    )

    preflight_called = {}

    def fake_preflight(stt, secrets):
        preflight_called["stt"] = stt

    monkeypatch.setattr(init_mod, "_run_preflight", fake_preflight)
    rc = init_mod.main([])  # preflight path exercised via patched _run_preflight
    assert rc == 0
    assert preflight_called["stt"]["service"] == "websocket"
    assert preflight_called["stt"]["ws_socket"] == "/tmp/stt.sock"

    from onoats.config import config_toml_path

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["service"] == "websocket"
    assert cfg["stt"]["ws_socket"] == "/tmp/stt.sock"
    assert cfg["stt"]["language"] == "auto"


def test_interactive_warns_when_loopback_absent(_isolate_env, monkeypatch, capsys):
    _force_tty(monkeypatch)
    _patch_devices(monkeypatch, [(0, "Mic A", 16000), (1, "Mic B", 16000)])
    _patch_inputs(
        monkeypatch,
        [
            "0",  # Me
            "1",  # Them
            "n",  # hosted
            "",  # model
            "z" * 40,  # key
            "",  # categories
            "Me",  # me
            "Them",  # them
            "",  # data dir (default XDG)
        ],
    )
    rc = init_mod.main(["--no-preflight"])
    assert rc == 0
    out = capsys.readouterr().out.lower()
    assert "no system-loopback device detected" in out


def test_interactive_rejects_same_device(_isolate_env, monkeypatch):
    _force_tty(monkeypatch)
    _patch_devices(monkeypatch, [(0, "Mic", 16000), (1, "BlackHole", 16000)])
    _patch_inputs(
        monkeypatch,
        [
            "0",  # Me
            "0",  # Them == Me (rejected → re-prompt)
            "1",  # Them re-pick (different)
            "n",  # hosted
            "",  # model
            "q" * 40,  # key
            "",  # categories
            "Me",
            "Them",
            "",  # data dir (default XDG)
        ],
    )
    rc = init_mod.main(["--no-preflight"])
    assert rc == 0
    from onoats.config import config_toml_path

    cfg = _load_toml(config_toml_path())
    assert cfg["devices"]["mic"] == "Mic"
    assert cfg["devices"]["system"] == "BlackHole"


def test_secrets_env_mode_0600_interactive(_isolate_env, monkeypatch):
    _force_tty(monkeypatch)
    _patch_devices(monkeypatch, [(0, "Mic", 16000), (1, "BlackHole", 16000)])
    _patch_inputs(
        monkeypatch,
        ["0", "1", "n", "", "k" * 40, "", "Me", "Them", ""],
    )
    assert init_mod.main(["--no-preflight"]) == 0
    from onoats.config import secrets_env_path

    mode = stat.S_IMODE(secrets_env_path().stat().st_mode)
    assert mode == 0o600


@pytest.mark.parametrize(
    "header", ["[stt.deepgram] # note", '[stt."deepgram"]', "[ stt . deepgram ]"]
)
def test_rerun_never_writes_a_model_table_twice(_isolate_env, monkeypatch, header):
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[stt]\nservice = "deepgram"\n[app]\nlaunch_at_login = true\n'
        f'{header}\nmodel = "nova-2"\n[speakers] # note\nme = "Ann"\n'
    )
    _force_tty(monkeypatch, value=False)
    for _ in range(2):
        assert init_mod.main(["--no-preflight"]) == 0
        cfg = _load_toml(path)  # raises when a table is defined twice
        assert cfg["app"] == {"launch_at_login": True}
        assert cfg["stt"]["deepgram"] == {"model": "nova-2"}
        assert cfg["speakers"]["me"] == "Ann"


def test_extract_raw_section_skips_a_look_alike_inside_a_value():
    example = '[notes]\nx = """\n[app] # example\nlaunch_at_login = false\n[y]\n"""\n'
    real = "[app]\nlaunch_at_login = true"
    got = init_mod._extract_raw_section(f"{example}{real}\n[stt]\n", "app")
    assert got == real
    # With no real section, the example is not made into one.
    assert init_mod._extract_raw_section(f"{example}[stt]\n", "app") is None
    # A file that is broken earlier still keeps its section.
    assert init_mod._extract_raw_section(f"x =\n{real}\n[stt]\n", "app") == real


def test_init_replaces_a_blank_service_with_whisper(_isolate_env, monkeypatch):
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[stt]\nservice = "   "\n')
    argv = ["--non-interactive", "--no-preflight", "--stt-model", "tiny"]
    assert init_mod.main(argv) == 0
    assert _load_toml(path)["stt"] == {
        "service": "whisper",
        "whisper": {"model": "tiny"},
    }


# ---------------------------------------------------------------------------
# Round-6 security regression.
# ---------------------------------------------------------------------------


def test_secrets_env_values_cannot_inject_a_second_key(tmp_path):
    """Round-6 security finding: `_write_secrets_env` rendered each secret as
    a raw `f"{k}={v}"` line without ever checking that the value could BE one
    line. A newline in an argv-supplied value (`--deepgram-key`) therefore
    wrote a second, attacker-chosen `KEY=value` pair into the 0600 file that
    no prompt had accepted — and the next merge read it back as a real
    secret. Values are now written as dotenv double-quoted literals, so every
    value round-trips byte-for-byte and none of them can be a line of their
    own."""
    from dotenv import dotenv_values

    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    hostile = {
        "DEEPGRAM_API_KEY": "legit\nINJECTED_KEY=pwned",
        # Silently truncated at the comment marker before the fix.
        "OPENAI_API_KEY": "tail # not-a-comment",
        "ASSEMBLYAI_API_KEY": 'quote" and \\backslash',
    }
    _write_secrets_env(path, hostile, merge_existing=False)

    got = dict(dotenv_values(path))
    assert "INJECTED_KEY" not in got
    assert got == hostile
    assert oct(path.stat().st_mode)[-3:] == "600"

    # And the injected pair does not reappear through the merge path either.
    _write_secrets_env(path, {"STT_WS_URI": "ws://127.0.0.1:8765"}, merge_existing=True)
    merged = dict(dotenv_values(path))
    assert "INJECTED_KEY" not in merged
    assert merged["DEEPGRAM_API_KEY"] == "legit\nINJECTED_KEY=pwned"


def test_secrets_env_values_are_not_env_interpolated(tmp_path, monkeypatch):
    """Round-7 security finding: round 6's newline fix double-quotes every
    value (the one dotenv form that round-trips escapes), and double quotes
    are also the one form `dotenv_values` expands `${VAR}` inside by default.
    A secret containing `${INJECTED}` therefore read back as an unrelated env
    var's value at every read — and the next merge rewrote the file with that
    substitution baked in, so the real secret was destroyed on disk. Both
    readers (`config._load_secrets` and this module's merge) now pass
    `interpolate=False`."""
    from onoats.config import _load_secrets
    from onoats.init import _write_secrets_env

    monkeypatch.setenv("INJECTED", "PWNED")
    path = tmp_path / "secrets.env"
    secret = "sk-${INJECTED}-tail"
    _write_secrets_env(path, {"DEEPGRAM_API_KEY": secret}, merge_existing=False)

    # The config reader hands the client the stored bytes, not the env's.
    assert _load_secrets(path)["DEEPGRAM_API_KEY"] == secret

    # And the merge path does not rewrite the file with the substitution.
    _write_secrets_env(path, {"STT_WS_URI": "ws://127.0.0.1:8765"}, merge_existing=True)
    assert _load_secrets(path)["DEEPGRAM_API_KEY"] == secret
    assert "PWNED" not in path.read_text(encoding="utf-8")


def test_secrets_env_drops_a_malformed_key(tmp_path):
    """A key is a bare token on the left of the `=` — unlike a value it
    cannot be escaped into safety, so a malformed one is dropped."""
    from dotenv import dotenv_values

    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    _write_secrets_env(
        path, {"GOOD_KEY": "v", "BAD KEY=X": "v", "9BAD": "v"}, merge_existing=False
    )
    assert dict(dotenv_values(path)) == {"GOOD_KEY": "v"}


def test_secrets_env_refuses_to_write_an_unreadable_file(tmp_path, monkeypatch):
    """Round-9 finding: `_env_quote` was the sole guarantee that a rendered
    line is parseable — a claim about an escaping function, re-argued from
    scratch every time a new hostile character turns up. The blast radius of
    being wrong once is total and silent: `dotenv_values` abandons the file on
    a line it cannot parse, `config._load_secrets` returns `{}`, every STT
    credential vanishes at runtime with no error, and the next `onoats init`
    merge reads the same `{}` and rewrites the file *without* them.

    The invariant is now checked against the bytes, not asserted about the
    escaper. Simulated by breaking `_env_quote` itself, because no input
    defeats the real one (verified over a 3-character cross-product of every
    hostile character, including NUL, newline, backslash and quotes)."""
    from onoats import init as init_mod
    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    _write_secrets_env(path, {"STT_WS_TOKEN": "keepme"}, merge_existing=False)
    before = path.read_bytes()

    monkeypatch.setattr(init_mod, "_env_quote", lambda v: f'"{v}"')
    with pytest.raises(RuntimeError, match="refusing to write secrets.env"):
        _write_secrets_env(path, {"STT_WS_TOKEN": 'a"\nEVIL=1'}, merge_existing=False)
    # The existing secrets survive: the refusal happens before the truncate.
    assert path.read_bytes() == before


def test_env_quote_round_trips_every_hostile_character(tmp_path):
    """The property `_assert_secrets_round_trip` enforces, asserted directly
    against the real escaper so a regression in it is attributed here rather
    than surfacing as a mysterious `onoats init` failure."""
    import itertools

    from dotenv import dotenv_values

    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    alphabet = ("a", "\\", '"', "'", "\n", "\r", "#", " ", "=", "$", "{", "\t", "\x00")
    for combo in itertools.product(alphabet, repeat=2):
        value = "".join(combo)
        _write_secrets_env(path, {"STT_WS_TOKEN": value}, merge_existing=False)
        assert dotenv_values(path, interpolate=False)["STT_WS_TOKEN"] == value, value


@pytest.mark.parametrize("literal", ("42", "true", "[1, 2]"), ids=str)
def test_rerun_notes_a_non_string_launchd_label(
    _isolate_env, monkeypatch, capsys, literal
):
    """Round-9 finding: the "ignoring malformed [stt].launchd_label" note was
    guarded on `carried_str` — the string-only projection, which is `None` for
    exactly the typed-TOML case the note's own comment cites as its motivating
    example. So `launchd_label = 42` / `= true` was dropped in total silence:
    the one shape where the user is most likely to believe self-healing is
    configured and be wrong, and the shape a `true` makes especially plausible
    (it reads like an on switch). The value is still dropped — that half was
    always right — it is now also reported."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace("[stt]\n", f"[stt]\nlaunchd_label = {literal}\n")
    )

    _force_tty(monkeypatch, value=False)
    capsys.readouterr()  # drain the first run's output
    assert init_mod.main(["--no-preflight"]) == 0

    out = capsys.readouterr().out
    assert "malformed [stt].launchd_label" in out, out
    cfg = _load_toml(config_toml_path())
    assert "launchd_label" not in cfg["stt"]


@pytest.mark.parametrize(
    ("written", "expected"),
    [("true", True), ("false", False), ('"yes"', True), ('"off"', False)],
)
def test_rerun_preserves_diarization(_isolate_env, monkeypatch, written, expected):
    """A hand-set `[stt].diarization` (TOML bool or the truthy/falsy string
    vocabulary `OnoatsConfig.diarization` accepts) survives an `onoats init`
    re-run, rendered back as a TOML bool. The renderer used to rebuild `[stt]`
    from the prompted keys only, silently turning diarization back off."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import OnoatsConfig, config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace("[stt]\n", f"[stt]\ndiarization = {written}\n")
    )

    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"]["diarization"] is expected
    # Round-trips through the runtime reader to the same value.
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    assert OnoatsConfig(raw=cfg).diarization is expected


def test_rerun_drops_an_unrecognised_diarization_with_note(
    _isolate_env, monkeypatch, capsys
):
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(
        path.read_text().replace("[stt]\n", '[stt]\ndiarization = "maybe"\n')
    )

    _force_tty(monkeypatch, value=False)
    capsys.readouterr()
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert "diarization" not in cfg["stt"]
    out = capsys.readouterr().out
    assert "[stt].diarization" in out and "maybe" not in out


@pytest.mark.parametrize(
    ("line", "named"),
    [
        ('launchd_label = "hf_SECRET!"', "[stt].launchd_label"),
        ('launchd_label = ["hf_SECRET"]', "[stt].launchd_label"),
        ('diarization = "hf_SECRET"', "[stt].diarization"),
        ('diarization_idle_remint_sec = "hf_SECRET"', "diarization_idle_remint_sec"),
        (
            'diarization_other_speaker_sec = "hf_SECRET"',
            "diarization_other_speaker_sec",
        ),
        ('ws_host = "hf_SECRET"', "[stt].ws_host/ws_port"),
        ('ws_host = "127.0.0.1"\nws_port = "hf_SECRET"', "[stt].ws_host/ws_port"),
    ],
)
def test_rerun_names_a_dropped_setting_without_its_value(
    _isolate_env, monkeypatch, capsys, line, named
):
    """It can be a pasted key, and the output is what people send with a question."""
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[stt]\nservice = "whisper"\n{line}\n')
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0
    out, err = capsys.readouterr()
    assert any("note: ignoring" in n and named in n for n in out.splitlines()), out
    assert "SECRET" not in out + err
    assert "SECRET" not in path.read_text()


def test_rerun_drops_a_blank_diarization_quietly(_isolate_env, monkeypatch, capsys):
    """Blank is "absent", not off: not carried, and no malformed-value note."""
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text().replace("[stt]\n", '[stt]\ndiarization = "  "\n'))

    _force_tty(monkeypatch, value=False)
    capsys.readouterr()
    assert init_mod.main(["--no-preflight"]) == 0

    assert "diarization" not in _load_toml(config_toml_path())["stt"]
    assert "[stt].diarization" not in capsys.readouterr().out


def test_rerun_without_diarization_does_not_add_it(_isolate_env, monkeypatch):
    assert init_mod.main(["--no-preflight"]) == 0
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0
    from onoats.config import config_toml_path

    assert "diarization" not in _load_toml(config_toml_path())["stt"]


@pytest.mark.parametrize(
    ("key", "value"),
    [("diarization_idle_remint_sec", 1800), ("diarization_other_speaker_sec", 0.25)],
)
def test_rerun_preserves_the_diarization_seconds(_isolate_env, monkeypatch, key, value):
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import OnoatsConfig, config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text().replace("[stt]\n", f"[stt]\n{key} = {value}\n"))
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0

    cfg = _load_toml(config_toml_path())
    assert cfg["stt"][key] == value
    assert getattr(OnoatsConfig(raw=cfg), key) == value


@pytest.mark.parametrize(
    "key", ["diarization_idle_remint_sec", "diarization_other_speaker_sec"]
)
def test_rerun_drops_invalid_diarization_seconds_with_note(
    _isolate_env, monkeypatch, capsys, key
):
    assert init_mod.main(["--no-preflight"]) == 0

    from onoats.config import config_toml_path

    path = config_toml_path()
    path.write_text(path.read_text().replace("[stt]\n", f"[stt]\n{key} = -5\n"))
    _force_tty(monkeypatch, value=False)
    capsys.readouterr()
    assert init_mod.main(["--no-preflight"]) == 0

    assert key not in _load_toml(config_toml_path())["stt"]
    assert f"[stt].{key}" in capsys.readouterr().out


def test_rerun_never_bakes_the_heartbeat_env_into_the_config(_isolate_env, monkeypatch):
    # The recorder now reads [tuning].audio_heartbeat_sec, so an init-time
    # ONOATS_AUDIO_HEARTBEAT_SEC must not become every later Start's threshold.
    from onoats.config import config_toml_path

    assert init_mod.main(["--categories", "work", "--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["audio_heartbeat_sec"] == 0.0

    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", "5")
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["audio_heartbeat_sec"] == 0.0

    # A value written in the FILE is still carried across a rerun.
    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "audio_heartbeat_sec = 0.0", "audio_heartbeat_sec = 45.0"
        )
    )
    monkeypatch.delenv("ONOATS_AUDIO_HEARTBEAT_SEC")
    assert init_mod.main(["--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["audio_heartbeat_sec"] == 45.0


def test_rerun_never_bakes_the_silence_timeout_env_into_the_config(
    _isolate_env, monkeypatch
):
    # The recorder now reads [tuning].silence_timeout_sec, so an init-time
    # SILENCE_TIMEOUT_SEC must not become every later Start's timeout.
    from onoats.config import config_toml_path

    assert init_mod.main(["--categories", "work", "--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["silence_timeout_sec"] == 300.0

    monkeypatch.setenv("SILENCE_TIMEOUT_SEC", "5")
    _force_tty(monkeypatch, value=False)
    assert init_mod.main(["--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["silence_timeout_sec"] == 300.0

    # A value written in the FILE is still carried across a rerun.
    path = config_toml_path()
    path.write_text(
        path.read_text().replace(
            "silence_timeout_sec = 300.0", "silence_timeout_sec = 120.0"
        )
    )
    monkeypatch.delenv("SILENCE_TIMEOUT_SEC")
    assert init_mod.main(["--no-preflight"]) == 0
    assert _load_toml(config_toml_path())["tuning"]["silence_timeout_sec"] == 120.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 300.0),
        (True, 300.0),
        (120, 120.0),
        (30.5, 30.5),
        ("12", 12.0),
        ("soon", 300.0),
        ([1], 300.0),
        (10**400, 300.0),
    ],
    ids=lambda v: repr(v)[:12],
)
def test_file_silence_timeout_sec_never_raises(value, expected):
    from onoats.config import OnoatsConfig

    tuning = {} if value is None else {"silence_timeout_sec": value}
    existing = OnoatsConfig(raw={"tuning": tuning})
    assert init_mod._file_silence_timeout_sec(existing) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0.0),
        (True, 0.0),
        (45, 45.0),
        (30.5, 30.5),
        ("12", 12.0),
        ("soon", 0.0),
        ([1], 0.0),
        (10**400, 0.0),  # a valid TOML integer float() cannot represent
        (-(10**400), 0.0),
    ],
    ids=lambda v: repr(v)[:12],
)
def test_file_heartbeat_sec_never_raises(value, expected):
    from onoats.config import OnoatsConfig

    tuning = {} if value is None else {"audio_heartbeat_sec": value}
    existing = OnoatsConfig(raw={"tuning": tuning})
    assert init_mod._file_heartbeat_sec(existing) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 120.0),
        (45, 45.0),
        ("12", 12.0),
        ("soon", 120.0),
        (True, 120.0),
        (10**400, 120.0),
    ],
    ids=lambda v: repr(v)[:12],
)
def test_file_segment_hint_threshold_never_raises(value, expected):
    from onoats.config import OnoatsConfig

    tuning = {} if value is None else {"segment_hint_threshold": value}
    existing = OnoatsConfig(raw={"tuning": tuning})
    assert init_mod._file_segment_hint_threshold(existing) == expected


def test_init_rerun_does_not_copy_the_hint_threshold_from_the_environment(monkeypatch):
    from onoats.config import OnoatsConfig

    monkeypatch.setenv("SEGMENT_HINT_THRESHOLD", "5")
    existing = OnoatsConfig(raw={"tuning": {"segment_hint_threshold": 45}})
    assert init_mod._file_segment_hint_threshold(existing) == 45.0


@pytest.mark.parametrize(
    ("before", "argv", "expected"),
    [
        # The older shared key becomes its service's own.
        (
            {"service": "deepgram", "model": "nova-2"},
            [],
            {"deepgram": {"model": "nova-2"}},
        ),
        # Even when the menu bar has since switched service.
        (
            {"service": "deepgram", "model": "large-v3"},
            [],
            {"whisper": {"model": "large-v3"}},
        ),
        # Both services read an unclear name today, so both keep it.
        *(
            (
                {"service": service, "model": "base"},
                [],
                {"deepgram": {"model": "base"}, "whisper": {"model": "base"}},
            )
            for service in ("whisper", "deepgram", "websocket")
        ),
        # One service's own table does not lose the other one the shared name.
        (
            {
                "service": "deepgram",
                "model": "meeting-ct2",
                "deepgram": {"model": "nova-2"},
            },
            [],
            {"deepgram": {"model": "nova-2"}, "whisper": {"model": "meeting-ct2"}},
        ),
        # Changing service or one model keeps the other service's model.
        (
            {
                "service": "whisper",
                "deepgram": {"model": "nova-2"},
                "whisper": {"model": "large-v3"},
            },
            ["--stt", "deepgram", "--stt-model", "nova-3-medical"],
            {"deepgram": {"model": "nova-3-medical"}, "whisper": {"model": "large-v3"}},
        ),
        # The runtime accepts any case for the service, so init must too.
        (
            {"service": "Deepgram", "model": "nova-2"},
            ["--stt-model", "nova-3-medical"],
            {"deepgram": {"model": "nova-3-medical"}},
        ),
        # The websocket server picks its own model.
        ({"service": "websocket"}, ["--stt-model", "x"], {}),
    ],
)
def test_init_keeps_one_model_per_service(
    _isolate_env, monkeypatch, before, argv, expected
):
    from onoats.config import config_toml_path

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[stt]"] + [f'{k} = "{v}"' for k, v in before.items() if type(v) is str]
    for k, v in before.items():
        if isinstance(v, dict):
            lines += [f"[stt.{k}]", f'model = "{v["model"]}"']
    path.write_text("\n".join(lines) + "\n")
    _force_tty(monkeypatch, value=False)

    for _ in range(2):  # a second rerun changes nothing
        assert init_mod.main(["--no-preflight", *argv]) == 0
        stt = _load_toml(path)["stt"]
        assert "model" not in stt
        assert {k: v for k, v in stt.items() if isinstance(v, dict)} == expected


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("chosen", ["deepgram", "whisper", "websocket"])
@pytest.mark.parametrize("before", ["deepgram", "whisper", "websocket"])
@pytest.mark.parametrize("env", [None, "Deepgram", "whisper", "websocket"])
@pytest.mark.parametrize("own", [(), ("deepgram",), ("whisper",)], ids=str)
@pytest.mark.parametrize(
    "shared",
    [
        '"nova-2"',
        '"large-v3"',
        '"nova-lab/whisper-ct2"',
        '"base"',
        '"nova-3-ct2"',
        '["nova-3"]',  # malformed: unset
    ],
)
def test_init_changes_no_services_model(
    monkeypatch, shared, own, env, before, chosen, interactive
):
    """Whatever the file holds, the environment says or the user picks, each
    service reads the same model after `onoats init` as before it."""
    from onoats.config import (
        STT_MODEL_SERVICES,
        config_toml_path,
        file_stt_model,
        load_config,
    )

    def models():
        stt = load_config().raw["stt"]
        return {name: file_stt_model(stt, name) for name in STT_MODEL_SERVICES}

    path = config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tables = "".join(f'[stt.{name}]\nmodel = "own-{name}"\n' for name in own)
    path.write_text(f'[stt]\nservice = "{before}"\nmodel = {shared}\n{tables}')
    if env:
        monkeypatch.setenv("STT_SERVICE", env)
    models_before = models()

    _force_tty(monkeypatch, value=interactive)
    if interactive:
        _patch_devices(monkeypatch, [])
        monkeypatch.setattr(
            init_mod, "_pick_devices_interactive", lambda *a: (None, None)
        )
        answers = {
            "Use LOCAL": "n" if chosen == "deepgram" else "y",
            "Use the local": "y" if chosen == "websocket" else "n",
        }
        monkeypatch.setattr(
            "builtins.input",
            lambda p="": next((v for k, v in answers.items() if p.startswith(k)), ""),
        )
        argv = []
    else:
        argv = ["--stt", chosen]
    assert init_mod.main(["--no-preflight", *argv]) == 0

    stt = _load_toml(path)["stt"]
    assert stt["service"] == chosen
    assert "model" not in stt
    assert models() == models_before


@pytest.mark.parametrize(
    ("flag", "env", "file", "target"),
    [
        # --stt, else STT_SERVICE, else the file, else Whisper.
        (None, None, None, "whisper"),
        (None, None, "deepgram", "deepgram"),
        (None, "deepgram", "whisper", "deepgram"),
        (None, "Whisper", "deepgram", "whisper"),
        (None, "deepgram", None, "deepgram"),
        ("whisper", "deepgram", "deepgram", "whisper"),
        ("hosted", "whisper", "whisper", "deepgram"),
        (None, "websocket", "whisper", None),
        ("websocket", "deepgram", "whisper", None),
    ],
)
def test_init_stt_model_goes_to_the_service_that_will_run(
    monkeypatch, capsys, flag, env, file, target
):
    from onoats.config import config_toml_path

    path = config_toml_path()
    if file:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[stt]\nservice = "{file}"\n')
    if env:
        monkeypatch.setenv("STT_SERVICE", env)
    argv = ["--non-interactive", "--no-preflight", "--stt-model", "m"]
    assert init_mod.main([*argv, *(["--stt", flag] if flag else [])]) == 0

    stt = _load_toml(path)["stt"]
    tables = {k: v for k, v in stt.items() if isinstance(v, dict)}
    assert tables == ({target: {"model": "m"}} if target else {})
    assert ("ignoring --stt-model" in capsys.readouterr().out) == (target is None)
    # The environment's service is never written to the file.
    flag_service = {"hosted": "deepgram"}.get(flag, flag)
    assert stt["service"] == (flag_service or file or "whisper")


def test_write_secrets_env_removes_only_the_named_entries(tmp_path):
    """``remove`` keeps the file's one writer: every other entry survives, the file
    stays 0600, and a name that is not there is a no-op."""
    import stat

    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    _write_secrets_env(
        path,
        {
            "DEEPGRAM_API_KEY": "dg-key-sentinel-0123456789",
            "STT_WS_TOKEN": "ws-token-sentinel-0123456789",
        },
        merge_existing=False,
    )
    _write_secrets_env(
        path, {}, merge_existing=True, remove=["DEEPGRAM_API_KEY", "NOT_THERE"]
    )
    text = path.read_text()
    assert "DEEPGRAM_API_KEY" not in text
    assert "ws-token-sentinel-0123456789" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_secrets_env_remove_wins_over_a_value_given_in_the_same_call(tmp_path):
    from onoats.init import _write_secrets_env

    path = tmp_path / "secrets.env"
    _write_secrets_env(
        path,
        {"DEEPGRAM_API_KEY": "dg-key-sentinel-0123456789"},
        merge_existing=False,
        remove=["DEEPGRAM_API_KEY"],
    )
    assert "DEEPGRAM_API_KEY" not in path.read_text()


def test_secrets_env_write_never_leaves_an_empty_file(tmp_path, monkeypatch):
    """A kill between create and write must leave the old file whole."""
    from onoats import init as init_mod

    path = tmp_path / "secrets.env"
    init_mod._write_secrets_env(
        path, {"DEEPGRAM_API_KEY": "old-key"}, merge_existing=False
    )
    before = path.read_bytes()

    def killed(src, dst):
        raise KeyboardInterrupt  # the process dies before the file is moved in

    monkeypatch.setattr(init_mod.os, "replace", killed)
    with pytest.raises(KeyboardInterrupt):
        init_mod._write_secrets_env(
            path, {"DEEPGRAM_API_KEY": "new-key"}, merge_existing=False
        )
    assert path.read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name != "secrets.env"]


def test_secrets_env_write_without_descriptor_chmod(tmp_path, monkeypatch):
    import os

    from dotenv import dotenv_values

    from onoats.init import _write_secrets_env

    monkeypatch.delattr(os, "fchmod", raising=False)
    path = tmp_path / "secrets.env"
    _write_secrets_env(path, {"STT_WS_TOKEN": "retained"}, merge_existing=True)
    _write_secrets_env(path, {"DEEPGRAM_API_KEY": "new"}, merge_existing=True)
    assert dotenv_values(path) == {
        "STT_WS_TOKEN": "retained",
        "DEEPGRAM_API_KEY": "new",
    }
    assert list(tmp_path.iterdir()) == [path]


def test_secrets_env_write_goes_through_a_symlink(tmp_path):
    from onoats import init as init_mod

    real = tmp_path / "dotfiles" / "secrets.env"
    real.parent.mkdir()
    link = tmp_path / "secrets.env"
    link.symlink_to(real)
    init_mod._write_secrets_env(link, {"DEEPGRAM_API_KEY": "k"}, merge_existing=False)
    assert link.is_symlink()
    assert "DEEPGRAM_API_KEY" in real.read_text()
    import stat

    assert stat.S_IMODE(real.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# Two equal device names, with and without PyAudio
# ---------------------------------------------------------------------------


_NAMES = (None, "A", "B")


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("mic_flag", _NAMES)
@pytest.mark.parametrize("system_flag", _NAMES)
def test_without_pyaudio_init_writes_a_flags_name_or_keeps_the_files(
    tmp_path, monkeypatch, capsys, tty, mic_flag, system_flag
):
    """Where each name comes from (flag, environment, file) x equal or not. The
    environment gives none: it goes before the file at every Start anyway. An error
    blames the flags, so one must have been given."""
    monkeypatch.setattr(
        "onoats.config.audio_devices.portaudio_available", lambda: False
    )
    _force_tty(monkeypatch, tty)  # any flag makes init scripted, at a terminal too
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    flags = {"mic": mic_flag, "system": system_flag}
    argv = [p for arm, name in flags.items() if name for p in (f"--{arm}", name)]

    for mic_env, system_env, mic_file, system_file in itertools.product(
        _NAMES, repeat=4
    ):
        cell = (mic_env, system_env, mic_file, system_file)
        for variable, name in (
            ("MIC_INPUT_DEVICE", mic_env),
            ("SYSTEM_INPUT_DEVICE", system_env),
        ):
            if name:
                monkeypatch.setenv(variable, name)
            else:
                monkeypatch.delenv(variable, raising=False)
        old = "[devices]\n" + "".join(
            f'{arm} = "{name}"\n'
            for arm, name in (("mic", mic_file), ("system", system_file))
            if name
        )
        config.write_text(old)
        rc = init_mod.main([*argv, "--no-preflight"])
        said = capsys.readouterr()

        mic, system = mic_flag or mic_file, system_flag or system_file
        equal = mic is not None and mic == system
        if equal and argv:
            assert rc == 1 and config.read_text() == old, cell
            assert "--mic and --system are the same device" in said.err, cell
            continue
        assert rc == 0, (cell, said.err)
        assert "--mic" not in said.out + said.err, cell
        assert ("Them is left unset" in said.out) is equal, cell
        devices = _load_toml(config).get("devices", {})
        assert (devices.get("mic") or None) == mic, cell
        assert (devices.get("system") or None) == (None if equal else system), cell


@pytest.mark.parametrize("flags", [(), ("--mic", "Same", "--system", "Same")])
def test_with_pyaudio_two_equal_names_that_exist_are_still_refused(
    tmp_path, monkeypatch, capsys, flags
):
    monkeypatch.setattr(
        init_mod, "_resolve_device_by_name", lambda name, _setting: name
    )
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[devices]\nmic = "Same"\nsystem = "Same"\n')
    assert init_mod.main(["--stt", "whisper", *flags, "--no-preflight"]) == 1
    assert "same device" in capsys.readouterr().err


# TOML text of a saved device, and whether init writes it back; other types name none.
_SAVED = {
    "absent": (None, False),
    "a name": ('"Same"', True),
    "another name": ('"Other"', True),
    "numeric text": ('"5"', True),
    "blank text": ('"  "', True),
    "empty text": ('""', False),
    "zero": ("0", True),
    "an index": ("5", True),
    "a large index": ("999", True),
    "a negative index": ("-1", True),
    "a hex index": ("0x10", True),
    "a float": ("5.0", False),
    "not a number": ("nan", False),
    "true": ("true", False),
    "false": ("false", False),
    "a date": ("2026-12-26", False),
    "an empty list": ("[]", False),
    "a list": ('["Same"]', False),
    "an empty table": ("{}", False),
    "a table": ('{ name = "Same" }', False),
}


@pytest.mark.parametrize("system_flag", [None, "Same", "5"])
@pytest.mark.parametrize("mic_flag", [None, "Same", "5"])
@pytest.mark.parametrize("guided", [True, False])
def test_without_pyaudio_a_saved_device_of_any_type_gives_a_valid_config(
    tmp_path, monkeypatch, capsys, guided, mic_flag, system_flag
):
    """Saved mic x saved system x flags x guided or not. A name or an index is written
    back as it is, with its type; two devices are equal only as two real names."""
    monkeypatch.setattr(
        "onoats.config.audio_devices.portaudio_available", lambda: False
    )
    for variable in ("MIC_INPUT_DEVICE", "SYSTEM_INPUT_DEVICE"):
        monkeypatch.delenv(variable, raising=False)
    _force_tty(monkeypatch, guided)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    argv = ["--no-preflight"]
    argv += ["--mic", mic_flag] if mic_flag else []
    argv += ["--system", system_flag] if system_flag else []

    def expected(flag, kind):
        text, kept = _SAVED[kind]
        return flag or (tomllib.loads(f"x = {text}")["x"] if kept else None)

    for mic_kind, system_kind in itertools.product(_SAVED, repeat=2):
        cell = (mic_kind, system_kind)
        old = "[devices]\n"
        for arm, kind in (("mic", mic_kind), ("system", system_kind)):
            if _SAVED[kind][0] is not None:
                old += f"{arm} = {_SAVED[kind][0]}\n"
        config.write_text(old)
        rc = init_mod.main(argv)
        said = capsys.readouterr()

        mic, system = expected(mic_flag, mic_kind), expected(system_flag, system_kind)
        equal = isinstance(mic, str) and bool(mic.strip()) and mic == system
        if equal and (mic_flag or system_flag):
            assert rc == 1 and config.read_text() == old, cell
            continue
        assert rc == 0, (cell, said.err)
        devices = _load_toml(config)["devices"]
        want = {"mic": mic, "system": None if equal else system}
        assert devices == {k: v for k, v in want.items() if v is not None}, cell
        assert {k: type(v) for k, v in devices.items()} == {
            k: type(v) for k, v in want.items() if v is not None
        }, cell
        for arm, flag, kind in (
            ("mic", mic_flag, mic_kind),
            ("system", system_flag, system_kind),
        ):
            text, kept = _SAVED[kind]
            dropped = not (flag or kept or text in (None, '""'))
            assert (f"[devices].{arm} is neither" in said.out) is dropped, cell


@pytest.mark.parametrize("guided", [True, False])
@pytest.mark.parametrize("flags", [(), ("--mic", "A"), ("--mic", "A", "--system", "B")])
@pytest.mark.parametrize("has_pyaudio", [True, False])
@pytest.mark.parametrize(
    "devices",
    ['devices = "x"', "devices = 5", "devices = true", 'devices = ["x"]']
    + ['[[devices]]\nmic = "x"'],
)
def test_devices_that_is_no_table_names_no_device(
    tmp_path, monkeypatch, devices, has_pyaudio, flags, guided
):
    monkeypatch.setattr(
        "onoats.config.audio_devices.portaudio_available", lambda: has_pyaudio
    )
    monkeypatch.setattr(
        init_mod, "_resolve_device_by_name", lambda name, _setting: name
    )
    _patch_devices(monkeypatch, [])
    _force_tty(monkeypatch, guided)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(devices + "\n")
    assert init_mod.main([*flags, "--no-preflight"]) == 0
    named = dict(zip([f.removeprefix("--") for f in flags[::2]], flags[1::2]))
    assert _load_toml(config)["devices"] == named


@pytest.mark.parametrize(
    ("saved", "written"),
    [("5", {"mic": 5}), ("0", {}), ("true", {}), ('"Mic"', {"mic": "Mic"})],
)
def test_with_pyaudio_a_saved_index_that_exists_is_written_as_an_index(
    tmp_path, monkeypatch, saved, written
):
    monkeypatch.setattr(
        init_mod, "_resolve_device_by_name", lambda name, _setting: name
    )
    config = tmp_path / "config" / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f"[devices]\nmic = {saved}\n")
    assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
    assert _load_toml(config)["devices"] == written


_CAPTURERS = [
    (None, False),
    (" ", False),
    ("{tmp}/gone", False),
    ("gone", False),
    ("{tmp}", False),
    ("{tmp}/not-executable", False),
    ("not-executable", False),
    ("{tmp}/onoats-capturer", True),
    (" {tmp}/onoats-capturer ", True),
    ("onoats-capturer", True),
]


def _source_the_recorder_opens(monkeypatch, tmp_path) -> str | None:
    """What a Start with the file just written opens; None if it refuses the source.

    The recorder's own code, up to where it would open the source, which is a stub.
    """
    from test_dual_socket_source import _dual_spies, _Stop

    with monkeypatch.context() as patch:
        dual, calls = _dual_spies(patch, tmp_path, preflight_raises=False)
        patch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        patch.delenv("ONOATS_DIARIZATION", raising=False)
        with pytest.raises((_Stop, ValueError)) as stopped:
            asyncio.run(dual.run_onoats_dual(data_dir=tmp_path / "data"))
    if stopped.type is _Stop:
        return calls[-1]
    assert "AUDIO_SOURCE or [audio].source must be" in str(stopped.value)
    return None


@pytest.mark.parametrize("env", [None, " ", "PortAudio", " SOCKET ", "SECRET"])
@pytest.mark.parametrize(
    "saved",
    [None, "", " ", "portaudio", "socket", " Socket\t", "SECRET", 7, False, ["socket"]],
)
def test_the_next_step_names_a_recorder_that_can_open_the_audio_source(
    monkeypatch, capsys, tmp_path, saved, env
):
    """The source in the file x in AUDIO_SOURCE x PyAudio x the capturer."""
    for name, mode in (("onoats-capturer", 0o755), ("not-executable", 0o644)):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(mode)
    path = _onoats_config.config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if saved is not None:
        path.write_text(f"[audio]\nsource = {json.dumps(saved)}\n")
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    if env is not None:
        monkeypatch.setenv("AUDIO_SOURCE", env)

    lines = {}
    for has_pyaudio, (capturer, starts) in itertools.product([True, False], _CAPTURERS):
        with monkeypatch.context() as patch:
            patch.setenv("PATH", str(tmp_path))
            patch.setattr(
                "onoats.config.audio_devices.portaudio_available", lambda: has_pyaudio
            )
            patch.delenv("ONOATS_CAPTURER_BIN", raising=False)
            if capturer is not None:
                patch.setenv("ONOATS_CAPTURER_BIN", capturer.format(tmp=tmp_path))
            assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
        out = capsys.readouterr().out
        assert "SECRET" not in out
        lines[has_pyaudio, capturer, starts] = out.strip().splitlines()[-1]

    source = _source_the_recorder_opens(monkeypatch, tmp_path)
    for (has_pyaudio, capturer, starts), line in lines.items():
        missing = {
            "portaudio": None if has_pyaudio else "PyAudio",
            "socket": None if starts else "ONOATS_CAPTURER_BIN",
            None: "AUDIO_SOURCE or [audio].source",
        }[source]
        cell = (source, has_pyaudio, capturer)
        assert str(tmp_path) not in line, cell
        assert ("`onoats bot` to record" in line) is (missing is None), cell
        assert ("record with the Onoats app" in line) is (missing is not None), cell
        assert missing is None or f"`onoats bot` needs {missing}" in line, cell


def test_the_next_step_knows_every_source_of_the_recorder(monkeypatch, capsys):
    from onoats.dual import _parse_args

    monkeypatch.setenv("AUDIO_SOURCE", "no-such-source")
    assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
    line = capsys.readouterr().out.strip().splitlines()[-1]
    with pytest.raises(SystemExit):
        _parse_args(["--source", "no-such-source"])
    choices = capsys.readouterr().err.rpartition("choose from")[2]
    known = re.findall(r"\w+", choices)
    assert known and re.findall(r'"(\w+)"', line) == known


@pytest.mark.parametrize("written", ["[audio]\n{}", "audio = {{ {} }}\n", "dotted"])
@pytest.mark.parametrize("env", [None, "portaudio"])
def test_a_rerun_keeps_the_audio_section(monkeypatch, capsys, written, env):
    saved = {
        "source": "socket",
        "mic_socket": '/tmp/a b"c.sock',
        "system_socket": "/tmp/s.sock",
        "capturer_nonce": "n",
    }
    pairs = [f"{key} = {json.dumps(value)}" for key, value in saved.items()]
    if written == "dotted":
        text = "".join(f"audio.{pair}\n" for pair in pairs)
    elif written.startswith("["):
        text = written.format("\n".join(pairs) + "\n")
    else:
        text = written.format(", ".join(pairs))
    path = _onoats_config.config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    if env:
        monkeypatch.setenv("AUDIO_SOURCE", env)
    for _ in range(2):
        assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
        assert _load_toml(path)["audio"] == saved


def test_init_writes_no_audio_section_of_its_own(monkeypatch):
    """AUDIO_SOURCE goes before the file at every Start, so it is not written there."""
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
    assert "audio" not in _load_toml(_onoats_config.config_toml_path())


@pytest.mark.parametrize("key", init_mod._AUDIO_KEYS)
@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "\t",
        "socket",
        " Socket ",
        "~/a b",
        'q"\\',
        "a\nb\r\n",
        "\x7f",
        "é",
        None,
    ]
    + [7, 0, 1.5, True, False, ["n"], {"a": "n"}],
)
def test_the_recorder_reads_the_same_audio_values_after_a_rerun(
    monkeypatch, capsys, key, value
):
    """`capturer_nonce = ""` too: the capturer must then send exactly that."""
    for name in ("AUDIO_SOURCE", "ONOATS_MIC_SOCKET", "ONOATS_SYSTEM_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ONOATS_CAPTURER_NONCE", raising=False)

    def read():
        config = _onoats_config.load_config()
        settings = ("audio_source", "mic_socket", "system_socket", "capturer_nonce")
        return {name: getattr(config, name) for name in settings}

    path = _onoats_config.config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    unset = read()
    # JSON's strings, numbers, booleans and lists are TOML's, but for a raw DEL.
    if isinstance(value, dict):
        path.write_text(f'[audio.{key}]\na = "n"\n')
    elif value is not None:
        written = json.dumps(value).replace("\x7f", "\\u007f")
        path.write_text(f"[audio]\n{key} = {written}\n")
    before = read()
    is_text = value is None or isinstance(value, str)
    for rerun in range(2):
        assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
        assert read() == (before if is_text else unset)
        noted = f"[audio].{key} is not text" in capsys.readouterr().out
        assert noted is (not is_text and rerun == 0)


@pytest.mark.parametrize(
    "section", ["storage", "audio", "stt", "speakers", "categories"]
)
@pytest.mark.parametrize("value", ['"SECRET"', "7", "[1]", "[{a = 1}]"])
def test_a_section_that_is_not_a_table_is_replaced_with_a_note(
    monkeypatch, capsys, section, value
):
    # The saved name is then written back as it is.
    monkeypatch.setattr(
        "onoats.config.audio_devices.portaudio_available", lambda: False
    )
    path = _onoats_config.config_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'{section} = {value}\n[devices]\nmic = "Kept"\n')
    assert init_mod.main(["--non-interactive", "--no-preflight"]) == 0
    written = _load_toml(path)
    assert isinstance(written.get(section, {}), dict)
    assert written["devices"]["mic"] == "Kept"
    out = capsys.readouterr().out
    assert f"note: {section} in config.toml is not a [{section}] table" in out
    assert "SECRET" not in out
