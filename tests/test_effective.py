"""``onoats.effective``: every reported value has one owner.

``resolve_effective`` is checked against ``OnoatsConfig`` evaluated under the
real process environment, and the app-rule helpers against the Swift line
parser they mirror.
"""

from __future__ import annotations

import itertools
import json
import os
import pwd
import socket
import tempfile
import tomllib
import warnings
from pathlib import Path

import pytest

from onoats import cli, effective, runtime
from onoats import config as onoats_config
from onoats._vendor import store
from onoats.stt import endpoint

_CLEARED = (
    "ONOATS_DATA_DIR",
    "KODA_DATA_DIR",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "ONOATS_CATEGORIES",
    "STT_SERVICE",
    "STT_WS_SOCKET",
    "STT_WS_HOST",
    "STT_WS_PORT",
    "STT_WS_URI",
    "STT_WS_DEFAULT_SOCKET",
)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def clean_env(monkeypatch, home):
    for name in _CLEARED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    return home


def _base_env(home: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(home), **extra}


def _write_config(home: Path, text: str) -> Path:
    path = home / ".config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def absent_legacy(tmp_path):
    return str(tmp_path / "no-such.sock")


def _resolve(home, absent_legacy, **env):
    return effective.resolve_effective(
        _base_env(home, **env), legacy_socket=absent_legacy
    )


# ---------------------------------------------------------------------------
# swapped_environ / resolve_effective restore os.environ
# ---------------------------------------------------------------------------


def test_swapped_environ_swaps_then_restores_the_same_object():
    original = os.environ
    with effective.swapped_environ({"ONLY_HERE": "1"}):
        assert os.environ is not original
        assert os.environ.get("ONLY_HERE") == "1"
        assert "PATH" not in os.environ
    assert os.environ is original
    assert "ONLY_HERE" not in os.environ


def test_swapped_environ_restores_when_the_body_raises():
    original = os.environ
    with pytest.raises(RuntimeError), effective.swapped_environ({"A": "1"}):
        raise RuntimeError("boom")
    assert os.environ is original


def test_resolve_effective_restores_environ_when_a_read_raises(
    clean_env, monkeypatch, absent_legacy
):
    original = os.environ
    before = dict(original)

    def boom(path):
        raise RuntimeError("path read failed")

    monkeypatch.setattr(effective, "read_bounded_text", boom)
    with pytest.raises(RuntimeError, match="path read failed"):
        _resolve(clean_env, absent_legacy)
    assert os.environ is original
    assert dict(os.environ) == before


def test_resolve_effective_snapshot_is_usable_after_the_block(clean_env, absent_legacy):
    original = os.environ
    snap = _resolve(clean_env, absent_legacy, STT_SERVICE="websocket")
    assert os.environ is original
    assert snap.stt_service == effective.Resolved("websocket", "env:STT_SERVICE")
    assert snap.endpoint is not None
    assert snap.endpoint.origin == "default-tcp"
    assert snap.errors == ()
    assert not isinstance(snap, onoats_config.OnoatsConfig)


def test_resolve_effective_does_not_touch_the_real_environment(
    clean_env, monkeypatch, absent_legacy
):
    monkeypatch.setenv("STT_SERVICE", "deepgram")
    snap = _resolve(clean_env, absent_legacy, STT_SERVICE="websocket")
    assert snap.stt_service.value == "websocket"
    assert os.environ["STT_SERVICE"] == "deepgram"


def test_a_failing_property_read_is_recorded_not_raised(
    clean_env, monkeypatch, absent_legacy
):
    def broken(self):
        raise ValueError("bad service")

    monkeypatch.setattr(onoats_config.OnoatsConfig, "stt_service", property(broken))
    snap = _resolve(clean_env, absent_legacy)
    assert snap.stt_service == effective.Resolved("whisper", "default")
    assert [e["where"] for e in snap.errors] == ["stt.service"]
    assert snap.endpoint is None


# ---------------------------------------------------------------------------
# resolve_effective vs OnoatsConfig under the real environment
# ---------------------------------------------------------------------------

_CONFIG_STATES = {
    "none": None,
    "empty": "",
    "categories-only": '[categories]\nset = ["Seminars", "calls"]\n',
    "service-ws": '[stt]\nservice = "WebSocket"\n',
    "storage": '[storage]\ndata_dir = "~/cfgdata"\n',
    "ws-endpoint": '[stt]\nservice = "websocket"\nws_host = "cfghost"\nws_port = 9001\n',
    "ws-socket-uri": (
        '[stt]\nservice = "websocket"\nws_socket = "~/cfg.sock"\nws_uri = "ws://cfg/"\n'
    ),
    "blank-values": '[stt]\nservice = ""\nws_host = ""\n[categories]\nset = []\n',
}
_ENV_STATES = {
    "none": {},
    "categories": {"ONOATS_CATEGORIES": "Alpha, beta"},
    "blank-categories": {"ONOATS_CATEGORIES": " , "},
    "service": {"STT_SERVICE": "Deepgram"},
    "service-ws-port": {"STT_SERVICE": "websocket", "STT_WS_PORT": "7777"},
    "data-dir": {"ONOATS_DATA_DIR": "~/envdata"},
    "ws-all": {
        "STT_SERVICE": "websocket",
        "STT_WS_HOST": "envhost",
        "STT_WS_SOCKET": "~/env.sock",
        "STT_WS_URI": "ws://env/",
    },
}


def _real_cli_data_root(env: dict[str, str]) -> tuple[str | None, bool]:
    """The CLI's own rule, run for real: ``cli.main``'s config export, then store.

    Returns the normalised root and whether ``KODA_DATA_DIR`` decided it (the
    store warns exactly then), or ``(None, False)`` when the store raises (an
    unknown ``~user``), which is where the CLI itself fails.
    """
    with effective.swapped_environ(env), warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", DeprecationWarning)
        cli._apply_config_data_dir()
        try:
            root = store.onoats_data_dir()
        except RuntimeError:
            return None, False
    legacy = any(
        issubclass(w.category, DeprecationWarning) and "KODA_DATA_DIR" in str(w.message)
        for w in seen
    )
    return effective.normalize_path(str(root)), legacy


@pytest.mark.parametrize("config_name", list(_CONFIG_STATES))
@pytest.mark.parametrize("env_name", list(_ENV_STATES))
def test_resolve_effective_agrees_with_onoats_config_under_real_env(
    config_name, env_name, clean_env, monkeypatch, absent_legacy
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(clean_env / ".config"))
    text = _CONFIG_STATES[config_name]
    if text is not None:
        _write_config(clean_env, text)
    for key, value in _ENV_STATES[env_name].items():
        monkeypatch.setenv(key, value)

    config_file = clean_env / ".config" / "onoats" / "config.toml"
    raw = tomllib.loads(config_file.read_text()) if config_file.exists() else {}
    cfg = onoats_config.OnoatsConfig(raw=raw)

    snap = effective.resolve_effective(dict(os.environ), legacy_socket=absent_legacy)

    assert snap.errors == ()
    assert snap.stt_service.value == cfg.stt_service
    assert snap.category_set.value == tuple(sorted(cfg.category_set))
    for name in ("socket", "host", "port", "uri"):
        expected = getattr(cfg, f"stt_ws_{name}")
        assert snap.stt_ws[name].value == (
            None if expected in (None, "") else str(expected)
        )
    assert snap.data_root_cli.value == _real_cli_data_root(dict(os.environ))[0]
    if cfg.stt_service == "websocket":
        target = runtime._resolve_stt_ws_target(
            runtime._ws_env(cfg), warn_on_cleartext=False
        )
        assert snap.endpoint is not None
        assert (
            snap.endpoint.socket_path,
            snap.endpoint.host,
            snap.endpoint.port,
            snap.endpoint.uri,
        ) == (target["socket_path"], target["host"], target["port"], target["uri"])
    else:
        assert snap.endpoint is None
    assert snap.endpoint_error is None


# The CLI data-root state space: every input the CLI rule reads, each with a
# padded and a whitespace-only form where the owners strip, and an unknown
# ``~user`` (``Path.expanduser`` in store raises for it).
_UNKNOWN_USER = "~onoats_no_such_user_xyz"
_ROOT_ONOATS_ENV = (None, "/abs/env", "  /abs/env  ", "   ", "~/envdata", _UNKNOWN_USER)
_ROOT_KODA_ENV = (None, "/abs/koda", "  ", f"{_UNKNOWN_USER}/koda")
_ROOT_XDG_DATA = (None, "/abs/xdg", " ~/xdg ", f"{_UNKNOWN_USER}/xdg")
_ROOT_CONFIG = (
    "no-file",
    "no-key",
    "/abs/cfg",
    "  /abs/cfg  ",
    "   ",
    "",
    "~/cfg",
    "~/cfg ",
    f"{_UNKNOWN_USER}/cfg",
)


def test_cli_data_root_matches_the_real_cli_rule_across_the_state_space(
    clean_env, absent_legacy
):
    config_file = clean_env / ".config" / "onoats" / "config.toml"
    mismatches = []
    cells = raised = 0
    for onoats_env, koda, xdg, cfg in itertools.product(
        _ROOT_ONOATS_ENV, _ROOT_KODA_ENV, _ROOT_XDG_DATA, _ROOT_CONFIG
    ):
        config_file.unlink(missing_ok=True)
        if cfg == "no-key":
            _write_config(clean_env, "[stt]\nservice = 'whisper'\n")
        elif cfg != "no-file":
            _write_config(clean_env, f"[storage]\ndata_dir = {json.dumps(cfg)}\n")
        env = _base_env(clean_env)
        for name, value in (
            ("ONOATS_DATA_DIR", onoats_env),
            ("KODA_DATA_DIR", koda),
            ("XDG_DATA_HOME", xdg),
        ):
            if value is not None:
                env[name] = value
        expected = _real_cli_data_root(env)
        snap = effective.resolve_effective(env, legacy_socket=absent_legacy)
        failed = [e for e in snap.errors if e["where"] == "data_root.cli"]
        got = (
            (None, False)
            if failed
            else (snap.data_root_cli.value, snap.legacy_env_used)
        )
        cells += 1
        raised += expected[0] is None
        if got != expected:
            mismatches.append(((onoats_env, koda, xdg, cfg), got, expected))
    assert cells == 6 * 4 * 4 * 9
    assert raised > 0
    assert mismatches == []


def test_config_decides_data_root_cli_iff_the_cli_reads_the_config(
    clean_env, absent_legacy, monkeypatch
):
    """The flag status_json uses to keep a caller config failure is true exactly
    when the CLI's own data-root step consults config.toml."""
    real_load = onoats_config.load_config
    reads = []
    monkeypatch.setattr(
        onoats_config, "load_config", lambda *a, **k: reads.append(1) or real_load()
    )
    _write_config(clean_env, '[storage]\ndata_dir = "/abs/cfg"\n')
    seen = set()
    for onoats_env, koda, xdg in itertools.product(
        _ROOT_ONOATS_ENV, _ROOT_KODA_ENV, _ROOT_XDG_DATA
    ):
        env = _base_env(clean_env)
        for name, value in (
            ("ONOATS_DATA_DIR", onoats_env),
            ("KODA_DATA_DIR", koda),
            ("XDG_DATA_HOME", xdg),
        ):
            if value is not None:
                env[name] = value
        reads.clear()
        with effective.swapped_environ(env):
            cli._apply_config_data_dir()
        snap = effective.resolve_effective(env, legacy_socket=absent_legacy)
        assert snap.config_decides_data_root_cli is bool(reads), (onoats_env, koda, xdg)
        seen.add(bool(reads))
    assert seen == {True, False}


_ENDPOINT_ENV_EXTRA = {
    "default-socket": {"STT_SERVICE": "websocket", "STT_WS_DEFAULT_SOCKET": "~/d.sock"},
    "padded": {"STT_SERVICE": "websocket", "STT_WS_HOST": " h ", "STT_WS_PORT": " 9 "},
    "lone-host": {"STT_SERVICE": "websocket", "STT_WS_HOST": "h"},
    "bad-port": {"STT_SERVICE": "websocket", "STT_WS_PORT": "x"},
}


@pytest.mark.parametrize("config_name", list(_CONFIG_STATES))
@pytest.mark.parametrize("env_name", list(_ENDPOINT_ENV_EXTRA))
def test_endpoint_matches_the_real_runtime_resolver(
    config_name, env_name, clean_env, monkeypatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(clean_env / ".config"))
    if _CONFIG_STATES[config_name] is not None:
        _write_config(clean_env, _CONFIG_STATES[config_name])
    for key, value in _ENDPOINT_ENV_EXTRA[env_name].items():
        monkeypatch.setenv(key, value)

    snap = effective.resolve_effective(dict(os.environ))
    cfg = onoats_config.load_config()
    try:
        target = runtime._resolve_stt_ws_target(
            runtime._ws_env(cfg), warn_on_cleartext=False
        )
    except Exception:
        assert snap.endpoint is None and snap.endpoint_error is not None
        return
    assert snap.endpoint_error is None
    assert snap.endpoint is not None
    assert (
        snap.endpoint.socket_path,
        snap.endpoint.host,
        snap.endpoint.port,
        snap.endpoint.uri,
    ) == (target["socket_path"], target["host"], target["port"], target["uri"])


def test_endpoint_selection_sees_every_env_key_the_runtime_sees(
    clean_env, monkeypatch, absent_legacy
):
    import stt_server.client

    real = stt_server.client.resolve_endpoint_from_env

    def reads_a_new_key(env):
        resolved = real(env)
        if env.get("STT_WS_FUTURE_HOST"):
            resolved = {**resolved, "host": env["STT_WS_FUTURE_HOST"], "port": 1}
        return resolved

    monkeypatch.setattr(stt_server.client, "resolve_endpoint_from_env", reads_a_new_key)
    monkeypatch.setenv("STT_SERVICE", "websocket")
    monkeypatch.setenv("STT_WS_FUTURE_HOST", "future")
    snap = effective.resolve_effective(dict(os.environ), legacy_socket=absent_legacy)
    target = runtime._resolve_stt_ws_target(
        runtime._ws_env(onoats_config.load_config()), warn_on_cleartext=False
    )
    assert target["host"] == "future"
    assert snap.endpoint is not None and snap.endpoint.host == "future"


def test_unexpandable_xdg_config_home_is_an_error_not_a_raise(clean_env, absent_legacy):
    snap = _resolve(clean_env, absent_legacy, XDG_CONFIG_HOME="~nosuchuserxyz/c")
    assert snap.config_path == effective.Resolved(
        str(clean_env / ".config" / "onoats" / "config.toml"), "default"
    )
    assert [e["where"] for e in snap.errors] == ["config_path"]
    assert snap.stt_service == effective.Resolved("whisper", "default")


def test_sources_distinguish_env_config_and_default(
    clean_env, monkeypatch, absent_legacy
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(clean_env / ".config"))
    cfg_path = _write_config(
        clean_env,
        '[stt]\nservice = "websocket"\nws_host = "cfghost"\n[categories]\nset = ["a"]\n',
    )
    env = dict(os.environ, STT_WS_HOST="envhost")
    snap = effective.resolve_effective(env, legacy_socket=absent_legacy)
    assert snap.config_path == effective.Resolved(str(cfg_path), "env:XDG_CONFIG_HOME")
    assert snap.stt_service.source == f"config:{cfg_path}[stt.service]"
    assert snap.category_set == effective.Resolved(
        ("a", "uncategorized"), f"config:{cfg_path}[categories.set]"
    )
    assert snap.stt_ws["host"] == effective.Resolved("envhost", "env:STT_WS_HOST")
    assert snap.stt_ws["port"] == effective.Resolved(None, "default")


@pytest.mark.parametrize(
    ("line", "env_value", "expected_value", "from_config"),
    [
        # Falsy values OnoatsConfig.stt_service replaces with the built-in default.
        ("service = false", None, "whisper", False),
        ("service = 0", None, "whisper", False),
        ('service = ""', None, "whisper", False),
        ("service = []", None, "whisper", False),
        ("", None, "whisper", False),
        # Truthy values are used, even when they normalise to "" or the default.
        ('service = "Deepgram"', None, "deepgram", True),
        ('service = "whisper"', None, "whisper", True),
        ('service = "  "', None, "", True),
        ("service = 1", None, "1", True),
        # The env var wins over any config value.
        ("service = false", "websocket", "websocket", False),
        ('service = "deepgram"', "websocket", "websocket", False),
    ],
)
def test_stt_service_source_names_the_input_whose_value_is_used(
    clean_env, monkeypatch, absent_legacy, line, env_value, expected_value, from_config
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(clean_env / ".config"))
    cfg_path = _write_config(clean_env, f"[stt]\n{line}\n")
    env = dict(os.environ)
    if env_value is not None:
        env["STT_SERVICE"] = env_value
    snap = effective.resolve_effective(env, legacy_socket=absent_legacy)
    with effective.swapped_environ(env):
        real = onoats_config.OnoatsConfig(raw=tomllib.loads(f"[stt]\n{line}\n"))
        assert real.stt_service == expected_value
    # What the recorder refuses is an error, and shown without its value.
    known = expected_value in onoats_config.KNOWN_STT_SERVICES
    assert snap.stt_service.value == (expected_value if known else "unknown")
    if env_value is not None:
        expected_source = "env:STT_SERVICE"
    elif from_config:
        expected_source = f"config:{cfg_path}[stt.service]"
    else:
        expected_source = "default"
    assert snap.stt_service.source == expected_source
    assert [e["where"] for e in snap.errors] == ([] if known else ["stt.service"])


@pytest.mark.parametrize(
    ("section", "wheres"),
    [
        (
            "stt",
            {"stt.service"}
            | {f"stt.ws_{n}" for n in ("socket", "host", "port", "uri")},
        ),
        ("categories", {"category_set"}),
        ("storage", {"data_root.cli"}),
        ("audio", set()),
        ("speakers", set()),
        ("devices", set()),
        ("tuning", set()),
    ],
)
def test_a_section_that_is_not_a_table_is_reported_where_the_contract_page_says(
    clean_env, absent_legacy, section, wheres
):
    _write_config(clean_env, f"{section} = 'x'\n")
    snap = _resolve(clean_env, absent_legacy)
    assert {e["where"] for e in snap.errors} == wheres
    reason = f"{section} in config.toml is not a [{section}] table"
    assert {e["reason"] for e in snap.errors} == ({reason} if wheres else set())


@pytest.mark.parametrize("env_cats", [None, " ", " , ", "Seminars"])
@pytest.mark.parametrize(
    "section",
    ["", "categories = 'x'\n", "categories = 7\n", "[[categories]]\nset = ['a']\n"]
    + ["[categories]\nset = 'a'\n", "[categories]\nset = ['a']\n"],
)
def test_the_category_set_and_its_source_follow_the_recorders_rule(
    clean_env, absent_legacy, section, env_cats
):
    """[categories] absent, no table, or a table x ONOATS_CATEGORIES."""
    path = _write_config(clean_env, section)
    env = {} if env_cats is None else {"ONOATS_CATEGORIES": env_cats}
    snap = _resolve(clean_env, absent_legacy, **env)
    errors = [e for e in snap.errors if e["where"] == "category_set"]

    default = ("uncategorized",)
    from_file = not (env_cats or "").strip()
    if from_file and section.startswith(("categories", "[[")):
        assert snap.category_set == effective.Resolved(default, "default")
        assert [e["reason"] for e in errors] == [
            "categories in config.toml is not a [categories] table"
        ]
        return
    assert errors == []
    if env_cats == "Seminars":
        want = effective.Resolved(("seminars", *default), "env:ONOATS_CATEGORIES")
    elif from_file and section.endswith("['a']\n"):
        source = f"config:{path}[categories.set]"
        want = effective.Resolved(("a", *default), source)
    else:
        want = effective.Resolved(default, "default")
    assert snap.category_set == want


@pytest.mark.parametrize("value", ["'SECRET'", "7", "[1]"])
@pytest.mark.parametrize("section", onoats_config.TABLE_SECTIONS)
def test_a_section_that_is_no_table_is_named_in_the_errors(
    clean_env, absent_legacy, section, value
):
    _write_config(clean_env, f"{section} = {value}\n")
    snap = _resolve(clean_env, absent_legacy)
    reported = {"storage", "stt", "categories"}  # the others are not in the report
    assert {e["reason"] for e in snap.errors} == (
        {f"{section} in config.toml is not a [{section}] table"}
        if section in reported
        else set()
    )


def test_config_path_default_source_uses_home(clean_env, absent_legacy):
    snap = _resolve(clean_env, absent_legacy)
    assert snap.config_path == effective.Resolved(
        str(clean_env / ".config" / "onoats" / "config.toml"), "default"
    )
    assert snap.stt_service == effective.Resolved("whisper", "default")
    assert snap.category_set == effective.Resolved(("uncategorized",), "default")


def test_category_set_env_blank_keeps_default_source(clean_env, absent_legacy):
    snap = _resolve(clean_env, absent_legacy, ONOATS_CATEGORIES=" , ")
    assert snap.category_set == effective.Resolved(("uncategorized",), "default")


# ---------------------------------------------------------------------------
# CLI data root
# ---------------------------------------------------------------------------


def test_cli_root_default(clean_env, absent_legacy):
    snap = _resolve(clean_env, absent_legacy)
    assert snap.data_root_cli == effective.Resolved(
        str(clean_env / ".local" / "share" / "onoats"), "default"
    )
    assert snap.legacy_env_used is False


def test_cli_root_xdg_data_home(clean_env, absent_legacy, tmp_path):
    snap = _resolve(clean_env, absent_legacy, XDG_DATA_HOME=str(tmp_path / "xdg"))
    assert snap.data_root_cli == effective.Resolved(
        str(tmp_path / "xdg" / "onoats"), "env:XDG_DATA_HOME"
    )
    assert snap.legacy_env_used is False


def test_cli_root_koda_env_is_legacy(clean_env, absent_legacy, tmp_path):
    snap = _resolve(
        clean_env,
        absent_legacy,
        KODA_DATA_DIR=str(tmp_path / "koda"),
        XDG_DATA_HOME=str(tmp_path / "xdg"),
    )
    assert snap.data_root_cli == effective.Resolved(
        str(tmp_path / "koda"), "env:KODA_DATA_DIR (legacy)"
    )
    assert snap.legacy_env_used is True


def test_cli_root_onoats_env_beats_everything(clean_env, absent_legacy, tmp_path):
    _write_config(clean_env, f'[storage]\ndata_dir = "{tmp_path / "cfg"}"\n')
    snap = _resolve(
        clean_env,
        absent_legacy,
        ONOATS_DATA_DIR=str(tmp_path / "env"),
        KODA_DATA_DIR=str(tmp_path / "koda"),
    )
    assert snap.data_root_cli == effective.Resolved(
        str(tmp_path / "env"), "env:ONOATS_DATA_DIR"
    )
    assert snap.legacy_env_used is False


def test_cli_root_config_only_keeps_a_config_source(clean_env, absent_legacy, tmp_path):
    cfg_path = _write_config(clean_env, f'[storage]\ndata_dir = "{tmp_path / "cfg"}"\n')
    snap = _resolve(clean_env, absent_legacy)
    assert snap.data_root_cli == effective.Resolved(
        str(tmp_path / "cfg"), f"config:{cfg_path}[storage.data_dir]"
    )
    assert snap.legacy_env_used is False


def test_cli_root_config_beats_koda_and_xdg(clean_env, absent_legacy, tmp_path):
    cfg_path = _write_config(clean_env, f'[storage]\ndata_dir = "{tmp_path / "cfg"}"\n')
    snap = _resolve(
        clean_env,
        absent_legacy,
        KODA_DATA_DIR=str(tmp_path / "koda"),
        XDG_DATA_HOME=str(tmp_path / "xdg"),
    )
    assert snap.data_root_cli.source == f"config:{cfg_path}[storage.data_dir]"
    assert snap.legacy_env_used is False


def test_cli_root_expands_tilde_against_env_home_and_normalises(
    clean_env, absent_legacy
):
    snap = _resolve(clean_env, absent_legacy, ONOATS_DATA_DIR="~/a/../b/")
    assert snap.data_root_cli.value == str(clean_env / "b")


# ---------------------------------------------------------------------------
# Errors, fallbacks, endpoint
# ---------------------------------------------------------------------------


def test_invalid_toml_is_recorded_and_defaults_are_used(clean_env, absent_legacy):
    _write_config(clean_env, "this is = = not toml [")
    snap = _resolve(clean_env, absent_legacy)
    assert [e["where"] for e in snap.errors] == ["config"]
    assert snap.errors[0]["reason"]
    assert snap.stt_service == effective.Resolved("whisper", "default")
    assert snap.category_set == effective.Resolved(("uncategorized",), "default")
    assert snap.endpoint is None
    assert snap.endpoint_error is None


def test_deeply_nested_config_is_recorded_not_raised(clean_env, absent_legacy):
    _write_config(clean_env, "a = " + "[" * 5000 + "]" * 5000 + "\n")
    snap = _resolve(clean_env, absent_legacy)
    assert [e["where"] for e in snap.errors] == ["config"]
    assert snap.stt_service == effective.Resolved("whisper", "default")


def test_non_utf8_config_is_recorded_not_raised(clean_env, absent_legacy):
    path = _write_config(clean_env, "")
    path.write_bytes(b'[stt]\nservice = "\xff"\n')
    snap = _resolve(clean_env, absent_legacy)
    assert [e["where"] for e in snap.errors] == ["config"]
    assert snap.stt_service == effective.Resolved("whisper", "default")


def test_config_path_is_absolute_and_lexical_for_a_relative_xdg_home(
    clean_env, absent_legacy, monkeypatch
):
    monkeypatch.chdir(clean_env)
    snap = _resolve(clean_env, absent_legacy, XDG_CONFIG_HOME="a/../cfg/")
    assert snap.config_path == effective.Resolved(
        str(clean_env / "cfg" / "onoats" / "config.toml"), "env:XDG_CONFIG_HOME"
    )


def test_non_numeric_ws_port_gives_a_redacted_endpoint_error(clean_env, absent_legacy):
    snap = _resolve(
        clean_env,
        absent_legacy,
        STT_SERVICE="websocket",
        STT_WS_PORT="ws://user:hunter2@host:1/",
    )
    assert snap.endpoint is None
    assert snap.endpoint_error
    assert "hunter2" not in snap.endpoint_error
    assert snap.errors == ()


def test_non_numeric_config_port_also_gives_endpoint_error(clean_env, absent_legacy):
    _write_config(clean_env, '[stt]\nservice = "websocket"\nws_port = "abc"\n')
    snap = _resolve(clean_env, absent_legacy)
    assert snap.endpoint is None
    assert snap.endpoint_error


@pytest.mark.parametrize("service", [None, "whisper", "deepgram"])
def test_endpoint_is_none_unless_service_is_websocket(
    clean_env, absent_legacy, service
):
    env = {"STT_SERVICE": service} if service else {}
    snap = _resolve(clean_env, absent_legacy, **env)
    assert snap.endpoint is None
    assert snap.endpoint_error is None


def test_non_numeric_port_ignored_when_service_is_not_websocket(
    clean_env, absent_legacy
):
    snap = _resolve(clean_env, absent_legacy, STT_WS_PORT="abc")
    assert snap.endpoint is None
    assert snap.endpoint_error is None


def test_websocket_endpoint_layers_config_values_under_env(clean_env, absent_legacy):
    _write_config(
        clean_env,
        '[stt]\nservice = "websocket"\nws_host = "cfghost"\nws_port = 9001\n',
    )
    snap = _resolve(clean_env, absent_legacy)
    assert snap.endpoint == endpoint.EndpointSelection(
        None, "cfghost", 9001, None, "explicit"
    )
    assert snap.stt_ws["port"].value == "9001"
    assert endpoint.endpoint_kind(snap.endpoint) == "tcp"


def test_websocket_default_endpoint_uses_live_legacy_socket(clean_env):
    short = tempfile.mkdtemp(prefix="oe")
    sock_path = os.path.join(short, "s.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    try:
        snap = effective.resolve_effective(
            _base_env(clean_env, STT_SERVICE="websocket"), legacy_socket=sock_path
        )
        assert snap.endpoint.origin == "legacy-socket"
        assert snap.endpoint.socket_path == sock_path
    finally:
        server.close()
        os.unlink(sock_path)
        os.rmdir(short)


def test_websocket_default_socket_env_is_honoured(clean_env, absent_legacy):
    snap = _resolve(
        clean_env,
        absent_legacy,
        STT_SERVICE="websocket",
        STT_WS_DEFAULT_SOCKET="~/d.sock",
    )
    assert snap.endpoint.origin == "default-socket"
    assert snap.endpoint.socket_path == str(clean_env / "d.sock")


# ---------------------------------------------------------------------------
# read_app_config_value
# ---------------------------------------------------------------------------

_read = effective.read_app_config_value


def test_read_value_plain_and_double_quoted():
    assert _read('[storage]\ndata_dir = "/a b"\n', "storage", "data_dir") == "/a b"
    assert _read("[storage]\ndata_dir = /plain\n", "storage", "data_dir") == "/plain"


def test_read_value_single_quoted_literal_keeps_its_quotes():
    assert _read("[storage]\ndata_dir = '/x'\n", "storage", "data_dir") == "'/x'"


def test_read_value_empty_is_none():
    assert _read("[storage]\ndata_dir =\n", "storage", "data_dir") is None
    assert _read('[storage]\ndata_dir = ""\n', "storage", "data_dir") is None


def test_read_value_unterminated_quote_is_none():
    assert _read('[storage]\ndata_dir = "/x\n', "storage", "data_dir") is None


def test_read_value_trailing_comment_is_cut_for_bare_values():
    assert _read("[storage]\ndata_dir = /x  # note\n", "storage", "data_dir") == "/x"
    assert _read("[storage]\ndata_dir = # only\n", "storage", "data_dir") is None


def test_read_value_quoted_value_keeps_hash_and_ignores_trailing_comment():
    text = '[storage]\ndata_dir = "/a#b" # c\n'
    assert _read(text, "storage", "data_dir") == "/a#b"


def test_read_value_crlf_line_endings():
    assert _read('[storage]\r\ndata_dir = "/x"\r\n', "storage", "data_dir") == "/x"
    assert _read("[storage]\r\ndata_dir = /y\r\n", "storage", "data_dir") == "/y"


def test_read_value_escaped_quote_and_backslash():
    assert _read('[s]\nk = "a\\"b"\n', "s", "k") == 'a"b'
    assert _read('[s]\nk = "a\\\\b"\n', "s", "k") == "a\\b"


def test_read_value_first_matching_key_wins():
    assert _read("[s]\nk = one\nk = two\n", "s", "k") == "one"


def test_read_value_first_matching_key_wins_even_if_empty():
    assert _read("[s]\nk =\nk = two\n", "s", "k") is None


def test_read_value_section_header_whitespace_is_trimmed():
    assert _read("  [ storage ]  \ndata_dir = /x\n", "storage", "data_dir") == "/x"


def test_read_value_other_sections_and_comments_are_ignored():
    text = "[other]\nk = no\n[s]\n# k = commented\nk = yes\n"
    assert _read(text, "s", "k") == "yes"
    assert _read("k = top\n[s]\nj = 1\n", "s", "k") is None


def test_read_value_key_must_match_exactly():
    assert _read("[s]\nkk = 1\n", "s", "k") is None
    assert _read("[s]\n  k   =   v  \n", "s", "k") == "v"


# ---------------------------------------------------------------------------
# app_home / app_config_path / app_data_root
# ---------------------------------------------------------------------------


def test_app_home_is_the_user_database_home_not_env_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    assert effective.app_home() == pwd.getpwuid(os.getuid()).pw_dir


def test_app_config_path(home):
    assert effective.app_config_path(str(home)) == effective.Resolved(
        str(home / ".config" / "onoats" / "config.toml"), "app-default"
    )


def test_app_data_root_default_when_no_config(home):
    root, note = effective.app_data_root(str(home))
    assert root == effective.Resolved(
        str(home / ".local" / "share" / "onoats"), "app-default"
    )
    assert note is None


def test_app_data_root_from_config(home, tmp_path):
    cfg = _write_config(home, f'[storage]\ndata_dir = "{tmp_path / "d"}"\n')
    root, note = effective.app_data_root(str(home))
    assert root == effective.Resolved(
        str(tmp_path / "d"), f"config:{cfg}[storage.data_dir]"
    )
    assert note is None


def test_app_data_root_expands_tilde_against_pwd_home_not_env_home(
    home, tmp_path, monkeypatch
):
    other = tmp_path / "env-home"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    monkeypatch.setattr(effective, "app_home", lambda: str(home))
    _write_config(home, '[storage]\ndata_dir = "~/data"\n')
    root, _ = effective.app_data_root()
    assert root.value == str(home / "data")


def test_app_data_root_ignores_env_xdg_and_koda(home, tmp_path, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path / "env"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("KODA_DATA_DIR", str(tmp_path / "koda"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdgconf"))
    root, note = effective.app_data_root(str(home))
    assert root == effective.Resolved(
        str(home / ".local" / "share" / "onoats"), "app-default"
    )
    assert note is None


def test_app_data_root_single_quoted_value_keeps_quotes(home):
    _write_config(home, "[storage]\ndata_dir = '/x'\n")
    root, _ = effective.app_data_root(str(home))
    assert root.value == os.path.abspath("'/x'")


def test_app_data_root_oversized_config_falls_back_with_note(home):
    _write_config(
        home,
        '[storage]\ndata_dir = "/big"\n' + "#" * (effective.MAX_CONFIG_BYTES + 1),
    )
    root, note = effective.app_data_root(str(home))
    assert root.source == "app-default"
    assert note and "too large" in note


def test_app_data_root_non_regular_config_falls_back_with_note(home):
    path = home / ".config" / "onoats" / "config.toml"
    path.mkdir(parents=True)
    root, note = effective.app_data_root(str(home))
    assert root.source == "app-default"
    assert note and "not a regular file" in note


def test_app_data_root_fifo_config_does_not_block(home):
    path = home / ".config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    root, note = effective.app_data_root(str(home))
    assert root.source == "app-default"
    assert note


def test_app_data_root_invalid_utf8_config_falls_back_with_note(home):
    path = home / ".config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'[storage]\ndata_dir = "\xff\xfe"\n')
    root, note = effective.app_data_root(str(home))
    assert root.source == "app-default"
    assert note and "UTF-8" in note


def test_app_data_root_config_without_the_key_has_no_note(home):
    _write_config(home, "[other]\nx = 1\n")
    root, note = effective.app_data_root(str(home))
    assert root.source == "app-default"
    assert note is None


# ---------------------------------------------------------------------------
# normalize_path
# ---------------------------------------------------------------------------


def test_normalize_path_uses_supplied_home_for_tilde():
    assert effective.normalize_path("~/x", "/h") == "/h/x"
    assert effective.normalize_path("~", "/h") == "/h"


def test_normalize_path_is_lexical_and_does_not_resolve_symlinks(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert effective.normalize_path(str(link / "sub" / "..")) == str(link)


def test_normalize_path_without_home_uses_env_home(monkeypatch):
    monkeypatch.setenv("HOME", "/envhome")
    assert effective.normalize_path("~/x") == "/envhome/x"


def test_normalize_path_makes_relative_absolute():
    assert os.path.isabs(effective.normalize_path("rel/p"))
