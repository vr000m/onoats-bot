"""``onoats.effective``: every reported value has one owner.

``resolve_effective`` is checked against ``OnoatsConfig`` evaluated under the
real process environment, and the app-rule helpers against the Swift line
parser they mirror.
"""

from __future__ import annotations

import os
import pwd
import socket
import tempfile
import tomllib
from pathlib import Path

import pytest
from onoats import config as onoats_config
from onoats import effective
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
    with pytest.raises(RuntimeError):
        with effective.swapped_environ({"A": "1"}):
            raise RuntimeError("boom")
    assert os.environ is original


def test_resolve_effective_restores_environ_when_a_read_raises(
    clean_env, monkeypatch, absent_legacy
):
    original = os.environ
    before = dict(original)

    def boom():
        raise RuntimeError("path read failed")

    monkeypatch.setattr(onoats_config, "config_toml_path", boom)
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
    if cfg.data_dir:
        assert snap.data_root_cli.value == effective.normalize_path(str(cfg.data_dir))
    if cfg.stt_service == "websocket":
        ws_env = endpoint.layer_ws_env(
            {k: os.environ[k] for k in os.environ if k.startswith("STT_WS_")},
            socket=cfg.stt_ws_socket,
            host=cfg.stt_ws_host,
            port=cfg.stt_ws_port,
            uri=cfg.stt_ws_uri,
        )
        assert snap.endpoint == endpoint.select_endpoint(
            ws_env, legacy_socket=absent_legacy
        )
    else:
        assert snap.endpoint is None
    assert snap.endpoint_error is None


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
