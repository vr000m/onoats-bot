"""STT websocket endpoint selection: the one implementation.

A leaf module (no ``onoats`` imports) so ``runtime`` (the recorder) and
``status_json`` (the ``onoats status --json`` report) share a single selection
rule without importing each other. ``stt_server`` is imported lazily inside
:func:`select_endpoint`; importing this module pulls in nothing heavy.

Public API
----------
``select_endpoint(env, *, legacy_socket=DEFAULT_LEGACY_SOCKET,
default_host=DEFAULT_HOST, default_port=DEFAULT_PORT) -> EndpointSelection``

    ``env`` is a caller-supplied mapping (nothing is read from ``os.environ``).
    Precedence: explicit endpoint (``STT_WS_URI`` > ``STT_WS_SOCKET`` >
    ``STT_WS_HOST`` + ``STT_WS_PORT``) > ``STT_WS_DEFAULT_SOCKET`` > a live
    legacy socket at ``legacy_socket`` > ``default_host:default_port``. A lone
    port counts as explicit (an incomplete endpoint the preflight reports), it
    is never replaced by the default. No network I/O; the only filesystem
    access is the ``is_socket()`` probe of ``legacy_socket``. Raises on invalid
    input exactly as ``stt_server.client.resolve_endpoint_from_env`` does (for
    example ``ValueError`` for a non-numeric ``STT_WS_PORT``) and ``ImportError``
    when ``stt_server`` is absent; callers decide how to report that.

``EndpointSelection`` is a NamedTuple ``(socket_path, host, port, uri, origin)``;
``origin`` is one of ``ORIGINS``: ``ORIGIN_EXPLICIT`` (``"explicit"``),
``ORIGIN_DEFAULT_SOCKET`` (``"default-socket"``), ``ORIGIN_LEGACY_SOCKET``
(``"legacy-socket"``), ``ORIGIN_DEFAULT_TCP`` (``"default-tcp"``).

``layer_ws_env(base, *, socket=None, host=None, port=None, uri=None) -> dict``
    Copy of ``base`` with config-file ``[stt]`` ws_* values layered in. The
    caller passes the already env-over-file resolved values (``cfg.stt_ws_*``),
    so assigning them back preserves "env wins". A falsy value is skipped; the
    socket is ``expanduser``-ed; host/port/uri are ``str()``-ed. This is the one
    implementation behind ``runtime._ws_env`` and ``effective.resolve_effective``.

``endpoint_kind(selection) -> "uds" | "tcp" | "uri" | "unresolved"``
    ``uri`` beats ``uds`` beats ``tcp`` (host and port both set); anything else,
    including a lone port or lone host, is ``"unresolved"``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9565
DEFAULT_LEGACY_SOCKET = "~/Library/Caches/pipecat-stt/stt.sock"

ORIGIN_EXPLICIT = "explicit"
ORIGIN_DEFAULT_SOCKET = "default-socket"
ORIGIN_LEGACY_SOCKET = "legacy-socket"
ORIGIN_DEFAULT_TCP = "default-tcp"
ORIGINS = (
    ORIGIN_EXPLICIT,
    ORIGIN_DEFAULT_SOCKET,
    ORIGIN_LEGACY_SOCKET,
    ORIGIN_DEFAULT_TCP,
)


class EndpointSelection(NamedTuple):
    socket_path: str | None
    host: str | None
    port: int | None
    uri: str | None
    origin: str


def select_endpoint(
    env: Mapping[str, str],
    *,
    legacy_socket: str = DEFAULT_LEGACY_SOCKET,
    default_host: str = DEFAULT_HOST,
    default_port: int = DEFAULT_PORT,
) -> EndpointSelection:
    from stt_server.client import resolve_endpoint_from_env

    resolved = resolve_endpoint_from_env(env)
    socket_path = resolved["socket_path"]
    host = resolved["host"]
    port = resolved["port"]
    uri = resolved["uri"]
    origin = ORIGIN_EXPLICIT

    # ``port is None`` matters: a lone port is an incomplete endpoint the
    # preflight reports, not "nothing configured" to be replaced by the default
    # (which would silently ignore the user's port).
    if not (socket_path or host or port is not None or uri):
        default_socket = env.get("STT_WS_DEFAULT_SOCKET")
        legacy = os.path.expanduser(legacy_socket)
        if default_socket:
            socket_path = os.path.expanduser(default_socket)
            origin = ORIGIN_DEFAULT_SOCKET
        elif Path(legacy).is_socket():
            socket_path = legacy
            origin = ORIGIN_LEGACY_SOCKET
        else:
            host, port = default_host, default_port
            origin = ORIGIN_DEFAULT_TCP
    return EndpointSelection(socket_path, host, port, uri, origin)


def endpoint_kind(selection: EndpointSelection) -> str:
    if selection.uri:
        return "uri"
    if selection.socket_path:
        return "uds"
    if selection.host and selection.port is not None:
        return "tcp"
    return "unresolved"


def layer_ws_env(
    base: Mapping[str, str],
    *,
    socket: object = None,
    host: object = None,
    port: object = None,
    uri: object = None,
) -> dict[str, str]:
    env = dict(base)
    if socket:
        env["STT_WS_SOCKET"] = os.path.expanduser(str(socket))
    if host:
        env["STT_WS_HOST"] = str(host)
    if port:
        env["STT_WS_PORT"] = str(port)
    if uri:
        env["STT_WS_URI"] = str(uri)
    return env
