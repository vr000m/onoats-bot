"""``onoats status --json``: one machine-readable report of what onoats would use.

Contract page: ``docs/status-json-contract.md`` (the key table there is pinned to
``CONTRACT_KEYS`` below by ``tests/test_status_json_contract_parity.py``). Read-only,
CLI-only, never raises for a recoverable problem: failures are listed in the
top-level ``errors`` array and the command still exits 0.

Imports ``onoats.effective`` (hence ``onoats.config``) and ``onoats.app_view``; it is
not a leaf. Nothing heavy loads on import: ``stt_server`` is reached only lazily,
through ``onoats.stt.endpoint`` when a websocket endpoint is resolved.

Public API
----------
``build_status(*, liveness, data_dir_flag=None, app_view=False,
pre_apply_env=None) -> dict``: assemble the object. ``pre_apply_env`` is the
process environment as it was BEFORE ``cli.main`` ran ``_apply_config_data_dir()``
(the only source of ``data_root.cli.source``); it defaults to ``os.environ``.
``liveness(data_dir) -> status.Liveness`` is required: its one owner is
``cli._identity_checked_liveness`` (the identity-checked pid helpers live in ``cli``).

``failure_status(exc) -> dict``: the last-resort object when ``build_status``
itself raised: every non-dynamic ``CONTRACT_KEYS`` path the presence rule requires.
Arrays and dynamic (``*``) objects are empty; a fixed-key object keeps every child
key, each ``null`` (or empty, by the same rule); every other value is ``null``, so
an ``object|null`` key is ``null`` and its children are absent. ``errors`` holds one
entry ``{"where": "status_json", "reason": <redacted text>}``.

``render(obj) -> str``: the exact stdout text (one JSON object plus a newline).

Constants (pinned by tests): ``SCHEMA_VERSION``, ``CONTRACT_KEYS`` (dotted key path ->
type text), ``WARNING_BRANCH_KEYS``, ``ENDPOINT_KINDS``, ``ENDPOINT_KEYS``,
``DATA_ROOT_USED``, ``MAX_SESSION_SCAN_ENTRIES``.

Rules: every key is always present (``null`` when there is no value), except the
children of an ``object|null`` key, present exactly when it is an object; every
timestamp is ``{iso, epoch}`` or ``null``; every path is ``~``-expanded, absolute and
lexically normalised (symlinks NOT resolved), and ``agree`` compares paths in that
form. ``--data-dir`` is the exception to ``~`` expansion: it is used as given, as
``status``, ``flush`` and ``stop`` use it, and only made absolute.
``recorder.stopped_at`` and each ``warning_at`` are ``null`` when the status file
records no such time (a record from before the stamps, or a branch with none);
``recorder.stopped_at`` is also ``null`` while the recorder is running.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from onoats import app_view as _app_view
from onoats import effective as _effective
from onoats import status as _status
from onoats._redact import display_uri, safe_exc_text
from onoats.stt import endpoint as _endpoint

# 2: ``view.app_cli_path`` can be null, and its sources are ``defaults`` and ``managed``.
SCHEMA_VERSION = 2

DATA_ROOT_USED = ("cli", "app")
ENDPOINT_KINDS = ("uds", "tcp", "uri", "unresolved")
ENDPOINT_KEYS = ("kind", "path", "host", "port", "display_uri", "source", "reason")

# Every ``errors[*].where`` value the report can carry (from this module and
# ``effective.resolve_effective``). Consumers may match on them.
ERROR_WHERES = (
    "status_json",
    "data_root.app",
    _effective.WHERE_DATA_ROOT_CLI,
    _effective.WHERE_CONFIG,
    _effective.WHERE_CONFIG_PATH,
    "stt.service",
    "stt.ws_socket",
    "stt.ws_host",
    "stt.ws_port",
    "stt.ws_uri",
    "category_set",
    "view.app_cli_path",
    "recorder",
)

# The closed set of warning branch keys: capturer zero-run events
# (``status.CAPTURE_WARNING_BRANCHES``) and the STT recovery branches from
# ``status.stt_branch``.
WARNING_BRANCH_KEYS: tuple[str, ...] = (
    *_status.CAPTURE_WARNING_BRANCHES,
    _status.stt_branch(None),
    _status.stt_branch("mic"),
    _status.stt_branch("system"),
)

MAX_SESSION_SCAN_ENTRIES = 5000

LAUNCHCTL_NOT_REQUESTED = _app_view.LAUNCHCTL_NOT_REQUESTED

# Dotted key path -> type text. ``*`` stands for a dynamic object key. The contract
# page carries the same table; the parity test compares the two.
CONTRACT_KEYS: dict[str, str] = {
    "schema_version": "int",
    "data_root": "object",
    "data_root.cli": "object",
    "data_root.cli.value": "path",
    "data_root.cli.source": "string",
    "data_root.app": "object",
    "data_root.app.value": "path",
    "data_root.app.source": "string",
    "data_root.agree": "bool",
    "data_root.used": "cli|app",
    "data_root.legacy_env_used": "bool",
    "config_path": "object",
    "config_path.app": "object",
    "config_path.app.value": "path",
    "config_path.app.source": "string",
    "config_path.recorder": "object",
    "config_path.recorder.value": "path",
    "config_path.recorder.source": "string",
    "config_path.agree": "bool",
    "category_set": "object",
    "category_set.value": "array<string>",
    "category_set.source": "string",
    "stt": "object",
    "stt.service": "object",
    "stt.service.value": "string",
    "stt.service.source": "string",
    "stt.endpoint": "object",
    "stt.endpoint.kind": "uds|tcp|uri|unresolved",
    "stt.endpoint.path": "path|null",
    "stt.endpoint.host": "string|null",
    "stt.endpoint.port": "int|null",
    "stt.endpoint.display_uri": "string|null",
    "stt.endpoint.source": "string|null",
    "stt.endpoint.reason": "string|null",
    "stt.legacy_socket_present": "bool",
    "recorder": "object",
    "recorder.running": "bool",
    "recorder.pid": "int|null",
    "recorder.stopped_at": "timestamp|null",
    "status_file": "object",
    "status_file.path": "path",
    "status_file.mtime": "timestamp|null",
    "newest_session_file": "object",
    "newest_session_file.value": "object|null",
    "newest_session_file.value.path": "path",
    "newest_session_file.value.mtime": "timestamp",
    "newest_session_file.value.truncated": "bool",
    "newest_session_file.reason": "string|null",
    "warnings": "object",
    "warnings.branches": "object",
    "warnings.branches.*": "object",
    "warnings.branches.*.message": "string",
    "warnings.branches.*.warning_at": "timestamp|null",
    "warnings.branches.*.known": "bool",
    "warnings.unparsed": "string|null",
    "onoats": "object",
    "onoats.version": "string",
    "onoats.commit_id": "string|null",
    "view": "object",
    "view.app_view": "bool",
    "view.env_keys": "array<string>",
    "view.launchctl": "|".join(_app_view.LAUNCHCTL_VOCABULARY),
    "view.shadowed": "array<string>",
    "view.app_cli_path": "object|null",
    "view.app_cli_path.value": "path",
    "view.app_cli_path.source": "defaults|managed",
    "errors": "array<object>",
    "errors.*.where": "string",
    "errors.*.reason": "string",
}

Liveness = Callable[[Path], _status.Liveness]


def render(obj: Mapping[str, Any]) -> str:
    # ASCII-safe on purpose: paths and env values come from ``os.fsdecode`` and may
    # carry lone surrogates, which a strict UTF-8 stdout cannot encode (the command
    # would die with no JSON). ``\uXXXX`` escapes decode to the same values.
    return json.dumps(obj, indent=2) + "\n"


def timestamp(epoch: float | None) -> dict[str, Any] | None:
    """``{iso, epoch}`` (ISO-8601 UTC) or ``None``."""
    if epoch is None:
        return None
    try:
        moment = _dt.datetime.fromtimestamp(float(epoch), tz=_dt.UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return {
        "iso": moment.isoformat().replace("+00:00", "Z"),
        "epoch": float(epoch),
    }


def _pair(
    resolved: _effective.Resolved,
    attribute: Callable[[str], str] = lambda source: source,
) -> dict[str, Any]:
    return {"value": resolved.value, "source": attribute(resolved.source)}


def _launchctl_attribution(
    probe: _app_view.AppViewProbe | None,
) -> Callable[[str], str]:
    """Relabel ``env:<NAME>`` as ``launchctl:<NAME>`` for values launchctl supplied.

    Under ``--app-view`` the resolvers read a plain environment, so they can only
    say ``env:<NAME>``; the probe knows which of those names launchctl (not the
    caller's shell) provided. A consumer told ``env:`` would look in the wrong place.
    """
    names = frozenset(
        key
        for key, origin in (probe.sources if probe else {}).items()
        if origin == "launchctl"
    )

    def attribute(source: str) -> str:
        name = source.removeprefix("env:") if source.startswith("env:") else None
        return f"launchctl:{name}" if name in names else source

    return attribute


def _install_info() -> tuple[str, str | None]:
    """``(version, commit_id)``; ``commit_id`` only from a VCS ``direct_url.json``."""
    from importlib import metadata

    try:
        dist = metadata.distribution("onoats")
    except metadata.PackageNotFoundError:
        return "unknown", None
    version = dist.version or "unknown"
    commit_id: str | None = None
    try:
        raw = dist.read_text("direct_url.json")
        if raw:
            info = json.loads(raw)
            vcs = info.get("vcs_info") if isinstance(info, dict) else None
            commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
            if isinstance(commit, str) and commit:
                commit_id = commit
    except (OSError, ValueError, TypeError, AttributeError):
        commit_id = None
    return version, commit_id


def _no_query(text: str) -> str:
    """Cut ``text`` at its first ``?`` or ``#``.

    ``display_uri`` keeps the query when the port is not numeric
    (``ws://h:bad/?token=X``). This report is meant to be pasted, so it drops
    everything from the first query or fragment delimiter whatever the port.
    """
    cuts = [i for i in (text.find("?"), text.find("#")) if i >= 0]
    return text[: min(cuts)] if cuts else text


def _display_host(host: str) -> str:
    """Drop anything up to the last ``@`` of a bare host.

    ``redact_uri`` only recognises a leading ``user:pass@`` (it leaves ``u@h``
    alone), and no hostname or IP literal can contain ``@``, so everything
    before the last one is userinfo.
    """
    return host.rpartition("@")[2]


_SCHEME_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def _display_uri(uri: str) -> str:
    """``display_uri`` plus a structural userinfo cut, then the query strip.

    ``display_uri`` recognises userinfo only after a well-formed ``scheme://``
    (or as a bare leading ``user:pass@``), so a malformed value such as
    ``ws//u:p@h``, ``/u:p@h`` or ``ws://u/x:p@h`` keeps its credentials.
    Without a ``scheme://`` everything up to the last ``@`` is dropped before
    ``display_uri`` runs, since a password there may contain ``?`` or ``#`` and
    the query strip would otherwise cut inside it. With one, any ``@`` that
    ``display_uri`` leaves ends the userinfo: the text after ``scheme://`` up to
    the last ``@`` is dropped. An ``@`` that really belongs to a path (or to the
    query of a malformed value, or of a URI whose port is not numeric) is
    over-redacted; that is preferred to printing a credential in a report meant
    to be pasted.
    """
    if not _SCHEME_PREFIX.match(uri):
        uri = uri.rpartition("@")[2]
    shown = display_uri(uri)
    if "@" in shown:
        prefix = _SCHEME_PREFIX.match(shown)
        shown = (prefix.group(0) if prefix else "") + shown.rpartition("@")[2]
    return _no_query(shown)


# ``user:pass@`` inside one path component. A bare ``@`` (no ``:`` before it in
# the same component) is ordinary path text and is left alone.
_USERINFO_SHAPE = re.compile(r"[^/@]*:[^/@]*@")


def _display_socket_path(raw: str) -> str:
    """A socket path, with a misplaced URI or ``user:pass@`` passed through
    ``_display_uri`` first. Any other path is ``normalize_path``-ed unchanged."""
    if _SCHEME_PREFIX.search(raw) or _USERINFO_SHAPE.search(raw):
        # Already ``expanduser``-ed by selection; ``abspath`` alone cannot raise.
        return os.path.abspath(_display_uri(raw))
    return _effective.normalize_path(raw)


_MIN_MASKED_TOKEN_CHARS = 4
_TOKEN_MASK = "[redacted]"


def _mask_token(text: str, token: str) -> str:
    """Replace every occurrence of the caller's ``STT_WS_TOKEN`` value.

    URI redaction cannot see a bare token in prose. Very short values are not
    masked: they would rewrite ordinary words.
    """
    if len(token) < _MIN_MASKED_TOKEN_CHARS:
        return text
    return text.replace(token, _TOKEN_MASK)


_DEFAULT_ORIGIN_SOURCES = {
    _endpoint.ORIGIN_DEFAULT_SOCKET: "env:STT_WS_DEFAULT_SOCKET",
    _endpoint.ORIGIN_LEGACY_SOCKET: "default:legacy-socket",
    _endpoint.ORIGIN_DEFAULT_TCP: "default",
}


def _endpoint_block(
    snapshot: _effective.EffectiveSnapshot,
    attribute: Callable[[str], str] = lambda source: source,
) -> dict[str, Any]:
    def block(kind: str, **fields: Any) -> dict[str, Any]:
        out: dict[str, Any] = dict.fromkeys(ENDPOINT_KEYS)
        out["kind"] = kind
        out.update(fields)
        return out

    service = snapshot.stt_service.value
    if service != "websocket":
        return block("unresolved", reason=f"stt.service is {service}")
    if snapshot.endpoint_error is not None:
        return block("unresolved", reason=snapshot.endpoint_error)
    sel = snapshot.endpoint
    if sel is None:
        return block("unresolved", reason="endpoint not resolved")
    ws = snapshot.stt_ws
    if sel.origin == _endpoint.ORIGIN_EXPLICIT:
        if sel.uri:
            source = ws["uri"].source
        elif sel.socket_path:
            source = ws["socket"].source
        else:
            source = ws["host"].source if sel.host else ws["port"].source
    elif sel.origin in _DEFAULT_ORIGIN_SOURCES:
        source = _DEFAULT_ORIGIN_SOURCES[sel.origin]
    else:
        return block("unresolved", reason=f"unknown endpoint origin: {sel.origin}")
    source = attribute(source)
    kind = _endpoint.endpoint_kind(sel)
    if kind == "uri":
        return block("uri", display_uri=_display_uri(str(sel.uri)), source=source)
    if kind == "uds":
        return block(
            "uds", path=_display_socket_path(str(sel.socket_path)), source=source
        )
    if kind == "tcp":
        return block(
            "tcp", host=_display_host(str(sel.host)), port=sel.port, source=source
        )
    if sel.port is not None and not sel.host:
        reason = "incomplete endpoint: port without host"
    elif sel.host and sel.port is None:
        reason = "incomplete endpoint: host without port"
    else:
        reason = "incomplete endpoint"
    return block("unresolved", source=source, reason=reason)


def _newest_session_file(data_dir: Path) -> dict[str, Any]:
    from onoats._vendor import session_queue

    newest: tuple[float, str] | None = None
    seen = 0
    truncated = False
    try:
        for name in session_queue.QUEUE_SUBDIRS:
            directory = session_queue.queue_dir(name, data_dir)
            try:
                scan = os.scandir(directory)
            except (FileNotFoundError, NotADirectoryError):
                continue
            with scan:
                for entry in scan:
                    if seen >= MAX_SESSION_SCAN_ENTRIES:
                        truncated = True
                        break
                    seen += 1
                    if not (
                        entry.name.startswith("session_")
                        and entry.name.endswith(".jsonl")
                    ):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, entry.path)
            if truncated:
                break
    except OSError as exc:
        return {"value": None, "reason": f"scan error: {safe_exc_text(exc)}"}
    if newest is None:
        reason = (
            "scan truncated before any session file" if truncated else "empty queue"
        )
        return {"value": None, "reason": reason}
    return {
        "value": {
            "path": os.path.abspath(newest[1]),
            "mtime": timestamp(newest[0]),
            "truncated": truncated,
        },
        "reason": None,
    }


def _warnings_block(
    warning: str | None,
    token: str = "",
    warning_at: dict[str, float] | None = None,
) -> dict[str, Any]:
    # Warning text is free prose from the status file and may quote a connect URI;
    # ``display_uri`` is the redact-then-strip-query owner and scans a whole
    # message, as ``safe_exc_text`` does for exception text.
    def shown(text: str) -> str:
        return _mask_token(display_uri(_mask_token(text, token)), token)

    branches: dict[str, Any] = {}
    for key, message in _status.parse_warning_branches(warning).items():
        branches[key] = {
            "message": shown(message),
            "warning_at": (
                timestamp(warning_at[key])
                if warning_at is not None and key in warning_at
                else None
            ),
            "known": key in WARNING_BRANCH_KEYS,
        }
    unparsed = _status.unparsed_warning_text(warning)
    return {
        "branches": branches,
        "unparsed": None if unparsed is None else shown(unparsed),
    }


def failure_status(exc: BaseException) -> dict[str, Any]:
    """The object printed when ``build_status`` itself raised (see module doc)."""
    nullable = {k for k, t in CONTRACT_KEYS.items() if "null" in t.split("|")}
    obj: dict[str, Any] = {}
    for key, kind in CONTRACT_KEYS.items():
        parts = key.split(".")
        if "*" in parts or any(
            ".".join(parts[:i]) in nullable for i in range(1, len(parts))
        ):
            continue
        parent = obj
        for part in parts[:-1]:
            parent = parent[part]
        if kind.startswith("array"):
            parent[parts[-1]] = []
        elif kind == "object":
            parent[parts[-1]] = {}
        else:
            parent[parts[-1]] = None
    obj["schema_version"] = SCHEMA_VERSION
    obj["errors"] = [{"where": "status_json", "reason": safe_exc_text(exc)}]
    return obj


def build_status(
    *,
    liveness: Liveness,
    data_dir_flag: str | None = None,
    app_view: bool = False,
    pre_apply_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    errors: list[dict[str, str]] = []

    def note(where: str, reason: str) -> None:
        errors.append({"where": where, "reason": reason})

    caller_env: Mapping[str, str] = dict(
        os.environ if pre_apply_env is None else pre_apply_env
    )
    # Stripped as ``runtime._resolve_stt_ws_target`` strips it before sending.
    token = (caller_env.get("STT_WS_TOKEN") or "").strip()

    # data_root.cli is always the CLI rule over the caller's own pre-apply env:
    # under --app-view the pinned ONOATS_DATA_DIR would make it equal the app root
    # by construction, and the report exists to show when they differ.
    caller_snapshot = _effective.resolve_effective(caller_env)
    # --data-dir decides data_root.cli, so a resolver failure of the CLI rule it
    # replaced is not a failure of anything reported.
    report_cli_rule_errors = not data_dir_flag
    probe: _app_view.AppViewProbe | None = None
    if app_view:
        probe = _app_view.probe_app_view(caller_env)
        recorder_snapshot = _effective.resolve_effective(probe.env)
        # A caller config failure that changed data_root.cli (effective owns the
        # precedence; --data-dir overrides it) is otherwise lost, unless the
        # recorder snapshot already reports the same failure of the same file.
        caller_config_decides = (
            report_cli_rule_errors and caller_snapshot.config_decides_data_root_cli
        )
        same_config = (
            caller_snapshot.config_path.value == recorder_snapshot.config_path.value
        )
        for err in caller_snapshot.errors:
            if err["where"] == _effective.WHERE_DATA_ROOT_CLI:
                if report_cli_rule_errors:
                    errors.append(err)
            elif (
                err["where"] in _effective.CONFIG_ERROR_WHERES
                and caller_config_decides
                and not (same_config and err in recorder_snapshot.errors)
            ):
                errors.append(
                    {
                        "where": _effective.WHERE_DATA_ROOT_CLI,
                        "reason": f"caller config "
                        f"{caller_snapshot.config_path.value}: {err['reason']}",
                    }
                )
    else:
        recorder_snapshot = caller_snapshot
    app_env = probe.env if probe is not None else None
    app_root, app_root_note = _effective.app_data_root(environment=app_env)
    if app_root_note:
        note("data_root.app", app_root_note)
    app_config = _effective.app_config_path(environment=app_env)
    errors.extend(
        err
        for err in recorder_snapshot.errors
        if report_cli_rule_errors or err["where"] != _effective.WHERE_DATA_ROOT_CLI
    )

    cli_root = caller_snapshot.data_root_cli
    legacy_used = caller_snapshot.legacy_env_used
    if data_dir_flag:
        # `status`, `flush` and `stop` use the flag as given (no `~` expansion), so
        # the runtime blocks read it the same way and report that directory.
        cli_root = _effective.Resolved(
            os.path.abspath(data_dir_flag), "flag:--data-dir"
        )
        legacy_used = False
    used = "app" if app_view else "cli"
    if app_view:
        data_dir = Path(app_root.value)
    elif data_dir_flag:
        data_dir = Path(data_dir_flag)
    else:
        data_dir = Path(cli_root.value)
    attribute = _launchctl_attribution(probe)

    config_recorder = recorder_snapshot.config_path
    if not os.path.exists(config_recorder.value):
        note(_effective.WHERE_CONFIG, f"config file not found: {config_recorder.value}")

    if app_view and probe is not None:
        cli_path, cli_note = probe.app_cli_path, probe.cli_path_note
    else:
        cli_path, cli_note = _app_view.read_app_cli_path(caller_env)
    if cli_note and not _app_view.is_benign_cli_path_note(cli_note):
        note("view.app_cli_path", cli_note)

    legacy_socket = Path(os.path.expanduser(_endpoint.DEFAULT_LEGACY_SOCKET))
    try:
        legacy_present = legacy_socket.is_socket()
    except OSError:
        legacy_present = False

    try:
        live = liveness(data_dir)
        record = live.status
        running, pid = bool(live.alive), (live.pid if live.alive else None)
    except Exception as exc:  # noqa: BLE001 - read-only report: error inside the JSON
        note("recorder", safe_exc_text(exc))
        record, running, pid = None, False, None

    status_path = _status.status_path(data_dir)
    status_mtime = timestamp(_status.status_file_mtime(data_dir))

    try:
        newest = _newest_session_file(data_dir)
    except Exception as exc:  # noqa: BLE001
        newest = {"value": None, "reason": f"scan error: {safe_exc_text(exc)}"}

    version, commit_id = _install_info()

    return {
        "schema_version": SCHEMA_VERSION,
        "data_root": {
            "cli": _pair(cli_root),
            "app": _pair(app_root),
            "agree": cli_root.value == app_root.value,
            "used": used,
            "legacy_env_used": legacy_used,
        },
        "config_path": {
            "app": _pair(app_config, attribute),
            "recorder": _pair(config_recorder, attribute),
            "agree": app_config.value == config_recorder.value,
        },
        "category_set": {
            "value": list(recorder_snapshot.category_set.value),
            "source": attribute(recorder_snapshot.category_set.source),
        },
        "stt": {
            "service": _pair(recorder_snapshot.stt_service, attribute),
            "endpoint": _endpoint_block(recorder_snapshot, attribute),
            "legacy_socket_present": legacy_present,
        },
        "recorder": {
            "running": running,
            "pid": pid,
            "stopped_at": (
                timestamp(record.stopped_at)
                if record is not None and not running and record.stopped_at is not None
                else None
            ),
        },
        "status_file": {"path": os.path.abspath(status_path), "mtime": status_mtime},
        "newest_session_file": newest,
        "warnings": _warnings_block(
            record.warning if record is not None else None,
            token,
            record.warning_at if record is not None else None,
        ),
        "onoats": {"version": version, "commit_id": commit_id},
        "view": {
            "app_view": app_view,
            "env_keys": list(probe.env_keys) if probe is not None else [],
            "launchctl": probe.launchctl
            if probe is not None
            else LAUNCHCTL_NOT_REQUESTED,
            "shadowed": list(probe.shadowed) if probe is not None else [],
            "app_cli_path": _pair(cli_path) if cli_path is not None else None,
        },
        "errors": [{**e, "reason": _mask_token(e["reason"], token)} for e in errors],
    }
