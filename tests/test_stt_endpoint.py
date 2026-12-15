"""``onoats.stt.endpoint``: the one STT endpoint-selection implementation.

The reference functions below are verbatim copies of the pre-extraction logic
in ``runtime._ws_env`` / ``runtime._resolve_stt_ws_target``; the parity tests
pin that recorder behaviour did not change.
"""

from __future__ import annotations

import itertools
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest
from onoats import runtime
from onoats.stt import endpoint
from stt_server.client import resolve_endpoint_from_env


def _old_ws_env(base, cfg_socket, cfg_host, cfg_port, cfg_uri):
    env = dict(base)
    if cfg_socket:
        env["STT_WS_SOCKET"] = os.path.expanduser(str(cfg_socket))
    if cfg_host:
        env["STT_WS_HOST"] = str(cfg_host)
    if cfg_port:
        env["STT_WS_PORT"] = str(cfg_port)
    if cfg_uri:
        env["STT_WS_URI"] = str(cfg_uri)
    return env


def _old_select(env, legacy_socket_raw):
    resolved = resolve_endpoint_from_env(env)
    socket_path = resolved["socket_path"]
    host = resolved["host"]
    port = resolved["port"]
    uri = resolved["uri"]
    if not (socket_path or host or port is not None or uri):
        default_socket = env.get("STT_WS_DEFAULT_SOCKET")
        legacy = os.path.expanduser(legacy_socket_raw)
        if default_socket:
            socket_path = os.path.expanduser(default_socket)
        elif Path(legacy).is_socket():
            socket_path = legacy
        else:
            host, port = "127.0.0.1", 9565
    return {"socket_path": socket_path, "host": host, "port": port, "uri": uri}


@pytest.fixture
def short_dir():
    # AF_UNIX paths are capped near 104 bytes on macOS; pytest's tmp_path can exceed it.
    path = tempfile.mkdtemp(prefix="oe")
    yield Path(path)
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def legacy_states(short_dir):
    sock_path = short_dir / "live.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    file_path = short_dir / "regular.sock"
    file_path.write_text("not a socket")
    yield {
        "absent": str(short_dir / "absent.sock"),
        "socket": str(sock_path),
        "regular-file": str(file_path),
    }
    server.close()


# ---------------------------------------------------------------------------
# layer_ws_env
# ---------------------------------------------------------------------------


def test_layer_ws_env_falsy_values_are_skipped():
    base = {"STT_WS_HOST": "h", "OTHER": "x"}
    out = endpoint.layer_ws_env(base, socket="", host=None, port=0, uri="")
    assert out == base


def test_layer_ws_env_returns_a_copy():
    base = {"A": "1"}
    out = endpoint.layer_ws_env(base, host="h")
    assert out is not base
    assert base == {"A": "1"}
    assert out == {"A": "1", "STT_WS_HOST": "h"}


def test_layer_ws_env_expands_socket_tilde_and_stringifies_port(monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    out = endpoint.layer_ws_env(
        {}, socket="~/s.sock", host="h", port=9000, uri="ws://x/"
    )
    assert out["STT_WS_SOCKET"] == "/home/someone/s.sock"
    assert out["STT_WS_PORT"] == "9000"
    assert isinstance(out["STT_WS_PORT"], str)
    assert out["STT_WS_HOST"] == "h"
    assert out["STT_WS_URI"] == "ws://x/"


def test_layer_ws_env_stringifies_non_str_socket_and_uri(tmp_path):
    out = endpoint.layer_ws_env({}, socket=tmp_path / "s", uri=123)
    assert out["STT_WS_SOCKET"] == str(tmp_path / "s")
    assert out["STT_WS_URI"] == "123"


_LAYER_VALUES = [None, "", "a", "~/b", 0, 7]


@pytest.mark.parametrize(
    "values", list(itertools.product(_LAYER_VALUES, repeat=4)), ids=str
)
def test_layer_ws_env_matches_old_runtime_ws_env(values, monkeypatch):
    monkeypatch.setenv("HOME", "/h")
    base = {"STT_WS_HOST": "from-env", "KEEP": "1"}
    new = endpoint.layer_ws_env(
        base, socket=values[0], host=values[1], port=values[2], uri=values[3]
    )
    assert new == _old_ws_env(base, *values)


def test_runtime_ws_env_routes_through_layer_ws_env(monkeypatch):
    monkeypatch.setenv("STT_WS_URI", "ws://env/")
    monkeypatch.setenv("HOME", "/h")

    class Cfg:
        stt_ws_socket = "~/s"
        stt_ws_host = "h"
        stt_ws_port = 9
        stt_ws_uri = None

    got = runtime._ws_env(Cfg())
    assert got["STT_WS_SOCKET"] == "/h/s"
    assert got["STT_WS_PORT"] == "9"
    assert got["STT_WS_URI"] == "ws://env/"
    assert "STT_WS_HOST" in got


# ---------------------------------------------------------------------------
# select_endpoint
# ---------------------------------------------------------------------------

_ENV_STATES = {
    "empty": {},
    "lone-port": {"STT_WS_PORT": "7000"},
    "lone-host": {"STT_WS_HOST": "box"},
    "host-port": {"STT_WS_HOST": "box", "STT_WS_PORT": "7000"},
    "socket": {"STT_WS_SOCKET": "/x/y.sock"},
    "socket-with-port": {"STT_WS_SOCKET": "/x/y.sock", "STT_WS_PORT": "7000"},
    "uri": {"STT_WS_URI": "ws://u:1/"},
    "uri-over-all": {
        "STT_WS_URI": "ws://u:1/",
        "STT_WS_SOCKET": "/x/y.sock",
        "STT_WS_HOST": "h",
        "STT_WS_PORT": "7000",
    },
    "default-socket": {"STT_WS_DEFAULT_SOCKET": "/d/d.sock"},
    "default-socket-and-lone-port": {
        "STT_WS_DEFAULT_SOCKET": "/d/d.sock",
        "STT_WS_PORT": "7000",
    },
    "blank-values": {"STT_WS_HOST": "  ", "STT_WS_PORT": ""},
}


@pytest.mark.parametrize("legacy_state", ["absent", "socket", "regular-file"])
@pytest.mark.parametrize("env_name", list(_ENV_STATES))
def test_select_endpoint_matches_old_recorder_resolution(
    env_name, legacy_state, legacy_states
):
    env = _ENV_STATES[env_name]
    legacy = legacy_states[legacy_state]
    old = _old_select(env, legacy)
    sel = endpoint.select_endpoint(env, legacy_socket=legacy)
    assert {
        "socket_path": sel.socket_path,
        "host": sel.host,
        "port": sel.port,
        "uri": sel.uri,
    } == old


@pytest.mark.parametrize("legacy_state", ["absent", "socket", "regular-file"])
@pytest.mark.parametrize("env_name", list(_ENV_STATES))
def test_recorder_resolve_target_matches_select_endpoint(
    env_name, legacy_state, legacy_states, monkeypatch
):
    env = _ENV_STATES[env_name]
    legacy = legacy_states[legacy_state]
    monkeypatch.setattr(runtime, "_LEGACY_STT_WS_SOCKET", legacy)
    target = runtime._resolve_stt_ws_target(env, warn_on_cleartext=False)
    sel = endpoint.select_endpoint(env, legacy_socket=legacy)
    assert (target["socket_path"], target["host"], target["port"], target["uri"]) == (
        sel.socket_path,
        sel.host,
        sel.port,
        sel.uri,
    )


def test_lone_port_is_explicit_not_replaced_by_default(legacy_states):
    sel = endpoint.select_endpoint(
        {"STT_WS_PORT": "7000"}, legacy_socket=legacy_states["absent"]
    )
    assert (sel.host, sel.port, sel.origin) == (None, 7000, "explicit")
    assert endpoint.endpoint_kind(sel) == "unresolved"


def test_regular_file_at_legacy_path_is_not_a_socket(legacy_states):
    sel = endpoint.select_endpoint({}, legacy_socket=legacy_states["regular-file"])
    assert sel.origin == "default-tcp"
    assert (sel.host, sel.port) == (endpoint.DEFAULT_HOST, endpoint.DEFAULT_PORT)
    assert sel.socket_path is None


def test_live_legacy_socket_is_preferred_over_default_tcp(legacy_states):
    sel = endpoint.select_endpoint({}, legacy_socket=legacy_states["socket"])
    assert sel.origin == "legacy-socket"
    assert sel.socket_path == legacy_states["socket"]
    assert sel.host is None and sel.port is None


def test_default_socket_beats_live_legacy_socket(legacy_states, monkeypatch):
    monkeypatch.setenv("HOME", "/h")
    sel = endpoint.select_endpoint(
        {"STT_WS_DEFAULT_SOCKET": "~/d.sock"}, legacy_socket=legacy_states["socket"]
    )
    assert sel.origin == "default-socket"
    assert sel.socket_path == "/h/d.sock"


def test_legacy_socket_argument_is_expanded(monkeypatch, short_dir):
    sock_path = short_dir / "l.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    try:
        monkeypatch.setenv("HOME", str(short_dir))
        sel = endpoint.select_endpoint({}, legacy_socket="~/l.sock")
        assert sel.origin == "legacy-socket"
        assert sel.socket_path == str(sock_path)
    finally:
        server.close()


def test_custom_default_host_and_port(legacy_states):
    sel = endpoint.select_endpoint(
        {},
        legacy_socket=legacy_states["absent"],
        default_host="10.0.0.1",
        default_port=1234,
    )
    assert (sel.host, sel.port, sel.origin) == ("10.0.0.1", 1234, "default-tcp")


def test_select_endpoint_never_reads_os_environ(monkeypatch, legacy_states):
    monkeypatch.setenv("STT_WS_URI", "ws://ambient/")
    sel = endpoint.select_endpoint({}, legacy_socket=legacy_states["absent"])
    assert sel.uri is None and sel.origin == "default-tcp"


def test_non_numeric_port_raises_value_error(legacy_states):
    with pytest.raises(ValueError):
        endpoint.select_endpoint(
            {"STT_WS_PORT": "abc"}, legacy_socket=legacy_states["absent"]
        )


def test_runtime_constants_alias_the_endpoint_defaults():
    assert runtime._DEFAULT_STT_WS_HOST == endpoint.DEFAULT_HOST
    assert runtime._DEFAULT_STT_WS_PORT == endpoint.DEFAULT_PORT
    assert runtime._LEGACY_STT_WS_SOCKET == endpoint.DEFAULT_LEGACY_SOCKET


# ---------------------------------------------------------------------------
# endpoint_kind
# ---------------------------------------------------------------------------


def _sel(socket_path=None, host=None, port=None, uri=None):
    return endpoint.EndpointSelection(socket_path, host, port, uri, "explicit")


@pytest.mark.parametrize(
    ("selection", "kind"),
    [
        (_sel(uri="ws://x/", socket_path="/s", host="h", port=1), "uri"),
        (_sel(socket_path="/s", host="h", port=1), "uds"),
        (_sel(host="h", port=1), "tcp"),
        (_sel(host="h", port=0), "tcp"),
        (_sel(port=1), "unresolved"),
        (_sel(host="h"), "unresolved"),
        (_sel(), "unresolved"),
    ],
)
def test_endpoint_kind(selection, kind):
    assert endpoint.endpoint_kind(selection) == kind
