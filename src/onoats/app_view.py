"""App-view environment and launchctl probe for ``onoats status --json --app-view``.

Builds the environment Onoats.app (launched by launchd) would hand the recorder,
deny-by-default, plus the app's ``cliPath`` default. Read-only and CLI-only. It has
its own small bounded runner and env builder rather than reusing
``onoats.stt.launchd``'s, because the child policy differs: these probes get
``PATH`` plus the caller's ``HOME``/``USER``/``LOGNAME``/``TMPDIR`` and nothing
else. (It is not config-free: ``onoats.effective`` imports ``onoats.config``.) The
probe runs BEFORE any ``effective.swapped_environ`` swap, because spawns inherit
the process environment.

Public API
----------
``probe_app_view(caller_env, *, app_data_root, runner=None, allowlist=None,
overall_timeout=OVERALL_TIMEOUT_SEC, call_timeout=CALL_TIMEOUT_SEC,
launchctl_path=LAUNCHCTL_PATH, defaults_path=DEFAULTS_PATH, home=None,
platform=None) -> AppViewProbe``: never raises. Every failure becomes a recorded
reason. ``caller_env`` defaults to ``os.environ``; ``app_data_root`` is the value of
``data_root.app`` (the app pins ``ONOATS_DATA_DIR`` to it).

``read_app_cli_path(caller_env=None, *, runner=None, ...) -> (Resolved | None, note | None)``:
the CLI path alone, for ``status --json`` without ``--app-view``. The order is the
app's (``OnoatsCLI.resolve``): an explicit ``cliPath``, whatever is at that path, then
the app's own runtime when it is complete (``managed_cli``), else ``None``.

``AppViewProbe`` (frozen): ``env`` (the mapping to hand ``effective.resolve_effective``),
``sources`` (key -> ``caller`` | ``fixed`` | ``launchctl`` | ``app-pinned``),
``env_keys`` (sorted tuple of the keys in ``env``), ``launchctl`` (status string, see
below), ``shadowed`` (sorted tuple of pinned keys for which launchctl reported a
value that was ignored), ``app_cli_path`` (``effective.Resolved`` or ``None``), ``cli_path_note``
(reason text whenever no ``cliPath`` was read, else ``None``), ``notes``
(tuple of human-readable skip/failure details).

``is_benign_cli_path_note(note) -> bool``: the one classifier of a ``cliPath`` note.
True when there is no ``cliPath`` or its read was skipped, rather than failed (``CLI_PATH_NOTE_NOT_MACOS``, ``CLI_PATH_NOTE_MISSING`` for a
missing ``defaults`` tool, ``CLI_PATH_NOTE_EMPTY``, a note starting with
``CLI_PATH_NOTE_UNSET_PREFIX``); the app treats an empty override as absent. A non-empty value is used verbatim, as the app does: no trimming, so
surrounding spaces stay part of the path.

launchctl status vocabulary (exactly, ``LAUNCHCTL_VOCABULARY``): ``ok`` |
``skipped:<reason>`` | ``skipped:partial:<keys-or-deadline>`` | ``not-requested``.
``not-requested`` is never produced here (the caller emits it without
``--app-view``); it is exported as ``LAUNCHCTL_NOT_REQUESTED``. Reasons
(``LAUNCHCTL_SKIP_REASONS``): ``not-macos``, ``launchctl-missing``,
``allowlist-unavailable``. Partial detail: comma-joined failing keys, with
``deadline`` listed when the shared deadline cut the probe short. A value longer
than ``MAX_VALUE_CHARS`` is a failing key (not applied), never a shortened value;
a ``cliPath`` that long is not used and gives ``CLI_PATH_NOTE_TOO_LONG``.

Runner contract: ``runner(argv, env, timeout) -> RunResult``. Tests inject a fake;
the default is ``run_bounded``.

Allowlist: ``scan_config_env_names()`` is an AST scan of ``onoats/config/__init__.py``
recognising exactly: the first argument of ``_env_or`` / ``_env_or_with_source`` /
``_source_of``, the second argument of ``_tuning_float``, ``"NAME" in os.environ``,
and ``os.environ.get("NAME")`` / ``os.getenv("NAME")`` with a string literal.
``MANUAL_ENV_NAMES`` is added (read through a variable or by other modules).
``derive_allowlist()`` = scan + manual - ``is_excluded``. ``REVIEWED_ENV_NAMES`` is
the hand-reviewed list; ``unreviewed_config_env_names()`` lists names that are on
neither it nor the exclusions, which the test turns into a failure so a new config
env var cannot silently skip review.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from onoats.effective import Resolved, app_home, normalize_path
from onoats.effective import app_data_root as resolve_app_data_root

LAUNCHCTL_PATH = "/bin/launchctl"
DEFAULTS_PATH = "/usr/bin/defaults"
APP_BUNDLE_ID = "net.varunsingh.onoats"
CLI_PATH_KEY = "cliPath"
# Where `make install-cli` puts its CLI. The app runs it only when ``cliPath`` names it.
DEFAULT_CLI_RELATIVE = ".local/bin/onoats"
# The app's own runtime (``RuntimeStore`` and ``OnoatsCLI`` in RuntimeInstaller.swift).
MANAGED_ROOT_RELATIVE = "Library/Application Support/Onoats/runtime"
MANAGED_CLI_RELATIVE = MANAGED_ROOT_RELATIVE + "/current/venv/bin/onoats"
MANAGED_COMPLETE_MARKER = ".complete"
MANAGED_ADDONS_FILE = ".addons"
MANAGED_ADDONS_MAX_BYTES = 1 << 20  # RuntimeStore.maxTextBytes
_MANAGED_NAME = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9a-f]{8}")
SOURCE_EXPLICIT = "defaults"
SOURCE_MANAGED = "managed"

CLI_PATH_NOTE_NOT_MACOS = "not-macos"
CLI_PATH_NOTE_MISSING = "defaults-missing"
CLI_PATH_NOTE_EMPTY = "defaults-empty"
CLI_PATH_NOTE_UNSET_PREFIX = "defaults-unset-or-failed:"
CLI_PATH_NOTE_TOO_LONG = "defaults-value-too-long"
CLI_PATH_NOTE_INVALID = "defaults-value-invalid"

CALL_TIMEOUT_SEC = 2.0
OVERALL_TIMEOUT_SEC = 8.0
MAX_OUTPUT_BYTES = 8192
MAX_VALUE_CHARS = 4096
KILL_WAIT_SEC = 1.0

CHILD_PATH = "/usr/bin:/bin"
CALLER_PASSTHROUGH = ("HOME", "TMPDIR", "USER", "LOGNAME")

LAUNCHCTL_OK = "ok"
LAUNCHCTL_NOT_REQUESTED = "not-requested"
LAUNCHCTL_SKIPPED = "skipped:"
LAUNCHCTL_PARTIAL = LAUNCHCTL_SKIPPED + "partial:"
LAUNCHCTL_SKIP_REASONS = ("not-macos", "launchctl-missing", "allowlist-unavailable")
# The declared ``view.launchctl`` vocabulary (``status_json.CONTRACT_KEYS`` and the
# contract page take it from here).
LAUNCHCTL_VOCABULARY = (
    LAUNCHCTL_OK,
    LAUNCHCTL_SKIPPED + "<reason>",
    LAUNCHCTL_PARTIAL + "<keys-or-deadline>",
    LAUNCHCTL_NOT_REQUESTED,
)

# Keys the app sets itself, last (RecorderModel.swift): launchctl cannot decide them.
PINNED_AUDIO_SOURCE = "AUDIO_SOURCE"
PINNED_AUDIO_SOURCE_VALUE = "socket"
PINNED_DATA_DIR = "ONOATS_DATA_DIR"

MANUAL_ENV_NAMES = frozenset(
    {
        "STT_WS_DEFAULT_SOCKET",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        # The variable-argument read in OnoatsConfig.get_secret; excluded below.
        "STT_WS_TOKEN",
    }
)

EXCLUDED_ENV_NAMES = frozenset(
    {
        "STT_WS_TOKEN",
        "ONOATS_MIC_SOCKET",
        "ONOATS_SYSTEM_SOCKET",
        "KODA_DATA_DIR",
    }
)
EXCLUDED_ENV_PREFIXES = ("ONOATS_CAPTURER_",)
EXCLUDED_ENV_SUFFIXES = ("_TOKEN", "_API_KEY", "_SECRET", "_PASSWORD")

REVIEWED_ENV_NAMES = frozenset(
    {
        "AUDIO_SOURCE",
        "MIC_INPUT_DEVICE",
        "ONOATS_AUDIO_HEARTBEAT_SEC",
        "ONOATS_CATEGORIES",
        "ONOATS_DATA_DIR",
        "ONOATS_DIARIZATION",
        "ONOATS_DIARIZATION_IDLE_REMINT_SEC",
        "ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT",
        "ONOATS_DIARIZATION_OTHER_SPEAKER_SEC",
        "ONOATS_DIARIZATION_OTHER_SPEAKER_SEC_DEFAULT",
        "ONOATS_SPEAKER_ME",
        "ONOATS_SPEAKER_THEM",
        "SEGMENT_HINT_THRESHOLD",
        "SILENCE_TIMEOUT_SEC",
        "STT_LANGUAGE",
        "STT_LAUNCHD_LABEL",
        "STT_MODEL",
        "STT_SERVICE",
        "STT_WS_DEFAULT_SOCKET",
        "STT_WS_HOST",
        "STT_WS_LANGUAGE",
        "STT_WS_PORT",
        "STT_WS_SOCKET",
        "STT_WS_URI",
        "SYSTEM_INPUT_DEVICE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    }
)

_ENV_OR_FUNCS = frozenset({"_env_or", "_env_or_with_source", "_source_of"})


@dataclass(frozen=True)
class RunResult:
    """Outcome of one bounded spawn. ``error`` is set for every non-clean outcome."""

    returncode: int | None
    stdout: str = ""
    timed_out: bool = False
    error: str | None = None


Runner = Callable[[Sequence[str], Mapping[str, str], float], RunResult]


@dataclass(frozen=True)
class AppViewProbe:
    env: dict[str, str]
    sources: dict[str, str]
    env_keys: tuple[str, ...]
    launchctl: str
    shadowed: tuple[str, ...]
    app_cli_path: Resolved | None
    cli_path_note: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


def is_excluded(name: str) -> bool:
    return (
        name in EXCLUDED_ENV_NAMES
        or name.startswith(EXCLUDED_ENV_PREFIXES)
        or name.endswith(EXCLUDED_ENV_SUFFIXES)
        or "API_KEY" in name
    )


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def scan_source_env_names(source: str) -> frozenset[str]:
    """AST scan of ``source`` for exactly the env-read forms in the module docstring."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            called = _call_name(node.func)
            name: str | None = None
            if called in _ENV_OR_FUNCS and node.args:
                name = _str_const(node.args[0])
            elif called == "_tuning_float" and len(node.args) > 1:
                name = _str_const(node.args[1])
            elif (
                isinstance(node.func, ast.Attribute)
                and node.args
                and (
                    (node.func.attr == "get" and _is_os_environ(node.func.value))
                    or (
                        node.func.attr == "getenv"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "os"
                    )
                )
            ):
                name = _str_const(node.args[0])
            if name:
                names.add(name)
        elif isinstance(node, ast.Compare):
            left = _str_const(node.left)
            if (
                left
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.In)
                and _is_os_environ(node.comparators[0])
            ):
                names.add(left)
    return frozenset(names)


def config_module_path() -> Path:
    return Path(__file__).resolve().parent / "config" / "__init__.py"


def scan_config_env_names(path: Path | None = None) -> frozenset[str]:
    """Env names the config module reads (scan only, before exclusions)."""
    target = path if path is not None else config_module_path()
    return scan_source_env_names(target.read_text(encoding="utf-8"))


def derive_allowlist(path: Path | None = None) -> tuple[str, ...]:
    """Sorted launchctl allowlist: scan + manual names, minus exclusions."""
    names = scan_config_env_names(path) | MANUAL_ENV_NAMES
    return tuple(sorted(n for n in names if not is_excluded(n)))


def unreviewed_config_env_names(path: Path | None = None) -> tuple[str, ...]:
    """Config env names on neither ``REVIEWED_ENV_NAMES`` nor the exclusions."""
    names = scan_config_env_names(path) | MANUAL_ENV_NAMES
    return tuple(
        sorted(n for n in names if n not in REVIEWED_ENV_NAMES and not is_excluded(n))
    )


# ---------------------------------------------------------------------------
# Child environment and bounded runner
# ---------------------------------------------------------------------------


def build_child_env(caller_env: Mapping[str, str]) -> dict[str, str]:
    """Deny-by-default environment for a spawned helper (never the caller's own)."""
    env = {"PATH": CHILD_PATH}
    for key in CALLER_PASSTHROUGH:
        value = caller_env.get(key)
        if value:
            env[key] = value
    return env


def _killpg(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGKILL)


def run_bounded(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    *,
    max_output: int = MAX_OUTPUT_BYTES,
) -> RunResult:
    """Spawn ``argv`` (no shell) with a hard wall-clock bound; never raises.

    New session (no inherited terminal signals), ``close_fds``, stdin ``/dev/null``,
    stderr discarded, stdout capped. On timeout or overflow the whole process group
    is killed. After a normal exit the group is not signalled: the leader is reaped
    and a reaped group id may be recycled (same residual as
    ``release_identity.run_bounded``); these helpers do not detach children.
    """
    deadline = time.monotonic() + max(timeout, 0.0)
    try:
        proc = subprocess.Popen(
            list(argv),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            shell=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return RunResult(None, error=f"spawn-failed:{type(exc).__name__}")

    chunks: list[bytes] = []
    total = 0
    failure: str | None = None
    timed_out = False
    rc: int | None = None
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    try:
        os.set_blocking(fd, False)
        sel.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if not sel.select(remaining):
                timed_out = True
                break
            try:
                data = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if not data:
                break
            total += len(data)
            if total > max_output:
                failure = "output-too-large"
                break
            chunks.append(data)
        if not timed_out and failure is None:
            try:
                rc = proc.wait(timeout=max(deadline - time.monotonic(), 0.0))
            except subprocess.TimeoutExpired:
                timed_out = True
    except Exception as exc:  # noqa: BLE001 - boundary: every failure is recorded
        failure = f"run-failed:{type(exc).__name__}"
        rc = None
    finally:
        with contextlib.suppress(Exception):
            sel.close()
        if proc.returncode is None:
            _killpg(proc.pid)
            with contextlib.suppress(Exception):
                proc.wait(timeout=KILL_WAIT_SEC)
        with contextlib.suppress(Exception):
            proc.stdout.close()

    text = b"".join(chunks).decode("utf-8", errors="replace")
    if timed_out:
        return RunResult(None, text, timed_out=True, error="timeout")
    if failure:
        return RunResult(None, text, error=failure)
    return RunResult(rc, text)


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


def _clean_value(text: str) -> str | None:
    """The value minus line endings, or ``None`` when it is longer than the cap.

    A longer value is reported as a failed key, never shortened: a shortened value
    would resolve to something other than what the app hands the recorder.
    """
    value = text.strip("\r\n")
    return value if len(value) <= MAX_VALUE_CHARS else None


def _default_runner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> RunResult:
    return run_bounded(argv, env, timeout)


def _safe_run(
    runner: Runner, argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> RunResult:
    try:
        result = runner(argv, env, timeout)
    except Exception as exc:  # noqa: BLE001 - an injected runner must not break the probe
        return RunResult(None, error=f"runner-failed:{type(exc).__name__}")
    if not isinstance(result, RunResult):
        return RunResult(None, error="runner-bad-result")
    return result


def _tool_missing(path: str) -> bool:
    return not (os.path.isfile(path) and os.access(path, os.X_OK))


def is_managed_directory_name(name: str) -> bool:
    """``RuntimeDirectoryName`` in RuntimeInstaller.swift; both run one table of cases."""
    return _MANAGED_NAME.fullmatch(name) is not None


def managed_cli(home: str) -> Resolved | None:
    """The CLI of the app's own runtime, if ``current`` names a complete one."""
    root = os.path.join(home, MANAGED_ROOT_RELATIVE)
    try:
        name = os.readlink(os.path.join(root, "current"))
        if not is_managed_directory_name(name):
            return None
        directory = os.path.join(root, name)
        marker = os.path.join(directory, MANAGED_COMPLETE_MARKER)
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return None
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            return None
        # The app cannot use a runtime whose add-on list is there but cannot be read.
        addons = os.path.join(directory, MANAGED_ADDONS_FILE)
        if os.path.lexists(addons):
            found = os.lstat(addons)
            if not stat.S_ISREG(found.st_mode) or not os.access(addons, os.R_OK):
                return None
            if found.st_size > MANAGED_ADDONS_MAX_BYTES:
                return None
    except (OSError, ValueError):
        return None
    return Resolved(os.path.join(home, MANAGED_CLI_RELATIVE), SOURCE_MANAGED)


def _read_cli_path(
    runner: Runner,
    child_env: Mapping[str, str],
    timeout: float,
    defaults_path: str,
    home: str,
    macos: bool,
) -> tuple[Resolved | None, str | None]:
    if not macos:
        return None, CLI_PATH_NOTE_NOT_MACOS
    explicit, note = _read_explicit_cli(runner, child_env, timeout, defaults_path, home)
    return explicit if explicit is not None else managed_cli(home), note


def _read_explicit_cli(
    runner: Runner,
    child_env: Mapping[str, str],
    timeout: float,
    defaults_path: str,
    home: str,
) -> tuple[Resolved | None, str | None]:
    if _tool_missing(defaults_path) and runner is _default_runner:
        return None, CLI_PATH_NOTE_MISSING
    if timeout <= 0:
        return None, "deadline"
    result = _safe_run(
        runner, [defaults_path, "read", APP_BUNDLE_ID, CLI_PATH_KEY], child_env, timeout
    )
    if result.timed_out:
        return None, "defaults-timeout"
    if result.error:
        return None, f"defaults-{result.error}"
    if result.returncode != 0:
        # `defaults read` exits non-zero for an unset key.
        return None, f"{CLI_PATH_NOTE_UNSET_PREFIX}rc={result.returncode}"
    # `defaults read` prints the string plus one newline; the app uses
    # the string untrimmed, so spaces are part of the path.
    value = result.stdout.removesuffix("\n")
    if len(value) > MAX_VALUE_CHARS:
        return None, CLI_PATH_NOTE_TOO_LONG
    if not value:
        return None, CLI_PATH_NOTE_EMPTY
    if value[0] in "({" and value[-1] in ")}" and "\n" in value:
        # An array or a dictionary. The app reads a string only.
        return None, CLI_PATH_NOTE_INVALID
    try:
        path = normalize_path(value, home)
    except ValueError:
        # ``expanduser`` raises for a NUL after a ``~user`` prefix.
        return None, CLI_PATH_NOTE_INVALID
    return Resolved(path, SOURCE_EXPLICIT), None


def is_benign_cli_path_note(note: str) -> bool:
    return note in (
        CLI_PATH_NOTE_NOT_MACOS,
        CLI_PATH_NOTE_MISSING,
        CLI_PATH_NOTE_EMPTY,
    ) or note.startswith(CLI_PATH_NOTE_UNSET_PREFIX)


def read_app_cli_path(
    caller_env: Mapping[str, str] | None = None,
    *,
    runner: Runner | None = None,
    call_timeout: float = CALL_TIMEOUT_SEC,
    defaults_path: str = DEFAULTS_PATH,
    home: str | None = None,
    platform: str | None = None,
) -> tuple[Resolved | None, str | None]:
    """The app's CLI path alone (no launchctl spawn). Never raises.

    The app rule applies with or without ``--app-view``, so ``status --json`` calls
    this on its own when no probe was requested. Returns ``(Resolved, note)``.
    """
    caller = os.environ if caller_env is None else caller_env
    plat = sys.platform if platform is None else platform
    return _read_cli_path(
        runner if runner is not None else _default_runner,
        build_child_env(caller),
        call_timeout,
        defaults_path,
        home if home is not None else app_home(),
        plat == "darwin",
    )


def probe_app_view(
    caller_env: Mapping[str, str] | None = None,
    *,
    app_data_root: str | None = None,
    runner: Runner | None = None,
    allowlist: Sequence[str] | None = None,
    overall_timeout: float = OVERALL_TIMEOUT_SEC,
    call_timeout: float = CALL_TIMEOUT_SEC,
    launchctl_path: str = LAUNCHCTL_PATH,
    defaults_path: str = DEFAULTS_PATH,
    home: str | None = None,
    platform: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> AppViewProbe:
    """Build the app-view env and resolve the app's CLI path. Never raises."""
    caller = os.environ if caller_env is None else caller_env
    run = runner if runner is not None else _default_runner
    plat = sys.platform if platform is None else platform
    macos = plat == "darwin"
    home_dir = home if home is not None else app_home()
    child_env = build_child_env(caller)
    started = clock()
    notes: list[str] = []

    env: dict[str, str] = {}
    sources: dict[str, str] = {}
    for key in CALLER_PASSTHROUGH:
        value = caller.get(key)
        if value:
            env[key] = value
            sources[key] = "caller"
    env["PATH"] = CHILD_PATH
    sources["PATH"] = "fixed"

    launchctl_values: dict[str, str] = {}
    status: str
    if not macos:
        status = LAUNCHCTL_SKIPPED + "not-macos"
    elif _tool_missing(launchctl_path) and runner is None:
        status = LAUNCHCTL_SKIPPED + "launchctl-missing"
    else:
        names: Sequence[str]
        if allowlist is not None:
            names = tuple(allowlist)
        else:
            try:
                names = derive_allowlist()
            except Exception as exc:  # noqa: BLE001 - boundary
                names = ()
                notes.append(f"allowlist-unavailable:{type(exc).__name__}")
        if allowlist is None and not names:
            status = LAUNCHCTL_SKIPPED + "allowlist-unavailable"
        else:
            failed: list[str] = []
            deadline_hit = False
            for name in names:
                left = overall_timeout - (clock() - started)
                if left <= 0:
                    deadline_hit = True
                    break
                result = _safe_run(
                    run,
                    [launchctl_path, "getenv", name],
                    child_env,
                    min(call_timeout, left),
                )
                if result.timed_out:
                    failed.append(name)
                    notes.append(f"launchctl-timeout:{name}")
                    continue
                if result.error:
                    failed.append(name)
                    notes.append(f"launchctl-{result.error}:{name}")
                    continue
                if result.returncode != 0:
                    # `launchctl getenv` exits non-zero for an unset key on some
                    # macOS releases; empty stdout is the documented "unset".
                    if result.stdout.strip():
                        failed.append(name)
                        notes.append(f"launchctl-rc{result.returncode}:{name}")
                    continue
                # Unset prints zero bytes; a key set to "" prints "\n" (verified
                # on macOS). Presence matters: STT_LAUNCHD_LABEL set-but-empty
                # disables self-healing in OnoatsConfig.
                if result.stdout:
                    value = _clean_value(result.stdout)
                    if value is None:
                        failed.append(name)
                        notes.append(f"launchctl-value-too-long:{name}")
                        continue
                    launchctl_values[name] = value
            if failed or deadline_hit:
                detail = list(failed) + (["deadline"] if deadline_hit else [])
                status = LAUNCHCTL_PARTIAL + ",".join(detail)
            else:
                status = LAUNCHCTL_OK

    shadowed: list[str] = []
    for key, value in launchctl_values.items():
        if key in (PINNED_AUDIO_SOURCE, PINNED_DATA_DIR):
            shadowed.append(key)
            continue
        env[key] = value
        sources[key] = "launchctl"
    env[PINNED_AUDIO_SOURCE] = PINNED_AUDIO_SOURCE_VALUE
    sources[PINNED_AUDIO_SOURCE] = "app-pinned"
    if app_data_root is None:
        app_data_root = resolve_app_data_root(home_dir, environment=env)[0].value
    env[PINNED_DATA_DIR] = app_data_root
    sources[PINNED_DATA_DIR] = "app-pinned"

    cli_path, cli_note = _read_cli_path(
        run,
        child_env,
        min(call_timeout, max(overall_timeout - (clock() - started), 0.0)),
        defaults_path,
        home_dir,
        macos,
    )
    return AppViewProbe(
        env=env,
        sources=sources,
        env_keys=tuple(sorted(env)),
        launchctl=status,
        shadowed=tuple(sorted(shadowed)),
        app_cli_path=cli_path,
        cli_path_note=cli_note,
        notes=tuple(notes),
    )
