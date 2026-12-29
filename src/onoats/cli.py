"""``onoats`` console entrypoint — subcommand dispatch.

Subcommands::

    onoats init          # guided first-run setup (config.toml + secrets.env)
    onoats bot           # dual-input recorder (mic + system loopback)
    onoats bot-single    # legacy single-input (mic-only) recorder
    onoats flush         # ask the running recorder to rotate its buffer
    onoats stop          # ask the running recorder to drain and stop
    onoats convert       # render pending/*.jsonl -> markdown transcripts
    onoats devices       # list audio input/output devices
    onoats status        # report recorder pid / running state + data dir
    onoats model         # check or download the local Whisper model
    onoats --version     # print "onoats X.Y.Z" and exit

Heavy modules (the recorder runtime, pyaudio, the STT stack) are imported
**lazily inside each handler** — never at module top — so ``onoats --help`` and
each subcommand's ``--help`` resolve via argparse without booting any service
or importing pyaudio / pipecat / MLX. This keeps the import-guard clean: a bare
``import onoats.cli`` pulls in nothing heavy.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import math
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from onoats import status as status_module

PID_FILENAME = "onoats.pid"


# ---------------------------------------------------------------------------
# pid / data-dir resolution (lightweight — no pyaudio / runtime import)
# ---------------------------------------------------------------------------


# The process environment as it was before ``main`` applied config.toml's
# ``[storage].data_dir``; ``status --json`` needs it to name the data-root source.
_PRE_APPLY_ENV: dict[str, str] | None = None


def _apply_config_data_dir() -> None:
    """Export ``ONOATS_DATA_DIR`` from config.toml ``[storage].data_dir`` so every
    downstream resolver (store, queue, recorder, flush, status) sees the
    configured location via the existing env path — keeping ``_vendor/store.py``
    free of any config import.

    Precedence is preserved: if ``ONOATS_DATA_DIR`` is already in the env
    (koda-driven / CI injection), it wins and this is a no-op.
    """
    if os.environ.get("ONOATS_DATA_DIR", "").strip():
        return
    from onoats.config import load_config

    configured = load_config().data_dir
    if configured:
        os.environ["ONOATS_DATA_DIR"] = os.path.expanduser(str(configured))


def _resolve_data_dir() -> Path:
    """Resolve the recorder data dir without importing the heavy runtime."""
    from onoats._vendor.store import onoats_data_dir

    return onoats_data_dir()


def _pid_path(data_dir: Path | None = None) -> Path:
    """Path to the recorder pid file (``<data_dir>/.active/onoats.pid``)."""
    base = data_dir if data_dir is not None else _resolve_data_dir()
    return base / ".active" / PID_FILENAME


def _read_pid(data_dir: Path | None = None) -> int | None:
    """Read + validate the recorder pid (marker-checked). None if absent."""
    from onoats._vendor.pid import read_pid_file

    return read_pid_file(_pid_path(data_dir))


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# Subcommand handlers (heavy imports stay inside each handler)
# ---------------------------------------------------------------------------


def _cmd_init(rest: list[str]) -> int:
    from onoats.init import main as init_main

    return init_main(rest)


def _cmd_bot(rest: list[str]) -> int:
    """Run the dual-input recorder.

    Two capture backends, selected by ``AUDIO_SOURCE`` (env / config.toml
    ``[audio].source``):

    * ``portaudio`` (default) — today's path, byte-for-byte unchanged: defer
      straight to ``onoats.dual.main`` which builds ``LocalAudioTransport`` s.
    * ``socket`` — the capturer/recorder supervisor (Phase 3 of the socket-audio
      plan). It owns the native capturer's process lifecycle: it mints a private
      socket directory + a fresh generation nonce, spawns the capturer
      (``ONOATS_CAPTURER_BIN``), waits for both branch sockets to appear, then
      runs the recorder against them. See :func:`_run_socket_supervisor`.

    The branch is read here (and only here) so the PortAudio path never imports
    or touches the supervisor / socket machinery.
    """
    from onoats.config import ConfigTableError, load_config
    from onoats.dual import _parse_args

    # Resolve --help and argument errors via the bot's own parser BEFORE
    # choosing a backend. argparse prints help / usage and raises SystemExit
    # here, so `onoats bot --help` (or a bad flag) never enters the socket
    # supervisor — it must not require or spawn ONOATS_CAPTURER_BIN just to
    # answer a help request. (dual.py's module top is import-light — no pipecat
    # / pyaudio / MLX — so this preserves the no-boot-on-help guarantee.)
    args = _parse_args(rest)

    # --source overrides via the env channel (top of the existing precedence:
    # env > config.toml > default), so the supervisor, the spawned recorder,
    # and the status file all see one consistent value with no new plumbing.
    # Note: `rest` still contains --source and dual.main/_parse_args will
    # parse it again downstream — that re-parse is deliberately ignored (the
    # env var set here is the single effective channel), kept so both launch
    # paths share one parser.
    if args.source:
        os.environ["AUDIO_SOURCE"] = args.source

    config = load_config()
    try:
        source = config.audio_source
    except ConfigTableError:
        # dual's Start refuses it too, but with the lock held, so that the status file
        # gets the reason and the menu bar can show it.
        source = None
    if source == "socket":
        # The supervisor must capture the immutable recorder snapshot only after
        # it has minted and exported this generation's socket paths + nonce.
        return _run_socket_supervisor(rest, config=config)

    from onoats.dual import main as dual_main

    # PortAudio ownership begins inside run_onoats_dual, where the
    # single-instance lock is acquired.  Pass the selected raw configuration
    # through so its immutable session snapshot is captured exactly once, only
    # after that lock has won and before any audio side effect.
    return dual_main(rest, config=config)


# ---------------------------------------------------------------------------
# AUDIO_SOURCE=socket supervisor: own the capturer↔recorder lifecycle.
#
# Phase 3 of docs/dev_plans/20260607-feature-menubar-coreaudio-socket-transport.md.
# The wire contract this supervisor + the capturer speak is pinned in
# docs/audio-socket-contract.md.
#
# Lifecycle (single owner — the supervisor owns the capturer process; the
# transport never self-reconnects, it surfaces an ErrorFrame and the session
# rotates):
#   1. mint a PRIVATE 0700 socket dir (NOT a shared /tmp path) + a fresh
#      generation nonce. The fresh per-generation dir is the primary stale-socket
#      defense: a leftover socket from a prior generation lives at a path the new
#      recorder never references, so it is structurally unreachable.
#   2. spawn the capturer (ONOATS_CAPTURER_BIN) pointed at the two sockets, with
#      the nonce + socket paths passed via env AND argv (documented in the
#      contract doc).
#   3. point ONOATS_MIC_SOCKET / ONOATS_SYSTEM_SOCKET at the private-dir sockets
#      so the recorder's dual._build_socket_transports(cfg) connects to them.
#   4. wait (bounded) for both sockets to appear, then run the recorder.
#   5. teardown: on recorder exit stop the capturer; on capturer death tear down
#      cleanly — the recorder's own ErrorFrame path flushes+rotates, and the
#      supervisor exits NON-ZERO.
#
# "Fail loud" is a testable observable: every failure path (capturer crash,
# permission denied, slow/silent reader) yields an ErrorFrame on the affected
# branch (the transport already does this), a non-zero supervisor exit code, AND
# a WARNING/ERROR log line — and the partial session still rotates (no hang).
# ---------------------------------------------------------------------------

# How long to wait for BOTH branch sockets to be created by the capturer before
# declaring the launch failed. Intentionally shorter than the capturer's
# --accept-timeout-s default (30 s): once the capturer reaches its listening
# step the socket FILES appear almost immediately, whereas the 30 s accept
# window covers the slower step of the recorder actually connecting. The
# capturer reaches that step only after its mic start (up to 65 s on a slow
# coreaudiod); that case relies on the waiting-for-permission extension below.
# The asymmetry is deliberate, not a conflict.
_SOCKET_WAIT_TIMEOUT_SEC = 10.0
_SOCKET_WAIT_POLL_SEC = 0.05

# Extra socket wait granted once for each permission prompt the capturer announced with
# `ONOATS-EVENT waiting-for-permission` (release-plan Phase 7): its tap
# preflight runs the TCC-prompting AudioHardwareCreateProcessTap call BEFORE
# the sockets exist, and a pending Screen & System Audio Recording prompt
# blocks that call until the user answers. The event is emitted on EVERY start
# (there is no TCC preflight API, so the capturer cannot know whether the call
# will block), but the extension only applies if the base wait actually
# expires — the granted/fast path never pays it. Generous on purpose: a human
# reading a first-run permission prompt is the thing being waited on. It also
# covers the capturer's mic-start hold (up to halInitCapSec + startTimeoutSec,
# 65 s, before the sockets exist) on a slow coreaudiod; a parity test pins
# that the hold fits inside this wait.
_PERMISSION_WAIT_EXTRA_SEC = 120.0

# Pre-start status note shown while that extension runs. A freeform sentence,
# NOT branch grammar: it must contain neither ": " nor "; "
# (status.WARNING_FIELD_DELIMITER / WARNING_ENTRY_DELIMITER). With a ": " in it
# `_parse_warning_branches` reads it as a branch entry and `write_running`'s
# carry-forward copies it into the running session's `warning`, where nothing
# ever clears it (a pinned test checks the note drops at the start write).
_PERMISSION_WAIT_NOTE = (
    "capturer still starting — waiting for the system-audio permission prompt "
    "(answer the Screen & System Audio Recording dialog if one is showing, "
    "otherwise macOS audio is slow to respond)"
)
# The microphone's is announced only when macOS is about to ask, so it names one cause.
_MIC_PERMISSION_WAIT_NOTE = (
    "waiting for the microphone permission prompt (answer the dialog from macOS)"
)

# Map the capturer's exit-code contract (native/onoats-capturer/Sources/
# Support.swift ``ExitCode``) to the ``exit_reason`` vocabulary documented in
# status.py, so a TCC denial shows as itself in `onoats status` / the menu bar
# instead of a generic "capturer-crash".
_CAPTURER_RC_REASONS = {
    10: "mic-denied",  # ExitCode.micDenied
    # ExitCode.systemAudioFailed: a GENUINE AudioHardwareCreateProcessTap API
    # failure (retry exhaustion). NOT a TCC denial — a denied tap succeeds and
    # delivers zeros (verified 2026-06-11), so denial never exits the capturer;
    # its only observable is the zero-run WARNING.
    11: "system-audio-failed",
    14: "capture-heartbeat-stalled",  # ExitCode.captureHeartbeatStalled
}

# Grace for the recorder to drain its own ErrorFrame-driven shutdown (flush +
# rotate) after the capturer dies, before the supervisor force-cancels it.
_RECORDER_DRAIN_GRACE_SEC = 30.0
# A heartbeat fault arms a native 2 s hard exit. If socket EOF lets the recorder
# finish first, preserve the capturer's distinct rc instead of immediately
# cancelling its wait task and flattening the final status to fatal_error_frame.
_CAPTURER_REASON_GRACE_SEC = 2.25
_SUPERVISOR_HARD_EXIT = os._exit

# Stable prefix for machine-parseable capturer stderr lines (mirrored by
# Support.swift emitEvent; parity-pinned by tests/test_native_contract_parity.py
# and documented in docs/audio-socket-contract.md "Capturer event lines").
_ONOATS_EVENT_PREFIX = "ONOATS-EVENT "

# After the capturer is stopped, how long the stderr reader gets to consume the
# pipe's EOF before being cancelled. EOF normally arrives with process exit;
# the bound exists so a still-open pipe fd (e.g. inherited by a straggling
# child the group-kill is sweeping) can never extend supervisor teardown.
_STDERR_READER_GRACE_SEC = 2.0

# Grace for the capturer to exit on SIGTERM before SIGKILL during teardown.
_CAPTURER_TERM_GRACE_SEC = 5.0
# After SIGKILL, bound both leader reaping and process-group survivor probes.
_CAPTURER_KILL_REAP_GRACE_SEC = 2.0

# Poll cadence for the deferred device-field apply (see
# _apply_device_fields_when_recorded): the capturer's `device` events can
# fire before the recorder's write_running (the system event at start; the mic
# event is read off the bind path and may land either side), so the supervisor
# re-applies early ones once this session's record exists.
_DEVICE_FLUSH_POLL_SEC = 0.25

MIC_SOCKET_NAME = "mic.sock"
SYSTEM_SOCKET_NAME = "system.sock"


# Deny-by-default allowlist for the capturer's environment. The capturer is a
# native macOS/Linux child process that needs ONLY the socket paths + nonce (set
# explicitly) plus a minimal runtime/OS environment to launch. We build its env
# from THIS allowlist instead of copying os.environ wholesale, so STT /
# application secrets in the recorder env (DEEPGRAM_API_KEY, any *_API_KEY /
# *_TOKEN / *_SECRET, STT_*) are NEVER forwarded. New secrets can't leak by
# omission: anything not listed here is excluded by construction.
#
# Exact names pulled individually; prefix families (LC_*, __CF*) matched by
# iterating os.environ so locale + CoreFoundation vars pass through only when
# actually present. `exact`, `prefixes`, and `deny` are ONE policy — kept in a
# single object so a future edit can't add a rule to the wrong tuple and silently
# change what reaches the capturer.
#
# DYLD_* is deliberately NOT forwarded. The whole family is a dynamic-loader
# injection surface: DYLD_INSERT_LIBRARIES (dylib injection), DYLD_LIBRARY_PATH /
# DYLD_FRAMEWORK_PATH / DYLD_FALLBACK_* (planted-dylib search-path redirection),
# DYLD_PRINT_TO_FILE (arbitrary file write), etc. A native capturer that genuinely
# needs a specific DYLD_* var (framework resolution) must add it explicitly in
# Phase 4 — see docs/audio-socket-contract.md. `deny` is a defense-in-depth
# backstop: even if a future edit re-adds a DYLD_/library prefix, the classic
# injection pair never forwards.
class _CapturerEnvPolicy(NamedTuple):
    exact: tuple[str, ...]  # forwarded verbatim when present in the recorder env
    prefixes: tuple[str, ...]  # var-name prefixes whose whole family is forwarded
    deny: frozenset[str]  # names NEVER forwarded, even if a prefix would match


_CAPTURER_ENV_POLICY = _CapturerEnvPolicy(
    exact=(
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "USER",
        "LOGNAME",
        "LANG",
        "SHELL",
    ),
    prefixes=("LC_", "__CF"),
    deny=frozenset({"DYLD_INSERT_LIBRARIES", "DYLD_FORCE_FLAT_NAMESPACE"}),
)


def _build_capturer_env(
    base_env: os._Environ[str] | dict[str, str],
    *,
    mic_sock: str,
    system_sock: str,
    nonce: str,
) -> dict[str, str]:
    """Build the capturer's env from the deny-by-default allowlist + the three
    socket/nonce vars (which must always be present).

    Only allowlisted keys actually present in ``base_env`` are forwarded (minus
    the ``deny`` set); the socket paths + nonce are then set explicitly so they're
    guaranteed present regardless of the inbound env.
    """
    policy = _CAPTURER_ENV_POLICY
    env: dict[str, str] = {}
    for key in policy.exact:
        if key in policy.deny:
            continue
        value = base_env.get(key)
        if value is not None:
            env[key] = value
    for key, value in base_env.items():
        if key in policy.deny:
            continue
        if key.startswith(policy.prefixes):
            env[key] = value
    env["ONOATS_MIC_SOCKET"] = mic_sock
    env["ONOATS_SYSTEM_SOCKET"] = system_sock
    env["ONOATS_CAPTURER_NONCE"] = nonce
    return env


def _parse_capturer_event(line: str) -> tuple[str, dict[str, str]] | None:
    """Parse one ``ONOATS-EVENT <type> k=v …`` capturer stderr line.

    Returns ``(type, fields)`` or ``None`` for a non-event line. Field values
    are single space-delimited tokens, EXCEPT ``hint=``, which by contract is
    the trailing field and consumes the rest of the line (free text). Unknown
    keys are carried through — the caller decides what it understands, so a
    newer capturer emitting extra fields never breaks an older supervisor.
    """
    if not line.startswith(_ONOATS_EVENT_PREFIX):
        return None
    rest = line[len(_ONOATS_EVENT_PREFIX) :].strip()
    if not rest:
        return None
    event_type, _, remainder = rest.partition(" ")
    fields: dict[str, str] = {}
    while remainder:
        key, sep, after = remainder.partition("=")
        if not sep:
            break  # trailing non-k=v junk: ignore, keep what parsed
        key = key.strip()
        if key == "hint":
            fields["hint"] = after.strip()
            break
        value, _, remainder = after.partition(" ")
        fields[key] = value
    return event_type, fields


async def _drain_capturer_stderr(
    stderr, data_dir, logger, device_state=None, prompts=None
) -> None:
    """Always-drain reader for the capturer's piped stderr.

    Three jobs, in priority order:

    1. **Drain.** Runs from spawn to EOF so the capturer can never block on a
       full stderr pipe — even before the sockets exist, even if every line is
       noise. An overlong line (> the stream's 64 KiB limit) is dropped by
       ``readline``'s documented ValueError path (the StreamReader clears its
       buffer and resumes the transport), so the reader survives and the
       capturer stays unblocked.
    2. **Tee.** Every line is forwarded verbatim to the supervisor's own
       stderr, preserving the pre-Phase-4 inherited-fd behaviour (the menu
       bar's log redirect sees exactly what it used to).
    3. **Parse.** ``ONOATS-EVENT`` lines update the status file: a
       ``zero-run-warning`` sets the v2 ``warning`` field (per-branch messages
       merged, deterministically ordered); ``zero-run-clear`` removes that
       branch's message and clears the field when none remain. A ``device``
       event records the branch's bound device into ``device_state`` (the
       dict shared with _apply_device_fields_when_recorded — device events
       can fire before the recorder's start write, so the live set_devices below
       is a no-op then and the deferred task applies them) and best-effort
       updates the running record (covers mid-session mic rebinds). A
       ``waiting-for-permission`` event (emitted before a call that a TCC
       prompt can block) adds its branch to ``prompts``, once, so
       _wait_for_sockets can extend its budget while the prompt is pending.
       Unknown event types are tee'd and otherwise ignored
       (forward-compatible).

    Returns on EOF. Never raises out (cancellation aside): a status write
    failing must not kill the drain — job 1 outranks job 3 — and a pipe that
    fails to read (e.g. ``ConnectionResetError``) ends the drain with a
    WARNING, since there is nothing left to drain. This reader owns "survive a
    bad line / status write; end quietly on a dead pipe"; the supervisor's
    teardown separately owns "complete every step whatever the reader task's
    outcome" (``_run_teardown_step``), so neither layer relies on the other.
    """
    from onoats import status as status_file
    from onoats._redact import safe_exc_text

    while True:
        try:
            line = await stderr.readline()
        except ValueError:
            # Overlong line: StreamReader dropped it and resumed; keep draining.
            logger.warning(
                "Socket supervisor: capturer wrote an overlong stderr line "
                "(>64 KiB) — dropped from the log tee, continuing to drain."
            )
            continue
        except Exception as exc:
            # The pipe itself failed: retrying would spin on the same error.
            logger.warning(
                "Socket supervisor: capturer stderr pipe failed "
                f"({type(exc).__name__}: {safe_exc_text(exc)}); "
                "stopping the stderr drain."
            )
            return
        if not line:
            return  # EOF: capturer (and any child holding the fd) is gone
        try:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()
        except (OSError, ValueError, AttributeError):
            # A broken/replaced stderr must not stop the drain.
            pass
        parsed = _parse_capturer_event(
            line.decode("utf-8", errors="replace").rstrip("\n")
        )
        if parsed is None:
            continue
        event_type, fields = parsed
        branch = fields.get("branch", "?")
        try:
            if event_type == "zero-run-warning":
                # `branch` comes straight from the capturer's stderr, unlike
                # the launchd label (allowlist-validated at resolution), so
                # it is checked here the same way the `device` branch below
                # is: only "mic"/"system" are produced by the capturer's own
                # `Resampler` labels. The reason is NOT that a branch key
                # escapes sanitization — `status.format_warning_branch` does
                # sanitize `branch` (via `sanitize_warning_branch`), same as
                # `message`. It is that a branch key is an *identity*, not
                # free text: it is the lookup key a later clear must match,
                # and it names a row in the menu bar. Sanitizing an unknown
                # key would preserve it as a real, permanent-looking
                # pseudo-branch nobody clears, so an unrecognized key is
                # dropped outright rather than made harmless.
                #
                # `hint` is NOT checked here. It is a `message`, and
                # `status.format_warning_branch` is the documented single
                # choke point that sanitizes the `"; "` entry delimiter out
                # of both `branch` and `message`. Dropping the whole event
                # here instead was a second, contradictory resolution of the
                # same invariant — and the wrong one: it silently discarded
                # a real zero-run warning (a capturer delivering silence)
                # because of a delimiter the choke point would have made
                # harmless.
                hint = fields.get("hint", "no detail provided")
                if branch in status_file.CAPTURE_WARNING_BRANCHES:
                    status_file.set_warning_branch(data_dir, branch, hint)
            elif event_type == "zero-run-clear":
                if branch in status_file.CAPTURE_WARNING_BRANCHES:
                    status_file.set_warning_branch(data_dir, branch, None)
            elif event_type == "device":
                desc = fields.get("hint", "")
                if branch in ("mic", "system") and desc:
                    if device_state is not None:
                        device_state[branch] = desc
                    status_file.set_devices(
                        data_dir,
                        mic_device=desc if branch == "mic" else None,
                        system_device=desc if branch == "system" else None,
                    )
            elif event_type == "waiting-for-permission":
                # The capturer is about to make a TCC-prompting call; no
                # status write here — _wait_for_sockets surfaces the pending
                # prompt only if its base budget actually expires.
                prompt = "mic" if branch == "mic" else "system"
                if prompts is not None and prompt not in prompts:
                    prompts.append(prompt)
        except Exception as exc:
            logger.warning(
                f"Socket supervisor: could not update status fields for a "
                f"{event_type} event ({safe_exc_text(exc)}); continuing to drain "
                "capturer stderr."
            )


async def _apply_device_fields_when_recorded(
    data_dir, device_state, session_floor, logger
) -> None:
    """Deferred apply: stamp the capturer's device fields once THIS session's
    record exists.

    The capturer's ``device`` events usually land before the recorder (STT
    preflight, model load) gets to ``write_running``, which builds a FRESH
    record; the mic event can land either side because its identity read runs
    off the bind path. So the live apply in the stderr reader either finds
    no record / the previous session's record (no-op by design, see
    status.set_devices) or gets clobbered by the start write. This task polls
    until a running record stamped at/after ``session_floor`` appears, applies
    whatever ``device_state`` holds by then, and exits; later rebind events
    find a running record and apply live through the reader.

    Lifecycle: spawned and cancelled by _run_recorder_with_capturer — it never
    outlives the recorder/capturer race and never extends any bounded wait.
    """
    import asyncio

    from onoats import status as status_file

    while True:
        st = status_file.read_status(data_dir)
        if st is not None and st.running and st.start_time >= session_floor:
            if device_state:
                try:
                    status_file.set_devices(
                        data_dir,
                        mic_device=device_state.get("mic"),
                        system_device=device_state.get("system"),
                    )
                except OSError as exc:
                    logger.warning(
                        f"Socket supervisor: could not stamp device fields ({exc})"
                    )
            return
        await asyncio.sleep(_DEVICE_FLUSH_POLL_SEC)


class CapturerTeardownError(RuntimeError):
    """The supervisor could not retire its owned capturer process group."""


def _run_socket_supervisor(rest: list[str], *, config=None) -> int:
    """Synchronous entry: drive the async socket session, mirror dual.main's rc.

    Returns 0 on a clean recorder shutdown, non-zero on any fail-loud path
    (missing/failed capturer, sockets that never appeared, capturer death
    mid-session, or an STT preflight failure).
    """
    from loguru import logger

    from onoats._event_loop import run_bounded_event_loop
    from onoats.config import ConfigError
    from onoats.runtime import (
        RecorderAlreadyRunningError,
        SttPreflightError,
        _mask_log_text,
    )
    from onoats.transports import SocketHandshakeError

    async def _run_handled() -> int:
        try:
            return await _supervise_socket_session(rest, config=config)
        except (
            SttPreflightError,
            RecorderAlreadyRunningError,
            ConfigError,
        ) as exc:
            # Mirror dual.main: actionable hint, not a traceback.
            print(_mask_log_text(f"\n{exc}\n"), file=sys.stderr)
            return 1
        except (
            SocketHandshakeError,
            CapturerTeardownError,
            OSError,
            ValueError,
        ) as exc:
            # Controlled socket-mode failures are clean non-zero exits. Unknown
            # programming failures propagate through the shared loop owner.
            logger.error(
                f"Socket supervisor: recorder failed to start ({exc!r}); "
                "exiting non-zero."
            )
            return 1

    def _report_cleanup_failure() -> None:
        # The async supervisor has already completed its authoritative capturer,
        # socket-directory, and environment cleanup.  Do not return through the
        # interpreter with a cancellation-resistant recorder task: Python's
        # normal asyncio.run shutdown would await it without a deadline.
        logger.error(
            "Socket supervisor: event-loop cleanup exceeded its absolute "
            "deadline after owned-resource cleanup; forcing process exit."
        )

    return run_bounded_event_loop(
        _run_handled(),
        cancel_timeout=_RECORDER_DRAIN_GRACE_SEC,
        hard_exit=_SUPERVISOR_HARD_EXIT,
        on_cleanup_failure=_report_cleanup_failure,
    )


async def _supervise_socket_session(rest: list[str], *, config=None) -> int:
    """Run one socket Start; ``start_record`` owns its signals and its status."""
    from onoats.dual import _apply_recorder_args, _parse_args
    from onoats.runtime import _acquire_instance_lock
    from onoats.start_record import run_start

    # As in dual.main, and before the lock: the same warning and category check.
    args = _parse_args(rest)
    rc = _apply_recorder_args(args)
    if rc is not None:
        return rc

    # One canonical data-dir resolution per session. Every status write (the
    # Start's records and the recorder's own stamps, passed down through
    # _run_recorder_with_capturer to run_onoats_dual) uses this single value, so
    # an env-configured non-default dir can never land the early-exit status in a
    # different place than the session records.
    data_dir = _resolve_data_dir()

    # The single-instance slot is claimed BEFORE spawning the capturer. The capturer
    # is the expensive, externally-visible side effect (a CoreAudio process tap, a
    # TCC prompt, device acquisition); a losing concurrent start must refuse here,
    # raising RecorderAlreadyRunningError (caught by _run_socket_supervisor: rc=1),
    # rather than spawn a second capturer and only fail after touching hardware.
    # Idempotent + held for the process lifetime; the recorder's later acquires
    # (run_onoats_dual / _write_pid_file) are no-ops, and the kernel frees the lock
    # on exit (so the slot stays ours through the capturer teardown).
    return await run_start(
        lambda start_record: _supervise_socket_session_inner(
            args, data_dir, start_record, config=config
        ),
        data_dir,
        audio_source="socket",
        acquire_lock=lambda: _acquire_instance_lock(data_dir / ".active"),
    )


async def _supervise_socket_session_inner(
    args, data_dir, start_record, *, config=None
) -> int:
    """Mint sockets + nonce, spawn the capturer, run the recorder, tear down.

    Runs the recorder and a capturer-exit watcher concurrently in one event
    loop. Whichever finishes first decides teardown:

    * recorder finishes first  → normal shutdown / EndFrame: stop the capturer,
      return the recorder's rc (0 on clean exit).
    * capturer finishes first  → the capturer died: the recorder's socket reader
      already saw EOF / read-idle, surfaced an ``ErrorFrame``, and is rotating
      the partial session. Give it a bounded grace to drain, force-cancel if it
      overruns, log loudly, and return non-zero.
    """
    import asyncio
    import secrets
    import shutil
    import tempfile

    from loguru import logger

    from onoats._closing import CancellationLedger

    capturer_bin = os.environ.get("ONOATS_CAPTURER_BIN", "").strip()
    if not capturer_bin:
        logger.error(
            "AUDIO_SOURCE=socket requires ONOATS_CAPTURER_BIN (path to the native "
            "capturer that writes framed PCM16 to the two branch sockets). It is "
            "unset; refusing to start. See docs/audio-socket-contract.md."
        )
        start_record.settle(
            1,
            exit_reason="capturer-start-failed",
            error="ONOATS_CAPTURER_BIN does not name the capturer",
        )
        return 1

    # 1. Private, supervisor-owned socket dir (0700). mkdtemp already creates the
    # dir 0700 and owner-only; a fresh per-generation dir means any stale socket
    # from a prior generation lives at a path the new recorder never references
    # (structurally unreachable — the primary stale-socket defense). The system
    # temp dir keeps the AF_UNIX path well under the macOS ~104-byte sun_path
    # limit (a data-dir-nested path can blow it).
    # Snapshot process-global state and initialize cleanup bookkeeping before
    # taking ownership of any resource. Once mkdtemp succeeds, every operation
    # is inside the authoritative cleanup boundary below.
    _prior_socket_env = {
        k: os.environ.get(k)
        for k in ("ONOATS_MIC_SOCKET", "ONOATS_SYSTEM_SOCKET", "ONOATS_CAPTURER_NONCE")
    }
    capturer_proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[None] | None = None
    # Latest device description per branch ("mic"/"system"), written by the
    # stderr reader and applied to this session's status record by the
    # deferred task in _run_recorder_with_capturer (the events usually outrun
    # the recorder's start write — see _apply_device_fields_when_recorded).
    device_state: dict[str, str] = {}
    # The branches whose permission prompt the capturer announced
    # (`ONOATS-EVENT waiting-for-permission`), in order, added by the stderr reader:
    # lets _wait_for_sockets extend its budget while a TCC prompt is pending.
    prompts: list[str] = []
    rc = 0
    startup_cancelled = False
    body_failed = False
    teardown_failed = False
    sock_dir = tempfile.mkdtemp(prefix="onoats-sock-")
    try:
        os.chmod(sock_dir, 0o700)
        mic_sock = os.path.join(sock_dir, MIC_SOCKET_NAME)
        system_sock = os.path.join(sock_dir, SYSTEM_SOCKET_NAME)

        # 2. Fresh generation nonce. A restarted capturer presents a new nonce in
        # its handshake; combined with the fresh dir this invalidates stale fds.
        nonce = secrets.token_hex(16)

        # 3. Point the recorder at the private-dir sockets AND the generation
        # nonce. Capture transports consume these values; the finally restores
        # the prior process-global state for later in-process callers.
        os.environ["ONOATS_MIC_SOCKET"] = mic_sock
        os.environ["ONOATS_SYSTEM_SOCKET"] = system_sock
        os.environ["ONOATS_CAPTURER_NONCE"] = nonce

        # Capture the one immutable recorder configuration only after the
        # generation socket values exist, but before any capture side effect. The
        # same object crosses supervisor preflight and the recorder entrypoint.
        from onoats.runtime import RecorderSessionConfig, _preflight_diarization

        session_config = RecorderSessionConfig.capture(config)
        if session_config.diarization:
            await _preflight_diarization(session_config)

        await start_record.check_stt(session_config)

        # 3b. Spawn the capturer pointed at both sockets. Pass the socket paths +
        # nonce via BOTH env and argv (documented in the contract doc) so a
        # capturer can read whichever it prefers.
        # Deny-by-default: the capturer gets ONLY the allowlisted runtime/OS vars
        # plus the socket paths + nonce — NOT the full recorder env. This keeps
        # STT/application secrets (DEEPGRAM_API_KEY, *_API_KEY/*_TOKEN/*_SECRET,
        # STT_*) out of a native child that never needs them. See
        # _CAPTURER_ENV_POLICY and docs/audio-socket-contract.md.
        capturer_env = _build_capturer_env(
            os.environ, mic_sock=mic_sock, system_sock=system_sock, nonce=nonce
        )
        logger.info(
            f"Socket supervisor: spawning capturer {capturer_bin!r} "
            f"(mic={mic_sock}, system={system_sock}, nonce={nonce[:8]}…)"
        )
        try:
            spawn_task = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    capturer_bin,
                    "--mic-socket",
                    mic_sock,
                    "--system-socket",
                    system_sock,
                    "--nonce",
                    nonce,
                    env=capturer_env,
                    # Phase 4: pipe stderr through the supervisor instead of
                    # inheriting the fd. The always-drain reader task below tees
                    # every line to our own stderr (so the menu bar's log redirect
                    # is unchanged) and parses ONOATS-EVENT lines into the status
                    # file. Process.wait() is deadlock-prone with a PIPE only if
                    # nothing drains it — the reader starts before any wait.
                    stderr=asyncio.subprocess.PIPE,
                    # Spawn the capturer in its OWN session/process group
                    # (start_new_session=True is the portable subprocess spelling of
                    # setsid). On POSIX a terminal Ctrl+C/SIGTERM is delivered to the
                    # whole foreground process group, so without this it would hit
                    # BOTH onoats and the capturer. Terminal signals must NOT reach
                    # the capturer: the supervisor owns capturer teardown explicitly
                    # via _stop_capturer (SIGTERM → bounded wait → SIGKILL on the
                    # whole process group) AFTER the recorder finishes. This
                    # isolation is what keeps a terminal Ctrl+C from killing the
                    # capturer out from under the recorder (which would be
                    # mis-classified as capturer-death, rc=1). The capturer can still
                    # exit first on a graceful stop by seeing its sockets closed; that
                    # rc=0 case is handled in _run_recorder_with_capturer.
                    start_new_session=True,
                )
            )
            try:
                capturer_proc = await asyncio.shield(spawn_task)
            except asyncio.CancelledError:
                # Cancellation during OS spawn must not lose the child handle.
                # Reap via the same authoritative finally as every later stop.
                capturer_proc = await spawn_task
                raise
        except OSError as exc:
            # Missing binary / permission denied launching it — fail loud.
            logger.error(
                f"Socket supervisor: could not spawn capturer {capturer_bin!r}: {exc}. "
                "AUDIO_SOURCE=socket cannot capture without it. "
                "See docs/audio-socket-contract.md."
            )
            start_record.settle(
                1,
                exit_reason="capturer-start-failed",
                error=f"could not start the capturer ({exc.strerror or exc})",
            )
            rc = 1
            return rc

        # 3c. Start the always-drain stderr reader IMMEDIATELY — before any
        # bounded wait — so a chatty capturer can never block on a full pipe
        # while we wait for its sockets, and prestart stderr still reaches the
        # log via the tee. Lifecycle: runs to pipe EOF (capturer death); the
        # `finally` below bounds its retirement so it can never extend
        # teardown. It must NOT be awaited alongside the recorder/capturer
        # race in _run_recorder_with_capturer — it is deliberately not a
        # participant there (EOF on stderr is not a lifecycle signal; process
        # exit is).
        stderr_task = asyncio.create_task(
            _drain_capturer_stderr(
                capturer_proc.stderr, data_dir, logger, device_state, prompts
            ),
            name="socket_supervisor_capturer_stderr",
        )

        # 4. Wait (bounded) for BOTH sockets to appear. If the capturer dies or
        # is too slow, fail loud rather than hang the recorder on a connect that
        # never succeeds.
        ready = await _wait_for_sockets(
            capturer_proc,
            (mic_sock, system_sock),
            logger,
            on_wait=start_record.wait,
            prompts=prompts,
        )
        if not ready:
            # _wait_for_sockets already logged the cause (capturer death / timeout).
            # Read the exit code BEFORE stopping: _stop_capturer always reaps,
            # so reading afterwards would mis-stamp a hung-but-alive capturer
            # (a start-timeout) with the SIGTERM exit code as
            # "capturer-start-failed" instead of "capturer-start-timeout".
            rc_cap = capturer_proc.returncode
            # A stop signal that lands here waits: the Start has failed already, and
            # a cancellation would turn that into a clean stop.
            await CancellationLedger().run_to_completion(
                _stop_capturer(capturer_proc, logger)
            )
            if rc_cap is not None:
                exit_reason = _CAPTURER_RC_REASONS.get(rc_cap, "capturer-start-failed")
                last_error = (
                    f"capturer exited (rc={rc_cap}) before creating its sockets"
                )
            else:
                exit_reason = "capturer-start-timeout"
                last_error = "capturer did not create its sockets in time"
                if prompts and prompts[-1] == "mic":
                    last_error += (
                        " (the microphone permission prompt may still be unanswered — "
                        "see System Settings ▸ Privacy & Security ▸ Microphone)"
                    )
                elif prompts:
                    # The wait was already extended (the event is emitted on
                    # every start): name both causes, a never-answered TCC prompt
                    # and a coreaudiod too slow to finish the mic start, so
                    # either is diagnosable from the status file.
                    last_error += (
                        " (the system-audio permission prompt may still be "
                        "unanswered — see System Settings ▸ Privacy & Security "
                        "▸ Screen & System Audio Recording — or macOS audio is "
                        "slow to respond)"
                    )
            start_record.settle(1, exit_reason=exit_reason, error=last_error)
            rc = 1
            return rc
        start_record.wait_is_over()  # the permission prompt, if it was shown

        # 5. Run the recorder against the sockets, watching the capturer
        # concurrently so its death tears the session down.
        rc = await _run_recorder_with_capturer(
            args,
            capturer_proc,
            logger,
            data_dir,
            device_state,
            session_config=session_config,
            start_record=start_record,
        )
    except asyncio.CancelledError:
        startup_cancelled = True
        raise
    except BaseException:
        body_failed = True
        raise
    finally:
        # Authoritative teardown. Contract: see _run_teardown_step. Every
        # awaited step is bounded on its own and run through that one helper,
        # so neither a step's own failure nor a cancellation landing here (a
        # startup signal arriving after the body already finished or failed)
        # can skip a later step or replace the body's own outcome; the socket
        # dir and env restore sit in an inner `finally` so they run even if
        # something unforeseen escapes the awaited steps.
        teardown_ledger = CancellationLedger()
        try:
            if capturer_proc is not None:
                completed, teardown_ok = await _run_teardown_step(
                    teardown_ledger,
                    _stop_capturer(capturer_proc, logger),
                    logger,
                    "stopping the capturer process group",
                    affects_rc=True,
                )
                if not (completed and teardown_ok):
                    # A raised/cancelled stop proves nothing about the group:
                    # it may still be alive, exactly like a reported survivor.
                    teardown_failed = True
                    rc = 1
            if stderr_task is not None:
                # The capturer group is gone, so the pipe's EOF is imminent —
                # give the reader a bounded grace to consume it (flushing any
                # final lines to the log), then cancel. Bounded so a leaked fd
                # can never hang teardown. A failed reader is logged only: the
                # capturer group is already retired, so it cannot change rc.
                await _run_teardown_step(
                    teardown_ledger,
                    _await_stderr_reader(stderr_task),
                    logger,
                    "retiring the capturer stderr reader",
                    affects_rc=False,
                )
        finally:
            # Remove the private socket dir. Best-effort: a leftover here is
            # harmless (next generation mints a new one), but tidy up so private
            # dirs don't accumulate under the system temp root across restarts.
            try:
                shutil.rmtree(sock_dir, ignore_errors=True)
            except OSError:
                pass
            # Restore the socket env vars to their prior state so we don't leak
            # our private-dir paths into a subsequent in-process caller.
            for key, prior in _prior_socket_env.items():
                if prior is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prior
            # A stop is clean only if the teardown was. A body that failed has a
            # reason of its own, which run_start records.
            if teardown_failed and not body_failed:
                start_record.add_verdict(
                    1,
                    exit_reason="capturer-teardown-failed",
                    error="the capturer could not be stopped",
                    keep_failure=True,
                )
        if startup_cancelled and teardown_failed:
            # The outer startup-signal owner normally maps cancellation to rc=0.
            # A surviving capturer group is stronger evidence, but report it only
            # after every owned resource and process-global override is cleaned.
            raise CapturerTeardownError(
                "capturer process group survived bounded teardown"
            )
        if not startup_cancelled and not body_failed and rc == 0:
            # A deferred cancellation surfaces only when the body produced no
            # stronger outcome. A start failure (exception) or a non-zero rc
            # stays authoritative and is never masked as a clean stop.
            teardown_ledger.raise_if_cancelled()

    return rc


async def _run_teardown_step(ledger, awaitable, logger, label, *, affects_rc):
    """Run one supervisor teardown step; return ``(completed, value)``.

    The single owner of step-outcome handling for the authoritative teardown
    ``finally`` in ``_supervise_socket_session_inner``. It never raises
    ``Exception`` or a step's own cancellation, so a later step can never be
    skipped by an earlier one.

    Contract — steps are (1) stop capturer group, (2) retire stderr reader,
    then, in an inner ``finally`` that always runs, (3) rmtree the socket dir
    and (4) restore the socket env vars:

    ================  =====================  ================================
    step outcome      this helper            supervisor
    ================  =====================  ================================
    ok                ``(True, value)``      step (1): ``value`` False is a
                                             surviving group →
                                             ``teardown_failed``
    raises Exception  ERROR (1) / WARNING    (1): ``teardown_failed`` (group
                      (2), redacted text;    may be alive); (2): logged only,
                      ``(False, None)``      rc unchanged
    cancelled by the  ``ledger.remember``;   as "raises"; the cancellation is
    step itself       logged;                replayed per the rule below
                      ``(False, None)``
    ================  =====================  ================================

    Caller cancellation (none / lands while a step runs / lands in the same
    turn a step finishes) is remembered by ``ledger.run_to_completion`` and
    never abandons the step nor discards its outcome. Then, for every body
    outcome: all later steps run; (3) and (4) ALWAYS run;
    ``teardown_failed`` forces rc=1 (``rc==0`` / ``rc!=0`` bodies) or raises
    ``CapturerTeardownError`` (startup-cancelled body); a body exception or a
    non-zero rc stays authoritative; a remembered cancellation is replayed
    only when the body was not cancelled, did not raise, and rc is still 0.
    """
    import asyncio

    from onoats._redact import safe_exc_text

    log = logger.error if affects_rc else logger.warning
    try:
        return True, await ledger.run_to_completion(awaitable)
    except asyncio.CancelledError as exc:
        # run_to_completion propagates only a cancellation of the step itself
        # (possibly coinciding with a caller cancellation): never swallow it.
        ledger.remember(exc)
        log(f"Socket supervisor: teardown step failed ({label}): cancelled")
    except Exception as exc:
        log(
            f"Socket supervisor: teardown step failed ({label}): "
            f"{type(exc).__name__}: {safe_exc_text(exc)}"
        )
    return False, None


async def _await_stderr_reader(stderr_task) -> None:
    """Bounded retirement of the capturer stderr reader."""
    import asyncio

    try:
        # wait_for cancels (and awaits) the task itself on timeout.
        await asyncio.wait_for(stderr_task, timeout=_STDERR_READER_GRACE_SEC)
    except TimeoutError:
        pass


async def _wait_for_sockets(
    capturer_proc, socket_paths, logger, *, on_wait=None, prompts=None
) -> bool:
    """Wait (bounded) for every path in ``socket_paths`` to exist.

    Returns ``True`` once all sockets exist. Returns ``False`` — having logged
    the cause loudly — if the capturer exits before the sockets appear or the
    bounded timeout elapses. A short poll loop is used rather than inotify so the
    behaviour is identical on macOS / Linux and trivially testable.

    Two modes, selected by the keyword args: with ``on_wait`` and
    ``prompts`` both ``None`` (the default) this is a pure,
    side-effect-free poller; with both supplied it additionally coordinates the
    permission-wait below (reads the announced prompts, may extend the deadline,
    and passes the note about it to ``on_wait``).

    The capturer makes both TCC-prompting calls (the microphone request, then the
    tap) BEFORE binding its sockets, each announced by ``ONOATS-EVENT
    waiting-for-permission`` (relayed here via ``prompts``, filled by the stderr
    reader). A pending prompt therefore looks exactly like a pre-socket hang — so
    when the base budget expires with a prompt announced, the wait is extended by
    ``_PERMISSION_WAIT_EXTRA_SEC`` and the pending prompt is surfaced in the status
    file (a fresh record the recorder's own start write later replaces). A prompt
    announced during that wait gets its own full extension and note at once: the user
    may have answered the first one at its last second. Without an event, the base
    ``capturer-start-timeout`` behaviour is unchanged.
    """
    import asyncio
    import time

    started = time.monotonic()
    deadline = started + _SOCKET_WAIT_TIMEOUT_SEC
    extended = 0  # how many of the announced prompts have had their extension
    while True:
        if all(os.path.exists(p) for p in socket_paths):
            logger.info("Socket supervisor: both branch sockets are present")
            return True

        # Capturer died before binding both sockets → permission denied / crash
        # at startup. Fail loud.
        if capturer_proc.returncode is not None:
            logger.error(
                "Socket supervisor: capturer exited (rc="
                f"{capturer_proc.returncode}) before both sockets appeared — it "
                "likely failed to start capture (permission denied / no device). "
                "AUDIO_SOURCE=socket cannot record. See docs/audio-socket-contract.md."
            )
            return False

        now = time.monotonic()
        if prompts and extended < len(prompts) and (extended or now >= deadline):
            extended = len(prompts)
            deadline = now + _PERMISSION_WAIT_EXTRA_SEC
            mic = prompts[-1] == "mic"
            logger.info(
                "Socket supervisor: capturer announced waiting-for-permission "
                "and its sockets have not appeared — the "
                f"{'microphone' if mic else 'system-audio'} permission prompt is "
                f"likely pending; waiting up to {_PERMISSION_WAIT_EXTRA_SEC:.0f}s more."
            )
            if on_wait is not None:
                on_wait(_MIC_PERMISSION_WAIT_NOTE if mic else _PERMISSION_WAIT_NOTE)
            continue
        if now >= deadline:
            missing = [p for p in socket_paths if not os.path.exists(p)]
            logger.error(
                "Socket supervisor: capturer did not create "
                f"{missing} within {now - started:.1f}s — refusing to start "
                "the recorder rather than hang on a connect that never succeeds."
            )
            return False

        await asyncio.sleep(_SOCKET_WAIT_POLL_SEC)


async def _drain_recorder_bounded(recorder_task, logger, cause: str) -> bool:
    """Wait up to ``_RECORDER_DRAIN_GRACE_SEC`` for the recorder to finish.

    Returns ``True`` if it finished in time, ``False`` if the grace expired and it
    was force-cancelled (so the supervisor never hangs). An exception raised by the
    recorder propagates to the caller. ``cause`` completes the overrun WARNING
    ("... within Ns <cause> — force-cancelling.").
    """
    import asyncio

    done, _pending = await asyncio.wait(
        {recorder_task}, timeout=_RECORDER_DRAIN_GRACE_SEC
    )
    if recorder_task in done:
        recorder_task.result()  # propagate a recorder failure
        return True
    logger.warning(
        "Socket supervisor: recorder did not finish draining within "
        f"{_RECORDER_DRAIN_GRACE_SEC}s {cause} — force-cancelling."
    )
    # Cancellation is a request, not a deadline: a coroutine may catch and
    # suppress CancelledError.  Do not await it here or the bounded supervisor
    # path would become unbounded again.
    recorder_task.cancel()
    return False


def _settle_recorder_rc(rc, logger, start_record) -> int:
    """Map a finished recorder's return code to the supervisor rc (fail-loud).

    Shared by both paths on which the recorder finishes by itself — it won the
    race against the capturer, or it drained after a stop request the capturer
    outran — so a non-zero recorder rc (a fatal ErrorFrame) is logged and stamped
    identically on both.
    """
    rc = rc if rc is not None else 0
    if rc != 0:
        logger.error(
            f"Socket supervisor: recorder exited non-zero (rc={rc}) — a "
            "capture branch surfaced a fatal ErrorFrame (silent/failed "
            "capturer); stopping capturer and exiting non-zero."
        )
        # The recorder already wrote running=false + a fatal_error_frame
        # reason; enrich it with the supervisor's final rc so `onoats status`
        # / the menu bar can show the exit code.
        start_record.add_verdict(rc, exit_reason="fatal_error_frame")
    else:
        logger.info("Socket supervisor: recorder exited; stopping capturer")
    return rc


async def _run_recorder_with_capturer(
    args,
    capturer_proc,
    logger,
    data_dir,
    device_state=None,
    *,
    session_config,
    start_record,
) -> int:
    """Run the recorder + a capturer-death watcher; return the supervisor rc.

    ``args`` are the parsed and checked recorder arguments. ``start_record`` takes
    the supervisor's verdicts; it never touches an older session's record.

    ``session_config`` is the supervisor's per-Start ``RecorderSessionConfig``
    and is required: ``run_onoats_dual`` re-loads configuration when handed
    ``None``, so a missing snapshot is a ``TypeError`` here, never a silent
    second configuration read.

    The recorder (``run_onoats_dual``) installs its own signal handlers and runs
    the pipeline; on capturer death the socket transport surfaces an
    ``ErrorFrame`` which terminates the pipeline (fatal-error → pipeline cancel),
    so the recorder coroutine returns on its own and flushes+rotates via its
    ``finally`` shutdown path. The watcher is the backstop that turns that into a
    non-zero supervisor exit and force-cancels the recorder if it overruns the
    drain grace.
    """
    if session_config is None:
        raise TypeError(
            "_run_recorder_with_capturer() requires a per-Start session_config"
        )
    import asyncio
    import time

    from onoats import runtime
    from onoats.dual import run_onoats_dual

    # A stop flag left over from an earlier in-process run must not make a
    # capturer death during this session's long startup look like a requested stop.
    runtime.reset_graceful_shutdown_requested()

    # Any write_running at/after this instant belongs to THIS session — the
    # deferred device-apply task keys on it so it never stamps a stale record.
    session_floor = time.time()
    # The per-Start snapshot is required (keyword-only, no default, never None)
    # and passed unconditionally: a caller that omits it, or a recorder that
    # cannot accept it, fails loudly (TypeError) rather than silently
    # re-loading config ("One immutable recorder configuration per Start").
    recorder_task = asyncio.create_task(
        run_onoats_dual(
            live_terminal=args.live_terminal,
            locked_category=args.category,
            data_dir=data_dir,
            session_config=session_config,
        ),
        name="socket_supervisor_recorder",
    )
    capturer_task = asyncio.create_task(
        capturer_proc.wait(), name="socket_supervisor_capturer_wait"
    )
    # Deferred device-field apply (see _apply_device_fields_when_recorded). It
    # is NOT a participant in the recorder/capturer race below — the finally
    # retires it so it can never extend a bounded wait or outlive the session.
    device_flush_task = (
        asyncio.create_task(
            _apply_device_fields_when_recorded(
                data_dir, device_state, session_floor, logger
            ),
            name="socket_supervisor_device_flush",
        )
        if device_state is not None
        else None
    )

    # Set once the capturer died, which is a failure whatever happens next.
    death_reason = None

    def capturer_died() -> int:
        start_record.add_verdict(
            1,
            exit_reason=death_reason,
            error="capturer exited mid-session; partial recording rotated to pending/",
        )
        return 1

    try:
        done, _pending = await asyncio.wait(
            {recorder_task, capturer_task}, return_when=asyncio.FIRST_COMPLETED
        )

        if recorder_task in done and capturer_task not in done:
            # The recorder coroutine finished. Re-await to surface any exception
            # (the caller maps SttPreflightError to rc=1), then honour its return
            # code: run_onoats_dual returns non-zero when the pipeline ended via a
            # fatal ErrorFrame (e.g. a silent/dead capturer tripped the read-idle
            # watchdog) rather than a clean shutdown. That must propagate as a
            # non-zero supervisor exit per the fail-loud contract — the capturer
            # process is still alive (capturer_task pending), so we cannot infer
            # success from "recorder finished first".
            recorder_rc = recorder_task.result()  # re-raise before delaying teardown
            if recorder_rc not in (None, 0):
                try:
                    late_capturer_rc = await asyncio.wait_for(
                        asyncio.shield(capturer_task),
                        timeout=_CAPTURER_REASON_GRACE_SEC,
                    )
                except TimeoutError:
                    late_capturer_rc = None
                if late_capturer_rc in _CAPTURER_RC_REASONS:
                    exit_reason = _CAPTURER_RC_REASONS[late_capturer_rc]
                    logger.error(
                        "Socket supervisor: recorder ended on a fatal ErrorFrame "
                        f"just before capturer rc={late_capturer_rc}; preserving "
                        f"the distinct {exit_reason} reason."
                    )
                    start_record.add_verdict(
                        1,
                        exit_reason=exit_reason,
                        error=(
                            "capturer exited during recorder error drain; partial "
                            "recording rotated to pending/"
                        ),
                    )
                    return 1
            capturer_task.cancel()
            try:
                await capturer_task
            except (asyncio.CancelledError, ProcessLookupError):
                pass
            return _settle_recorder_rc(
                recorder_rc,
                logger,
                start_record,
            )

        # Capturer finished first → it died mid-session. The recorder's own
        # ErrorFrame path is draining (flush + rotate). Give it a bounded grace, then
        # force-cancel so the supervisor never hangs.
        #
        # Contract (Interpretation A): a capturer that exits BEFORE the recorder is
        # ALWAYS a fail-loud event, even on a clean rc=0. The supervisor outlives the
        # capturer by design — it stops the capturer when the recorder ends, never the
        # reverse — so any capturer-initiated exit means the audio stream ended
        # mid-session and the recording is truncated regardless of exit code.
        # The ONE exemption is a stop WE asked for: after the first SIGINT/SIGTERM
        # the recorder's drain closes the capture sockets, so the capturer exits 0
        # on "peer closed" before the drain ends (handled just below). A general
        # capturer-originated "clean stop" signal stays reserved for the Phase-4
        # exit-code contract (see docs/audio-socket-contract.md).
        rc = capturer_task.result()
        if rc == 0 and runtime.graceful_shutdown_requested():
            # A stop signal (onoats stop / Ctrl+C) arrived FIRST: the recorder's
            # drain closed the capture sockets, so the capturer saw "peer closed"
            # and exited 0 before the drain finished. That is the stop working,
            # not the audio stream dying. Only rc=0 after the signal qualifies; a
            # non-zero exit, or any exit before a signal, stays fail-loud below.
            logger.info(
                "Socket supervisor: capturer exited after the stop request (rc=0, "
                "its sockets closed during the recorder's drain); waiting for the "
                "recorder to finish"
            )
            if not await _drain_recorder_bounded(
                recorder_task, logger, "after the stop request"
            ):
                # Same as the capturer-death path below: a force-cancelled
                # recorder may never have written its stopped record, so flip the
                # lingering running=true one and name the cause.
                start_record.add_verdict(
                    1,
                    exit_reason="recorder-drain-timeout",
                    error=(
                        "recorder did not finish draining after the stop request; "
                        "force-cancelled"
                    ),
                )
                return 1
            return _settle_recorder_rc(recorder_task.result(), logger, start_record)
        logger.error(
            f"Socket supervisor: capturer exited mid-session (rc={rc}); the recorder "
            "branch surfaced an ErrorFrame and is rotating the partial session. "
            "Supervisor will exit non-zero (capturer-exit-before-recorder is always "
            "fail-loud, even on rc=0)."
        )
        # The supervisor alone knows this was a capturer-death (not the recorder's own
        # ErrorFrame). Stamp the specific reason: the capturer's exit-code contract
        # (Support.swift ExitCode: 10=mic denied, 11=system-audio failed) is the only
        # way the menu bar / `onoats status` can show WHY a start failed, not just
        # that it crashed. Anything else — including rc=0 — is "capturer-crash".
        # If the recorder was force-cancelled before writing its stopped record,
        # this also flips the lingering running=true start record to stopped.
        death_reason = _CAPTURER_RC_REASONS.get(rc, "capturer-crash")
        try:
            await _drain_recorder_bounded(recorder_task, logger, "after capturer death")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The recorder may surface its own teardown error; we already log + exit
            # non-zero for the capturer death, so just record it.
            logger.warning(f"Socket supervisor: recorder drain raised: {exc}")
        return capturer_died()
    except asyncio.CancelledError:
        # Startup signals cancel the supervisor before the recorder has its
        # own drain handlers. Retire the preflight/recorder task before the
        # outer finally tears down capture; do not leave it running orphaned.
        recorder_task.cancel()
        capturer_task.cancel()
        _done, pending = await asyncio.wait(
            {recorder_task, capturer_task}, timeout=_RECORDER_DRAIN_GRACE_SEC
        )
        if recorder_task in pending:
            start_record.add_verdict(
                1,
                exit_reason="recorder-drain-timeout",
                error=(
                    "recorder suppressed startup cancellation past its bounded "
                    "drain grace; supervisor forced process exit"
                ),
            )
            await _stop_capturer(capturer_proc, logger)
            _SUPERVISOR_HARD_EXIT(1)
        if death_reason is not None:
            return capturer_died()
        raise
    finally:
        if device_flush_task is not None:
            device_flush_task.cancel()
            try:
                await device_flush_task
            except asyncio.CancelledError:
                pass


def _signal_capturer_group(capturer_proc, sig, logger) -> bool:
    """Send ``sig`` to the capturer's entire process group.

    The capturer is spawned with ``start_new_session=True`` (see
    ``_supervise_socket_session``), which makes it a session/process-group
    leader, so its **PGID is equal to its PID by construction**. We target the
    group by that PID rather than resolving it with ``os.getpgid``: once the
    leader has been reaped (the crash path — asyncio sets ``returncode`` only
    after reaping), ``os.getpgid`` raises ``ProcessLookupError`` even though the
    group can still hold living children. The kernel keeps the PGID reserved
    while the group is non-empty, so ``os.killpg(pid, …)`` still reaches those
    children and we can sweep them.

    Signalling only the lone PID would orphan any helper/child the capturer
    spawned (a wrapper script, a CoreAudio helper) — leaving it holding the
    audio device after the supervisor reports success and removes the socket
    dir.

    Returns True if a signal was delivered (group/process existed), False if it
    was already gone. ``sig`` may be ``0`` to probe existence without delivering
    a signal. Falls back to a single-PID signal on platforms without process
    groups (``os.killpg`` unavailable, e.g. Windows).
    """
    pid = capturer_proc.pid
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False
    except AttributeError:
        # No process-group support (e.g. Windows) — fall through to per-PID.
        pass
    except OSError as exc:
        logger.warning(
            f"Socket supervisor: killpg({pid}, {sig}) failed ({exc}); "
            "falling back to single-process signal."
        )
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False


async def _stop_capturer(capturer_proc, logger) -> bool:
    """Stop the capturer's whole process group: SIGTERM, bounded grace, then
    SIGKILL. Idempotent.

    Signals the process group rather than the lone capturer PID, so a
    helper/child the capturer spawned cannot survive teardown holding the audio
    device — including on the **crash path**, where the capturer *leader* has
    already exited (``returncode`` set) but its children may still be alive.
    See ``_signal_capturer_group``.
    """
    import asyncio

    leader_alive = capturer_proc.returncode is None
    # SIGTERM the whole group. If nothing in the group is left, we're done.
    if not _signal_capturer_group(capturer_proc, signal.SIGTERM, logger):
        return True

    # Give the group a bounded grace to exit on SIGTERM. When the leader is
    # still alive we await it directly. When it has already been reaped (crash
    # path) we cannot await it, so we poll the group with signal 0 until it
    # drains or the grace elapses.
    loop = asyncio.get_running_loop()
    term_deadline = loop.time() + _CAPTURER_TERM_GRACE_SEC
    if leader_alive:
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(
                capturer_proc.wait(),
                timeout=max(0.0, term_deadline - loop.time()),
            )
    while loop.time() < term_deadline:
        if not _signal_capturer_group(capturer_proc, 0, logger):
            return True
        await asyncio.sleep(min(0.05, max(0.0, term_deadline - loop.time())))

    # Stragglers remain (a live leader that ignored SIGTERM, or orphaned
    # children of a dead leader) — SIGKILL the whole group.
    if _signal_capturer_group(capturer_proc, signal.SIGKILL, logger):
        logger.warning(
            "Socket supervisor: capturer process group did not exit on SIGTERM "
            f"within {_CAPTURER_TERM_GRACE_SEC}s — sent SIGKILL to the group."
        )
    kill_deadline = loop.time() + _CAPTURER_KILL_REAP_GRACE_SEC
    if capturer_proc.returncode is None:
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(
                capturer_proc.wait(),
                timeout=max(0.0, kill_deadline - loop.time()),
            )
    while loop.time() < kill_deadline:
        if not _signal_capturer_group(capturer_proc, 0, logger):
            return True
        await asyncio.sleep(min(0.05, max(0.0, kill_deadline - loop.time())))
    survivor = _signal_capturer_group(capturer_proc, 0, logger)
    if survivor:
        logger.error(
            "Socket supervisor: capturer process group survived bounded "
            f"SIGTERM/SIGKILL teardown (pid/pgid={capturer_proc.pid})"
        )
    return not survivor


def _cmd_bot_single(rest: list[str]) -> int:
    from onoats.__main__ import main as single_main

    return single_main(rest)


def _cmd_convert(rest: list[str]) -> int:
    """Render pending sessions. ``onoats convert --once`` supersedes the P3
    ``python -m onoats.convert --once`` entry (which still works)."""
    from onoats.convert import main as convert_main

    # The converter's own parser requires --once; default to it so a bare
    # `onoats convert` does the obvious thing rather than erroring.
    if not rest:
        rest = ["--once"]
    return convert_main(rest)


def _compare_and_unlink_stale_pid(pid_path: Path, expected_record) -> None:
    """Remove a stale/dead pid file only if its complete record is unchanged.

    A blind ``unlink`` during stale cleanup can delete a NEWER recorder's pid
    file: ``stop``/``flush`` resolve an old dead/recycled pid as stale, but in the
    window before the unlink a fresh recorder may have won the single-instance
    lock and written its own pid file — a blind unlink would then orphan that live
    recorder from ``status``/``stop``/``flush``. Reuse the recorder's own
    fail-closed ownership check (``_remove_pid_file`` unlinks only on an exact pid
    match; a ``None``/foreign read is left in place). ``expected_pid is None`` (the
    file was unparseable when we resolved it) → skip entirely; a future start
    atomically replaces it (self-healing).
    """
    if expected_record is None:
        return
    from onoats._vendor.pid import compare_and_unlink_pid_record

    compare_and_unlink_pid_record(pid_path, expected_record)


def _send_generation_bound_command(command: str, rest: list[str], accepted: str) -> int:
    """The one implementation of ``onoats flush`` / ``onoats stop``.

    Arguments, generation verification, stale-pid cleanup and the control-socket
    exchange are identical for both commands; only the wire ``command`` and the
    acceptance wording differ, so a fix can never reach one and miss the other.
    Neither command falls back to PID signalling.
    """
    prog = f"onoats {command}"
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Data dir override (else $ONOATS_DATA_DIR / XDG default).",
    )
    parser.add_argument(
        "--expected-pid", type=int, default=None, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--expected-start-epoch", type=float, default=None, help=argparse.SUPPRESS
    )
    args = parser.parse_args(rest)
    if (args.expected_pid is None) != (args.expected_start_epoch is None):
        parser.error(
            "--expected-pid and --expected-start-epoch must be supplied together"
        )
    if args.expected_pid is not None and (
        args.expected_pid <= 0
        or not math.isfinite(args.expected_start_epoch)
        or args.expected_start_epoch <= 0
    ):
        parser.error("expected recorder identity must contain a positive pid and epoch")
    data_dir = Path(args.data_dir) if args.data_dir else None

    from onoats._vendor.pid import resolve_flush_target
    from onoats.control_socket import ControlError, send_control_command

    pid_path = _pid_path(data_dir)
    target = resolve_flush_target(
        pid_path,
        expected_pid=args.expected_pid,
        expected_start_epoch=args.expected_start_epoch,
    )
    if target.pid is None:
        # Identity could not be confirmed. Drop a now-untrustworthy pid file so
        # the next run starts clean, but never signal an unverified pid — and only
        # if it STILL records the stale pid we resolved (compare-and-unlink).
        if target.stale:
            _compare_and_unlink_stale_pid(pid_path, target.record)
        print(f"{prog}: {target.reason} (pid file {pid_path})", file=sys.stderr)
        return 1
    if target.record is None:
        print(f"{prog}: recorder identity is incomplete", file=sys.stderr)
        return 1
    try:
        response = send_control_command(
            data_dir or _resolve_data_dir(), target.record, command
        )
    except ControlError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    if not response.ok:
        print(f"{prog}: {response.message}", file=sys.stderr)
        return 1
    print(f"{prog}: recorder pid {target.record.pid} {accepted}")
    return 0


def _cmd_flush(rest: list[str]) -> int:
    """Ask the authenticated recorder generation to rotate its buffer.

    This is the seam an integrating consumer's ``flush`` pass-through execs. It
    resolves the pid from ``<data_dir>/.active/onoats.pid`` (marker
    ``onoats-bot``) under the forwarded ``ONOATS_DATA_DIR`` root.
    """
    return _send_generation_bound_command("flush", rest, "accepted flush")


def _cmd_stop(rest: list[str]) -> int:
    """Ask the authenticated recorder generation to shut down gracefully.

    The complete verified PID/start-epoch generation is sent to the recorder's
    own control socket. The recorder marks graceful shutdown before acknowledging;
    the command returns on acceptance, not confirmed process exit.
    """
    return _send_generation_bound_command("stop", rest, "accepted graceful shutdown")


def _cmd_devices(rest: list[str]) -> int:
    """List audio input/output devices (reuses the device picker's enumeration)."""
    argparse.ArgumentParser(prog="onoats devices").parse_args(rest)

    from onoats.config import load_config

    if load_config().audio_source == "socket":
        # This enumeration is PortAudio's view; the socket path never picks
        # from it — the native capturer binds the system default input and a
        # global system-output tap. `onoats status` shows what a running
        # session actually bound.
        print(
            "note: AUDIO_SOURCE=socket — this list is PortAudio-only and not "
            "what the recorder uses. The native capturer captures the system "
            "default input (mic) and the default-output tap (system audio); "
            "see `onoats status` for the devices bound by a running session.\n"
        )

    from onoats.config.audio_devices import _shown_name, require_portaudio

    try:
        require_portaudio()
    except RuntimeError as exc:
        print(f"onoats devices: {exc}", file=sys.stderr)
        return 1

    import pyaudio

    pa = pyaudio.PyAudio()
    try:
        print("Input devices:")
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            if info["maxInputChannels"] > 0:
                print(
                    f"  [{i}] {_shown_name(info['name'])} "
                    f"({int(info['defaultSampleRate'])} Hz, "
                    f"{info['maxInputChannels']} ch)"
                )
        print("\nOutput devices:")
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            if info["maxOutputChannels"] > 0:
                print(
                    f"  [{i}] {_shown_name(info['name'])} "
                    f"({int(info['defaultSampleRate'])} Hz, "
                    f"{info['maxOutputChannels']} ch)"
                )
    finally:
        pa.terminate()
    return 0


def _identity_checked_liveness(data_dir: Path) -> status_module.Liveness:
    """The pid-authoritative ``status.Liveness`` both status outputs report.

    Aliveness is identity-checked (cmdline fingerprint), so a recycled pid behind
    a stale pid file is never reported as running. One owner, so ``status`` and
    ``status --json`` cannot disagree on running/pid.
    """
    from onoats import status as status_file
    from onoats._vendor.pid import fingerprint_matches, read_pid_record

    rec = read_pid_record(_pid_path(data_dir))
    return status_file.resolve_liveness(
        data_dir,
        read_pid=_read_pid,
        process_alive=lambda pid: (
            _process_alive(pid)
            and (rec is None or rec.pid != pid or fingerprint_matches(rec))
        ),
    )


def _status_json(data_dir_flag: str | None, app_view: bool) -> int:
    """``onoats status --json``: exactly one JSON object on stdout, exit 0."""
    from onoats import status_json

    try:
        obj = status_json.build_status(
            data_dir_flag=data_dir_flag,
            app_view=app_view,
            pre_apply_env=_PRE_APPLY_ENV,
            liveness=_identity_checked_liveness,
        )
    except Exception as exc:  # noqa: BLE001 - the contract is one JSON object, exit 0
        # e.g. a deleted working directory: ``os.path.abspath`` calls ``os.getcwd``.
        obj = status_json.failure_status(exc)
    sys.stdout.write(status_json.render(obj))
    return 0


def _status_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onoats status")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Data dir override (else $ONOATS_DATA_DIR / XDG default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print one machine-readable JSON object (see docs/status-json-contract.md).",
    )
    parser.add_argument(
        "--app-view",
        action="store_true",
        help="With --json: resolve values as Onoats.app launched by launchd would.",
    )
    return parser


def _is_status_json(command: str, rest: list[str]) -> bool:
    """True when argv is a well-formed ``status --json`` invocation.

    Parsed silently with the handler's own parser, so an abbreviation such as
    ``--js`` counts and a malformed argv (which the handler will reject) does not.
    """
    if command != "status":
        return False
    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            args = _status_parser().parse_args(rest)
    except SystemExit:
        return False
    return bool(args.json)


def _cmd_status(rest: list[str]) -> int:
    """Report recorder pid / running state + the resolved data dir."""
    parser = _status_parser()
    args = parser.parse_args(rest)
    if args.app_view and not args.json:
        parser.error("--app-view requires --json")
    if args.json:
        return _status_json(args.data_dir, args.app_view)
    data_dir = Path(args.data_dir) if args.data_dir else _resolve_data_dir()

    from onoats import status as status_file

    print(f"Data dir: {data_dir}")
    print(f"PID file: {_pid_path(data_dir)}")
    print(f"Status file: {status_file.status_path(data_dir)}")

    # pid-authoritative verdict; the status file supplies the rich detail and the
    # off-diagonal staleness note (see status.resolve_liveness — the 4-cell table).
    live = _identity_checked_liveness(data_dir)
    st = live.status

    if live.alive:
        print(f"Recorder: RUNNING (pid {live.pid})")
    elif live.pid is not None:
        print(f"Recorder: stale pid file (pid {live.pid} not running)")
    else:
        print("Recorder: not running (no valid pid file)")
    if live.note:
        print(f"  note: {live.note}")

    if st is not None:
        if st.audio_source:
            print(f"  audio source: {st.audio_source}")
        if st.stt_label:
            print(f"  STT: {st.stt_label}")
        # Socket path: the devices the capturer actually bound (ONOATS-EVENT
        # device → status schema v2), updated on mid-session mic rebinds.
        if st.mic_device:
            print(f"  mic device: {st.mic_device}")
        if st.system_device:
            print(f"  system device: {st.system_device}")
        if st.warning:
            print(f"  warning: {st.warning}")
        if st.last_rotation_time is not None:
            print(f"  last rotation: {st.last_rotation_time}")
        # Surface WHY a start failed, not just liveness — the menu bar reads the
        # same fields.
        if st.exit_reason and st.exit_reason != "graceful":
            print(f"  exit reason: {st.exit_reason}")
        if st.last_error:
            print(f"  last error: {st.last_error}")
        if st.supervisor_rc is not None:
            print(f"  supervisor rc: {st.supervisor_rc}")

    # PortAudio fallback path: there are no capturer device events, so show the
    # configured [devices] names the recorder binds by — the wrong-device guard
    # for that path (an A/B finding: a stale name silently records the wrong
    # input). Printed even without a record, so it helps before first start —
    # but suppressed while a LIVE socket session is displayed (this shell's
    # config may resolve portaudio even though the running session, e.g.
    # menu-bar-launched, is socket; showing both blocks would mislead).
    from onoats.config import device_or_none, load_config
    from onoats.config.audio_devices import _shown_name

    def configured(device, unset: str) -> str:
        if device is None:
            return unset
        if device_or_none(device) is None:
            return "<not used: neither a device name nor an index>"
        return _shown_name(device)

    cfg = load_config()
    socket_session_live = live.alive and st is not None and st.audio_source == "socket"
    if cfg.audio_source != "socket" and not socket_session_live:
        mic = configured(cfg.mic_device, "<system default>")
        system = configured(cfg.system_device, "<not configured>")
        print(f"  configured mic (PortAudio): {mic} ({cfg.mic_device_source})")
        print(f"  configured system (PortAudio): {system} ({cfg.system_device_source})")
    return 0


def _cmd_deepgram_key(argv: list[str]) -> int:
    # Lazy: imports neither pipecat nor onoats.runtime (tests/test_onoats_imports.py).
    from onoats import deepgram_key

    return deepgram_key.main(argv)


def _print_version() -> int:
    """``onoats X.Y.Z`` and nothing else: the app parses this line."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        installed = version("onoats")
    except PackageNotFoundError:
        print("onoats: the installed version cannot be read", file=sys.stderr)
        return 1
    print(f"onoats {installed}")
    return 0


def _model_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onoats model",
        description="Check or download the local Whisper model.",
    )
    sub = parser.add_subparsers(dest="action", required=True, metavar="<action>")
    status = sub.add_parser(
        "status", help="Say whether the model is in the local cache (no network)."
    )
    status.add_argument("--json", action="store_true", help="One JSON line.")
    sub.add_parser("download", help="Download the model.")
    return parser


def _model_config():
    """The recorder's settings that choose the model; raises ``ValueError`` with a reason.

    Stricter than ``load_config``, which warns about a file it cannot read and goes on
    with the defaults: the answer, and the download, would be for a model that the user
    did not choose.
    """
    import tomllib

    from onoats.config import OnoatsConfig, config_toml_path, load_dev_env_for_command
    from onoats.effective import read_bounded_text

    load_dev_env_for_command()
    # The type of an error only: its text can quote the file.
    try:
        text, reason = read_bounded_text(str(config_toml_path()))
        raw = tomllib.loads(text or "")
    except Exception as exc:  # noqa: BLE001 - bad TOML, an unknown ~user
        raise ValueError(f"config.toml cannot be read ({type(exc).__name__})") from None
    if reason is not None:
        raise ValueError(f"config.toml is {reason}")
    cfg = OnoatsConfig(raw=raw)
    cfg.table("stt")  # raises here, not at the first setting that is read
    return cfg


def _cmd_model(rest: list[str]) -> int:
    """``onoats model status [--json] | download``, for the Whisper service only.

    Lazy: imports neither pipecat, ``onoats.runtime``, ``mlx`` nor ``mlx_whisper``
    (tests/test_onoats_imports.py). The model is the one the recorder would load,
    except that an install where ``mlx_whisper`` is present but broken counts as MLX.
    """
    from onoats._event_loop import exit_code_of

    # `download` uses run_in_own_thread, whose threads are daemons. One that Ctrl+C
    # left in native code can abort the interpreter's own shutdown.
    return exit_code_of(lambda: _model_main(rest))


def _model_main(rest: list[str]) -> int:
    """The command itself, without the process-end rule of :func:`_cmd_model`.

    Tests that leave a call running on purpose drive this, as they drive
    ``diarizer_cmd.main`` for `onoats diarizer`.
    """
    args = _model_parser().parse_args(rest)
    stderr = sys.stderr  # quiet_hub can still hold it back after Ctrl+C
    try:
        return _run_model(args)
    except KeyboardInterrupt:
        print(f"onoats model: {args.action} stopped", file=stderr, flush=True)
        return 130


def _run_model(args: argparse.Namespace) -> int:
    from onoats._install_advice import install_advice
    from onoats.config import KNOWN_STT_SERVICES
    from onoats.stt import whisper_download, whisper_model
    from onoats.stt.hf_hub import failure_text, quiet_hub

    try:
        cfg = _model_config()
    except ValueError as exc:
        print(f"onoats model: {exc}", file=sys.stderr)
        return 1
    if cfg.stt_service != "whisper":
        # The name only if it is one of ours: it can be a secret pasted into the
        # wrong setting.
        which = (
            cfg.stt_service if cfg.stt_service in KNOWN_STT_SERVICES else "configured"
        )
        print(
            f"onoats model: the {which} STT service has no local model to "
            "check or download; only whisper does.",
            file=sys.stderr,
        )
        return 2

    mlx = whisper_model.mlx_installed()
    if not mlx and whisper_model.mlx_required():
        # The recorder refuses this Start, so faster-whisper's model would be a
        # download that nothing loads.
        print(
            "onoats model: Whisper needs mlx-whisper on Apple Silicon, and it is not "
            f"installed, so there is no model to check or download. {install_advice('macos')}",
            file=sys.stderr,
        )
        return 1

    name = cfg.stt_model
    # Printed with the answer, or as part of a failure's one line.
    note = ""
    if mlx:
        model, known = whisper_model.resolve_mlx_repo(name)
        repo_id = model
        if not known:
            # Not the name: it can be a secret pasted into the wrong setting.
            note = (
                "the configured Whisper model name is unknown; using "
                f"{whisper_model.DEFAULT_MODEL}"
            )
    else:
        repo_id = whisper_model.resolve_cpu_repo(name)
        if repo_id is None:
            # Never the name (a secret can be pasted here), and no cached:false,
            # which would say the model can be downloaded.
            print(
                "onoats model: the configured Whisper model name is not one of "
                "faster-whisper's size names, so it can be neither checked nor "
                "downloaded here.",
                file=sys.stderr,
            )
            return 2
        model = name or whisper_model.CPU_DEFAULT_MODEL
    if os.path.isdir(model):
        # The recorder loads that folder, so nothing here is about ``repo_id``.
        print(
            "onoats model: a folder in the working directory has the name of the "
            "Whisper model, and the recorder loads that folder, so the model can be "
            "neither checked nor downloaded here.",
            file=sys.stderr,
        )
        return 2

    if args.action == "download":
        return _model_download(whisper_download, model, repo_id, mlx, note)

    try:
        with quiet_hub():
            cached = whisper_download.model_folder(model, mlx=mlx) is not None
    except whisper_download.WhisperModelError:
        cached = False
    except Exception as exc:  # noqa: BLE001 - one line, whatever it was
        _model_failed("status", failure_text(exc), note)
        return 1
    if args.json:
        import json

        print(
            json.dumps(
                {
                    "schema": 1,
                    "service": "whisper",
                    "repo_id": repo_id,
                    "cached": cached,
                },
                separators=(",", ":"),
            )
        )
    else:
        print("cached" if cached else "not cached")
    if note:
        print(f"onoats model: {note}.", file=sys.stderr)
    return 0


def _model_failed(what: str, why: str, note: str) -> None:
    line = f"onoats model: {what} failed ({why})"
    print(f"{line}; {note}" if note else line, file=sys.stderr)


def _model_download(
    whisper_download, model: str, repo_id: str, mlx: bool, note: str
) -> int:
    from onoats._event_loop import run_command_coroutine
    from onoats.stt.hf_hub import failure_text, quiet_hub, remove_old_partials

    # No progress line: a failed download writes one line, the error, and nothing
    # else (a progress line is not a failure's one line).
    try:
        with quiet_hub():
            remove_old_partials(repo_id)
            run_command_coroutine(
                lambda: whisper_download.ensure_whisper_model(
                    model, mlx=mlx, on_download=lambda: None
                )
            )
    except Exception as exc:  # noqa: BLE001 - every failure is one line
        why = failure_text(exc, whisper_download.WhisperModelError)
        _model_failed("download", why, note)
        return 1
    print("cached")
    if note:
        print(f"onoats model: {note}.", file=sys.stderr)
    return 0


def _cmd_diarizer(argv: list[str]) -> int:
    # Lazy: the status path imports no mlx and no onoats.runtime.
    from onoats import diarizer_cmd
    from onoats._event_loop import exit_code_of

    # Ctrl+C leaves the download running in its thread.
    return exit_code_of(lambda: diarizer_cmd.main(argv))


_HANDLERS = {
    "init": _cmd_init,
    "bot": _cmd_bot,
    "bot-single": _cmd_bot_single,
    "flush": _cmd_flush,
    "stop": _cmd_stop,
    "convert": _cmd_convert,
    "devices": _cmd_devices,
    "status": _cmd_status,
    "deepgram-key": _cmd_deepgram_key,
    "diarizer": _cmd_diarizer,
    "model": _cmd_model,
}


# These use no data folder, so [storage] of config.toml does not concern them.
_NO_DATA_DIR_COMMANDS = frozenset(
    {"init", "devices", "deepgram-key", "diarizer", "model"}
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onoats",
        description=(
            "onoats — Always-on Organized Audio Transcript System. "
            "A standalone voice recorder + self-contained markdown converter."
        ),
    )
    parser.add_argument(
        "--version", action="store_true", help="Print the installed version and exit."
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.add_parser("init", help="Guided first-run setup (config.toml + secrets.env).")
    sub.add_parser("bot", help="Dual-input recorder (mic + system loopback).")
    sub.add_parser("bot-single", help="Legacy single-input (mic-only) recorder.")
    sub.add_parser(
        "flush", help="Ask the running recorder to rotate its current buffer."
    )
    sub.add_parser(
        "stop",
        help="Ask the running recorder to stop gracefully (drain + final flush).",
    )
    sub.add_parser("convert", help="Render pending/*.jsonl into markdown transcripts.")
    sub.add_parser("devices", help="List audio input/output devices.")
    sub.add_parser("status", help="Report recorder pid / running state + data dir.")
    sub.add_parser(
        "deepgram-key",
        help="Save, check or remove the Deepgram API key (read from standard input).",
    )
    sub.add_parser(
        "diarizer", help="Check or download the speaker-labels (diarization) model."
    )
    sub.add_parser("model", help="Check or download the local Whisper model.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch ``onoats <command> [args...]``.

    Unknown options after the subcommand are forwarded verbatim to the
    subcommand's own parser (so e.g. ``onoats bot --help`` reaches the dual
    recorder's parser, and ``onoats convert --once`` reaches the converter).
    """
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()

    if raw == ["--version"]:
        return _print_version()

    # No command (or a bare -h/--help) → top-level help. Print + return 0
    # rather than letting argparse raise SystemExit, so callers get a clean rc.
    if not raw or raw[0] in ("-h", "--help"):
        parser.print_help()
        return 0

    command = raw[0]
    rest = raw[1:]
    handler = _HANDLERS.get(command)
    if handler is None:
        # Let argparse render the standard "invalid choice" error + usage. It accepts
        # some lines that do nothing here, such as `--version bot` and `--vers`.
        parser.parse_args(raw)
        parser.error("expected a command first, or --version on its own")
    # Honor config.toml [storage].data_dir for every command that uses a data folder
    # (env still wins).
    # `status --json` resolves the data root itself from _PRE_APPLY_ENV and must
    # print one JSON object whatever the config holds; the apply would raise on
    # invalid UTF-8 or an unknown ~user, and block on a FIFO.
    global _PRE_APPLY_ENV
    _PRE_APPLY_ENV = dict(os.environ)

    def run() -> int:
        from onoats.config import ConfigTableError

        try:
            if command not in _NO_DATA_DIR_COMMANDS and not _is_status_json(
                command, rest
            ):
                _apply_config_data_dir()
            return handler(rest)
        except ConfigTableError as exc:
            print(f"onoats {command}: {exc}", file=sys.stderr)
            return 1

    if command in ("bot", "bot-single"):
        from onoats._event_loop import exit_code_of

        return exit_code_of(run)
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
