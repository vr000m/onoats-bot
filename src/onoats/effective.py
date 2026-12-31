"""Effective-value resolvers for ``onoats status --json``.

Not a leaf: this module imports ``onoats.config`` and evaluates it under a
temporarily swapped, caller-supplied ``os.environ`` so the report can show what
the recorder (or Onoats.app) would resolve, without refactoring ``OnoatsConfig``.
CLI-only: the swap is process-wide, so never call it from the recorder path or
a program with other threads that read the environment.

Public API
----------
``Resolved``: ``NamedTuple(value, source)``. Sources are ``env:<NAME>``,
``config:<path>[section.key]``, ``default``, ``app-default``,
``env:KODA_DATA_DIR (legacy)``.

``swapped_environ(env)``: context manager. Replaces the ``os.environ`` object
with a plain ``dict(env)`` (the real process environment is not touched) and
restores the original in ``finally``. Serialised by a re-entrant lock.

``resolve_effective(env, *, legacy_socket=DEFAULT_LEGACY_SOCKET) ->
EffectiveSnapshot``: runs every read inside ``swapped_environ(env)`` and returns
a plain frozen snapshot (never an ``OnoatsConfig``); nothing in it reads the
environment later. Never raises: a failed read is listed in ``errors`` and the
value falls back to the built-in default.

``EffectiveSnapshot`` fields: ``config_path`` (``Resolved``, the recorder rule:
``$XDG_CONFIG_HOME/onoats/config.toml``), ``category_set`` (``Resolved``, value a
sorted tuple), ``stt_service`` (``Resolved``, never ``None``; ``whisper`` and
source ``default`` when config cannot be loaded), ``data_root_cli``
(``Resolved``, CLI rule, normalised path), ``legacy_env_used`` (bool, true when
``KODA_DATA_DIR`` decided ``data_root_cli``), ``stt_ws`` (mapping ``socket`` /
``host`` / ``port`` / ``uri`` to ``Resolved`` with a ``str | None`` value; env
over config ``[stt]``), ``endpoint`` (``EndpointSelection | None``; ``None``
unless the effective service is ``websocket``), ``endpoint_error`` (redacted
text when selection raised, else ``None``; callers convert it to ``unresolved``),
``errors`` (tuple of ``{"where", "reason"}`` dicts), ``config_decides_data_root_cli``
(bool, true when no ``ONOATS_DATA_DIR`` outranks config.toml in the CLI rule, so a
config read or parse failure changed ``data_root_cli``).

App-rule helpers (mirror ``RecorderModel.resolveRecorderDirectory`` / ``ConfigStore``):
``app_home()``, ``app_config_path(home=None) -> Resolved``,
``app_data_root(home=None) -> tuple[Resolved, str | None]`` (the second item is
a note when the config could not be used), ``read_app_config_value(text, section,
key) -> str | None`` (the Swift line parser), ``normalize_path(raw, home=None)``
(expanduser + abspath; symlinks not resolved).

``read_bounded_text(path)``: the one strict reader of config.toml, also used by
``onoats model``.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from onoats import config as _config
from onoats._redact import safe_exc_text
from onoats.stt import endpoint as _endpoint

MAX_CONFIG_BYTES = 1 << 20
_LEGACY_DATA_DIR_ENV = "KODA_DATA_DIR"

# ``errors[*].where`` values ``resolve_effective`` emits that a caller matches on.
WHERE_CONFIG = "config"
WHERE_CONFIG_PATH = "config_path"
WHERE_DATA_ROOT_CLI = "data_root.cli"
CONFIG_ERROR_WHERES = (WHERE_CONFIG, WHERE_CONFIG_PATH)

_ENV_LOCK = threading.RLock()


class Resolved(NamedTuple):
    value: Any
    source: str


@dataclass(frozen=True)
class EffectiveSnapshot:
    config_path: Resolved
    category_set: Resolved
    stt_service: Resolved
    data_root_cli: Resolved
    legacy_env_used: bool
    stt_ws: Mapping[str, Resolved]
    endpoint: _endpoint.EndpointSelection | None
    endpoint_error: str | None
    errors: tuple[dict[str, str], ...] = field(default=())
    config_decides_data_root_cli: bool = False


@contextlib.contextmanager
def swapped_environ(env: Mapping[str, str]) -> Iterator[None]:
    with _ENV_LOCK:
        original = os.environ
        os.environ = dict(env)  # type: ignore[assignment]
        try:
            yield
        finally:
            os.environ = original


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def app_home() -> str:
    """Home as Onoats.app sees it: the user database, not ``$HOME``."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        return os.path.expanduser("~")


def normalize_path(raw: str, home: str | None = None) -> str:
    """Expand ``~`` (against ``home`` when given) and make absolute.

    Lexical only (``os.path.abspath``); symlinks are NOT resolved. This is the
    comparison form used for every ``agree`` and for every reported path.
    """
    if home is not None and (raw == "~" or raw.startswith("~/")):
        raw = home + raw[1:]
    else:
        raw = os.path.expanduser(raw)
    return os.path.abspath(raw)


def app_config_path(
    home: str | None = None, *, environment: Mapping[str, str] | None = None
) -> Resolved:
    """The default app config, or the config over a probed app environment."""
    home = app_home() if home is None else home
    env = {} if environment is None else environment
    raw = env.get("XDG_CONFIG_HOME", "").strip()
    recorder_home = env.get("HOME", home)
    base = (
        normalize_path(raw, recorder_home)
        if raw
        else os.path.join(recorder_home, ".config")
    )
    return Resolved(
        os.path.abspath(os.path.join(base, "onoats", "config.toml")),
        "env:XDG_CONFIG_HOME" if raw else "app-default",
    )


# Foundation's ``CharacterSet.whitespaces`` (tab plus Unicode category Zs) and
# ``.whitespacesAndNewlines`` (adds U+000A-U+000D, U+0085, U+2028, U+2029).
# ``str.strip()`` differs: it keeps U+00A0 and the other non-ASCII spaces out of
# ``" \t"`` and strips U+001C-U+001F, which Swift keeps.
SWIFT_WHITESPACES = (
    "\t \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u202f\u205f\u3000"
)
SWIFT_WHITESPACES_AND_NEWLINES = SWIFT_WHITESPACES + "\n\x0b\x0c\r\x85\u2028\u2029"


def _swift_key_path(text: str) -> list[str]:
    """Mirror of ``ConfigStore.keyPath`` (Swift)."""
    names = []
    for part in text.split("."):
        name = part.strip(SWIFT_WHITESPACES)
        if len(name) > 2 and name[0] in "\"'" and name[-1] == name[0]:
            plain = name[1:-1]
            if name[0] == '"' and "\\" in name:
                with contextlib.suppress(ValueError):
                    plain = json.loads(name)
            name = plain
        names.append(name)
    return names


def _swift_header_path(line: str) -> list[str] | None:
    """Mirror of ``ConfigStore.headerPath`` (Swift)."""
    if not line.startswith("["):
        return None
    is_array = line.startswith("[[")
    name, close, rest = line.partition("]]" if is_array else "]")
    rest = rest.strip(SWIFT_WHITESPACES)
    if not close or (rest and not rest.startswith("#")):
        return None
    return ["[["] if is_array else _swift_key_path(name[1:])


def read_app_config_value(text: str, section: str, key: str) -> str | None:
    """Mirror of ``ConfigStore.readValuePresence``/``readValue`` (Swift).

    Not TOML: plain ``[section]`` headers, first matching ``key = value`` line
    (or ``section.key = value`` before any header),
    a double-quoted value with ``\\`` escapes, otherwise the raw text up to a
    ``#``. A single-quoted literal is NOT understood, so ``'x'`` is returned
    with its quotes. An empty or unterminated value returns ``None``, as an
    absent key does. Trimming uses Swift's whitespace sets, and a leading BOM
    is dropped as Foundation's UTF-8 decode drops it.

    Not mirrored: Swift compares grapheme clusters, so a combining mark right
    after ``\\``, ``"``, ``=`` or ``#`` makes that character ordinary text there
    and not here. ``tests/test_native_contract_parity.py`` runs the Swift
    reader over a shared vector table.
    """
    current: list[str] = []
    for raw_line in text.removeprefix("\ufeff").split("\n"):
        line = raw_line.strip(SWIFT_WHITESPACES_AND_NEWLINES)
        header = _swift_header_path(line)
        if header is not None:
            current = header
            continue
        eq = line.find("=")
        if line.startswith("#") or eq < 0:
            continue
        if current + _swift_key_path(line[:eq]) != [section, key]:
            continue
        value = line[eq + 1 :].strip(SWIFT_WHITESPACES)
        if value.startswith('"'):
            body: list[str] = []
            escaped = False
            closed = False
            for ch in value[1:]:
                if escaped:
                    body.append(ch)
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    closed = True
                    break
                else:
                    body.append(ch)
            if not closed:
                return None
            value = "".join(body)
        elif "#" in value:
            value = value[: value.index("#")].strip(SWIFT_WHITESPACES)
        return value or None
    return None


def read_bounded_text(path: str) -> tuple[str | None, str | None]:
    """Bounded no-block read of a regular file (symlinks followed, like the app).

    Returns ``(text, None)``, ``(None, None)`` when absent, or ``(None, reason)``.
    """
    # Windows has neither flag.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"unreadable: {exc.strerror or type(exc).__name__}"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            return None, "unreadable: not a regular file or too large"
        data = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
            if len(data) > MAX_CONFIG_BYTES:
                return None, "unreadable: too large"
    except OSError as exc:
        return None, f"unreadable: {exc.strerror or type(exc).__name__}"
    finally:
        os.close(fd)
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "unreadable: invalid UTF-8"


def app_data_root(
    home: str | None = None, *, environment: Mapping[str, str] | None = None
) -> tuple[Resolved, str | None]:
    """The app rule: config ``[storage].data_dir`` > ``~/.local/share/onoats``.

    Env, ``XDG_DATA_HOME`` and ``KODA_DATA_DIR`` are ignored. Returns the
    resolved root and, when the config file could not be used, a note.
    """
    home = app_home() if home is None else home
    config = app_config_path(home, environment=environment).value
    text, note = read_bounded_text(config)
    if text is not None:
        value = read_app_config_value(text, "storage", "data_dir")
        if value:
            try:
                root = normalize_path(value, home)
            except ValueError as exc:
                # ``expanduser`` raises for a NUL after a ``~user`` prefix.
                note = f"invalid [storage].data_dir: {safe_exc_text(exc)}"
            else:
                return Resolved(root, f"config:{config}[storage.data_dir]"), None
    default = normalize_path(os.path.join(home, ".local", "share", "onoats"))
    return Resolved(default, "app-default"), note


# ---------------------------------------------------------------------------
# Recorder / CLI rules over a supplied environment
# ---------------------------------------------------------------------------


def _cfg_source(
    env_name: str, file_value: Any, path: str, section: str, key: str
) -> str:
    """Provenance label built from ``config._env_or_with_source`` (one owner)."""
    label = _config._env_or_with_source(env_name, file_value)[1]
    if label == "from env":
        return f"env:{env_name}"
    if label == "from config":
        return f"config:{path}[{section}.{key}]"
    return "default"


def _cli_data_root(
    cfg: _config.OnoatsConfig, config_path: str
) -> tuple[Resolved, bool, bool]:
    """CLI rule: ``ONOATS_DATA_DIR`` > config > ``KODA_DATA_DIR`` > XDG > default.

    ``cfg`` is evaluated over the environment as it was before
    ``cli._apply_config_data_dir`` ran, so a config-only value keeps a
    ``config:`` source. Returns ``(root, legacy_used, config_consulted)``.

    Expands ``~`` as ``store`` does (``Path.expanduser``), so an unknown ``~user``
    raises here, as it makes the CLI fail, instead of naming a cwd-relative path.
    """

    def store_path(raw: str) -> str:
        return normalize_path(str(Path(raw).expanduser()))

    env_value = os.environ.get("ONOATS_DATA_DIR", "").strip()
    if env_value:
        return Resolved(store_path(env_value), "env:ONOATS_DATA_DIR"), False, False
    # ``cli._apply_config_data_dir`` exports the raw value and ``store`` strips it,
    # so a padded value names the stripped path and a blank one falls through.
    configured = str(cfg.data_dir or "").strip()
    if configured:
        return (
            Resolved(
                store_path(configured),
                f"config:{config_path}[storage.data_dir]",
            ),
            False,
            True,
        )
    legacy = os.environ.get(_LEGACY_DATA_DIR_ENV, "").strip()
    if legacy:
        return (
            Resolved(store_path(legacy), f"env:{_LEGACY_DATA_DIR_ENV} (legacy)"),
            True,
            True,
        )
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (
            Resolved(
                store_path(os.path.join(xdg, "onoats")),
                "env:XDG_DATA_HOME",
            ),
            False,
            True,
        )
    return (
        Resolved(
            normalize_path(os.path.join("~", ".local", "share", "onoats")), "default"
        ),
        False,
        True,
    )


def _invalid_port(ws_env: Mapping[str, str]) -> bool:
    """True when ``stt_server``'s own ``int()`` of ``STT_WS_PORT`` would raise."""
    raw = (ws_env.get("STT_WS_PORT") or "").strip()
    if not raw:
        return False
    try:
        int(raw)
    except ValueError:
        return True
    return False


def resolve_effective(
    env: Mapping[str, str],
    *,
    legacy_socket: str = _endpoint.DEFAULT_LEGACY_SOCKET,
) -> EffectiveSnapshot:
    errors: list[dict[str, str]] = []

    def note(where: str, exc: BaseException | str) -> None:
        reason = exc if isinstance(exc, str) else safe_exc_text(exc)
        errors.append({"where": where, "reason": reason})

    with swapped_environ(env):
        # Reported in the documented comparison form (absolute, lexical): a relative
        # or ``..``-bearing ``XDG_CONFIG_HOME`` must not leak into the value, the
        # ``config:`` source labels or ``config_path.agree``.
        path_known = True
        try:
            path = normalize_path(str(_config.config_toml_path()))
        except Exception as exc:
            # ``Path.expanduser`` raises for an unknown ``~user`` in
            # ``XDG_CONFIG_HOME``. The recorder could not open any file then, so
            # report the default path and read nothing.
            note(WHERE_CONFIG_PATH, exc)
            path = normalize_path(os.path.join("~", ".config", "onoats", "config.toml"))
            path_known = False
        config_path = Resolved(
            path,
            "env:XDG_CONFIG_HOME"
            if path_known and os.environ.get("XDG_CONFIG_HOME", "").strip()
            else "default",
        )
        raw: dict[str, Any] = {}
        # Bounded, non-blocking read (a FIFO cannot hang the report) that also
        # turns invalid UTF-8 into a reason: ``tomllib.load`` raises
        # ``UnicodeDecodeError`` (a ``ValueError``, not an ``OSError``), which
        # would escape this never-raises function as a traceback.
        text, read_reason = read_bounded_text(path) if path_known else (None, None)
        if read_reason:
            note(WHERE_CONFIG, read_reason)
        elif text is not None:
            try:
                raw = tomllib.loads(text)
            except Exception as exc:
                # Not only ``TOMLDecodeError``: a deeply nested document raises
                # ``RecursionError`` from the recursive parser.
                note(WHERE_CONFIG, exc)
        cfg = _config.OnoatsConfig(raw=raw)

        service = Resolved(_config._DEFAULTS["stt"]["service"], "default")
        try:
            service = Resolved(
                _config.shown_stt_service(cfg.stt_service),
                _cfg_source(
                    "STT_SERVICE",
                    # ``or None`` mirrors the ``or _DEFAULTS`` in
                    # ``OnoatsConfig.stt_service``: a falsy value (false, 0) is
                    # not used, so it must not be reported as the source.
                    cfg.table("stt").get("service") or None,
                    path,
                    "stt",
                    "service",
                ),
            )
            _config.require_known_stt_service(cfg.stt_service)
        except Exception as exc:
            note("stt.service", exc)

        categories = Resolved(tuple(_config._DEFAULTS["categories"]["set"]), "default")
        try:
            cats = sorted(cfg.category_set)
            env_cats = os.environ.get("ONOATS_CATEGORIES", "").strip()
            # As in ``category_set``: with the variable set, the file is not read.
            file_cats = None if env_cats else cfg.table("categories").get("set")
            if env_cats and any(c.strip() for c in env_cats.split(",")):
                src = "env:ONOATS_CATEGORIES"
            elif env_cats:
                src = "default"
            elif isinstance(file_cats, list) and any(str(c).strip() for c in file_cats):
                src = f"config:{path}[categories.set]"
            else:
                src = "default"
            categories = Resolved(tuple(cats), src)
        except Exception as exc:
            note("category_set", exc)

        data_root = Resolved(normalize_path("~/.local/share/onoats"), "default")
        legacy_used = False
        config_decides = False
        try:
            data_root, legacy_used, config_decides = _cli_data_root(cfg, path)
        except Exception as exc:
            note(WHERE_DATA_ROOT_CLI, exc)

        ws: dict[str, Resolved] = {}
        ws_values: dict[str, Any] = {}
        for name, env_name in (
            ("socket", "STT_WS_SOCKET"),
            ("host", "STT_WS_HOST"),
            ("port", "STT_WS_PORT"),
            ("uri", "STT_WS_URI"),
        ):
            try:
                value = getattr(cfg, f"stt_ws_{name}")
                file_value = cfg.table("stt").get(f"ws_{name}")
                source = _cfg_source(env_name, file_value, path, "stt", f"ws_{name}")
                ws_values[name] = value
                ws[name] = Resolved(None if value in (None, "") else str(value), source)
            except Exception as exc:
                note(f"stt.ws_{name}", exc)
                ws[name] = Resolved(None, "default")

        selection = None
        endpoint_error = None
        if service.value == "websocket":
            ws_env: dict[str, str] = {}
            try:
                # Inside the try: ``expanduser`` raises ``ValueError`` for a NUL
                # after a ``~user`` prefix in the socket value.
                ws_env = _endpoint.layer_ws_env(dict(os.environ), **ws_values)
                selection = _endpoint.select_endpoint(
                    ws_env, legacy_socket=legacy_socket
                )
            except Exception as exc:
                # ``int()``'s message quotes the raw port, which may be a
                # misplaced ``user:pass@host``.
                endpoint_error = (
                    "invalid STT_WS_PORT"
                    if _invalid_port(ws_env)
                    else safe_exc_text(exc)
                )

    return EffectiveSnapshot(
        config_path=config_path,
        category_set=categories,
        stt_service=service,
        data_root_cli=data_root,
        legacy_env_used=legacy_used,
        stt_ws=ws,
        endpoint=selection,
        endpoint_error=endpoint_error,
        errors=tuple(errors),
        config_decides_data_root_cli=config_decides,
    )
