"""Phase 5a — recorder status file (liveness + failure state).

Covers the five slices the dev plan calls for:
  (a) schema round-trip (write → read → assert);
  (b) producer sequence — start (running=true) → rotation (last_rotation set) →
      stop (running=false), the exact call order dual.py makes, plus a wiring guard
      that dual.py actually invokes the producers at start/rotation/stop;
  (c) the 4-cell pid-backstop truth table (status running? × pid alive?);
  (d) atomic write — no half-JSON observable, no temp-file leak on failure;
  (e) failure-state propagation — a fail-loud exit writes
      last_error/exit_reason/supervisor_rc and `onoats status` surfaces it.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from onoats.status import (
    STATUS_SCHEMA_VERSION,
    Liveness,
    StatusRecord,
    _parse_warning_branches,
    _write_warning_field,
    mark_rotation,
    read_status,
    resolve_liveness,
    set_devices,
    set_warning_branch,
    stamp_supervisor_failure,
    status_path,
    write_prestart_waiting,
    write_running,
    write_status,
    write_stopped,
)


def _record(**over) -> StatusRecord:
    base = dict(
        schema=STATUS_SCHEMA_VERSION,
        pid=4242,
        start_time=1000.0,
        audio_source="socket",
        stt_label="mlx-whisper",
        running=True,
        last_rotation_time=None,
        last_error=None,
        exit_reason=None,
        supervisor_rc=None,
    )
    base.update(over)
    return StatusRecord(**base)


@pytest.mark.parametrize("mode", ["success", "false", "error"])
def test_initial_running_status_publication_is_fail_open_and_warns_once(
    tmp_path, monkeypatch, mode
):
    from onoats import runtime

    warnings: list[str] = []
    monkeypatch.setattr(runtime.logger, "warning", warnings.append)

    def writer(*_args, **_kwargs):
        if mode == "error":
            raise OSError("ws://secret:hunter2@status.invalid/path?token=leak")
        return mode != "false"

    monkeypatch.setattr(runtime._status_mod, "write_running", writer)
    result = runtime._write_status_running(
        tmp_path,
        audio_source="socket",
        stt_label="captured",
        start_epoch=100.0,
    )

    assert result is (mode == "success")
    assert len(warnings) == (0 if mode == "success" else 1)
    combined = "\n".join(warnings)
    assert "secret" not in combined and "hunter2" not in combined
    if mode != "success":
        assert "status and UI telemetry disabled for this run" in combined


# ---------------------------------------------------------------------------
# (a) schema round-trip
# ---------------------------------------------------------------------------


def test_round_trip_all_fields(tmp_path: Path):
    rec = _record(
        last_rotation_time=1234.5,
        last_error="boom",
        exit_reason="capturer-crash",
        supervisor_rc=1,
        running=False,
    )
    write_status(tmp_path, rec)
    assert read_status(tmp_path) == rec


def test_round_trip_minimal(tmp_path: Path):
    rec = _record()
    write_status(tmp_path, rec)
    got = read_status(tmp_path)
    assert got == rec
    assert got.schema == STATUS_SCHEMA_VERSION


def test_round_trip_v2_fields(tmp_path: Path):
    """Schema-v2 optionals (warning + device names) survive the round trip and
    default to None when absent."""
    rec = _record(
        warning="system: only zero samples for ~30 s — check the grant",
        mic_device="MacBook Pro Microphone (uid=abc)",
        system_device="Studio Display Speakers (uid=def)",
    )
    write_status(tmp_path, rec)
    assert read_status(tmp_path) == rec

    write_status(tmp_path, _record())
    got = read_status(tmp_path)
    assert (got.warning, got.mic_device, got.system_device) == (None, None, None)


def test_write_warning_field_sets_and_clears(tmp_path: Path):
    """Round-3 architecture finding: the public `set_warning` was a third,
    unguarded whole-field writer bypassing the branch grammar
    `format_warning_branch` is the choke point for, with zero production
    callers left. It is now the private `_write_warning_field`, which takes
    the record its single caller (`set_warning_branch`) has already read and
    gated, and does nothing but write the field."""
    write_running(tmp_path, pid=4242, audio_source="socket", stt_label="mlx-whisper")
    current = read_status(tmp_path)
    assert current is not None
    _write_warning_field(
        tmp_path,
        current,
        "mic: only zero samples for ~30 s — check hardware mute",
        {},
    )
    got = read_status(tmp_path)
    assert got is not None
    assert got.warning == "mic: only zero samples for ~30 s — check hardware mute"
    # The annotate must not clobber the session detail.
    assert got.running is True and got.audio_source == "socket"

    _write_warning_field(tmp_path, got, None, {})
    got = read_status(tmp_path)
    assert got is not None and got.warning is None


def test_status_module_exposes_no_unbranched_warning_writer():
    """The single-writer property is structural, not conventional: there must
    be no public way to write the `warning` field outside the branch grammar
    (`set_warning_branch`) and the preflight `write_running(warning=...)`
    seam, which itself routes through `format_warning_branch`."""
    import onoats.status as status_module

    assert not hasattr(status_module, "set_warning")


# ---------------------------------------------------------------------------
# (a1) write_running's `warning` kwarg — Phase 3 recovery-warning race fix
#
# Dev plan Phase 3: the preflight kickstart's on_recovery message fires
# BEFORE any running record exists (dual.py's preflight runs ahead of
# _write_status_running), so set_warning_branch (which requires an existing
# record) can't carry it — the message must be threaded straight into the
# start-of-session write instead.
# ---------------------------------------------------------------------------


def test_write_running_accepts_warning_kwarg(tmp_path: Path):
    write_running(
        tmp_path,
        pid=4242,
        audio_source="socket",
        stt_label="websocket",
        warning="stt: server restarted automatically (kickstarted pipecat.stt-server)",
    )
    got = read_status(tmp_path)
    assert got is not None
    assert (
        got.warning
        == "stt: server restarted automatically (kickstarted pipecat.stt-server)"
    )
    # Session detail must be intact alongside the warning.
    assert got.running is True and got.pid == 4242 and got.stt_label == "websocket"


def test_write_running_warning_defaults_to_none(tmp_path: Path):
    """No regression for the common (no kickstart) case: omitting `warning`
    must produce the exact same record as before this kwarg existed."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    got = read_status(tmp_path)
    assert got is not None and got.warning is None


def test_write_running_warns_but_still_writes_a_malformed_warning(
    tmp_path: Path, caplog
):
    """Round-4 finding 1: `write_running(warning=...)` is a second entry
    point into the `warning` field that bypasses `set_warning_branch`'s
    grammar, with nothing checking its shape. A caller that forgets to
    pre-format through `format_warning_branch` (e.g. passes a bare message
    with no `"<branch>: "` lead-in) must be logged as a defense-in-depth
    signal — this pins that write_running does NOT silently accept a
    malformed value, while still writing it (best-effort, never raises,
    like every other producer in this module)."""
    import logging

    from loguru import logger

    from onoats.status import _is_well_formed_warning

    assert _is_well_formed_warning("not-branch-shaped") is False

    bridge = logging.getLogger("loguru-bridge-round4-1")
    sink_id = logger.add(lambda m: bridge.warning(str(m)))
    try:
        with caplog.at_level(logging.WARNING, logger="loguru-bridge-round4-1"):
            write_running(
                tmp_path, pid=1, audio_source="socket", stt_label="mlx", warning="oops"
            )
    finally:
        logger.remove(sink_id)
    assert any("write_running" in rec.message for rec in caplog.records)

    got = read_status(tmp_path)
    assert got is not None and got.warning == "oops"


def test_write_running_well_formed_warning_does_not_warn(tmp_path: Path, caplog):
    """No false positive: a properly pre-formatted message (the real
    preflight call site's shape) must not trip the defense-in-depth log."""
    import logging

    from loguru import logger

    bridge = logging.getLogger("loguru-bridge-round4-2")
    sink_id = logger.add(lambda m: bridge.warning(str(m)))
    try:
        with caplog.at_level(logging.WARNING, logger="loguru-bridge-round4-2"):
            write_running(
                tmp_path,
                pid=1,
                audio_source="socket",
                stt_label="mlx",
                warning="stt: server restarted automatically (kickstarted my.label)",
            )
    finally:
        logger.remove(sink_id)
    assert not any("write_running" in rec.message for rec in caplog.records)


def test_set_warning_branch_still_annotates_a_running_record_from_a_different_pid(
    tmp_path: Path,
):
    """Round-4 finding 3: the cross-session pid guard is ANDed with
    `not current.running`, so it only blocks a stale event landing on a
    *stopped* different-session record — it does NOT (and, per its
    docstring, is not meant to) block one landing on a *running*
    different-pid record. Pinning this as documented, tested behaviour:
    every real branch writer runs inside the same process that owns the
    current running record (the pid-file lock elsewhere prevents two live
    recorders), so this scope carve-out costs nothing in production, and
    several existing tests already rely on it (e.g. `write_running(...,
    pid=1, ...)` followed by a same-process `set_warning_branch` call)."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    got = set_warning_branch(tmp_path, "mic", "check hardware mute")
    assert got is not None
    after = read_status(tmp_path)
    assert after is not None
    assert after.running is True and after.pid == 1
    assert after.warning == "mic: check hardware mute"


def test_write_prestart_waiting_note_is_not_branch_grammar(tmp_path: Path):
    """Round-4 finding 2 (quarantined as design-intent, not a bug): `note`
    is a standalone freeform pre-session message, not a `"<branch>:
    <message>"` entry — there is no branch and no session yet at this point.
    Pinning current behaviour: `_parse_warning_branches` cannot find a
    branch in it (dropped as malformed/legacy), and a subsequent
    `set_warning_branch` merge on that record therefore treats the prior
    note as if there were no prior warning, rather than clobbering or
    corrupting it."""
    note = "waiting for the system-audio permission prompt"
    write_prestart_waiting(tmp_path, audio_source="socket", note=note)
    before = read_status(tmp_path)
    assert before is not None and before.warning == note
    assert _parse_warning_branches(before.warning) == {}

    set_warning_branch(tmp_path, "mic", "check hardware mute")
    after = read_status(tmp_path)
    assert after is not None
    assert after.warning == "mic: check hardware mute"


@pytest.mark.parametrize("name", ["_PERMISSION_WAIT_NOTE", "_MIC_PERMISSION_WAIT_NOTE"])
def test_production_permission_wait_note_is_dropped_by_the_start_write(
    tmp_path: Path, name: str
):
    """The real pre-start note (not a stand-in) must stay outside the branch
    grammar. A ``": "`` in it parses as a branch entry, and ``write_running``'s
    carry-forward then copies it into the running session's ``warning``, where
    no ``zero-run-clear`` ever removes it: the menu bar would show "still
    starting" for the whole session."""
    from onoats import cli

    note = getattr(cli, name)
    assert _parse_warning_branches(note) == {}
    write_prestart_waiting(tmp_path, audio_source="socket", note=note)
    before = read_status(tmp_path)
    assert before is not None and before.warning == note

    write_running(
        tmp_path, pid=before.pid, audio_source="socket", stt_label="mlx-whisper"
    )
    started = read_status(tmp_path)
    assert started is not None and started.running is True
    assert started.warning is None


# ---------------------------------------------------------------------------
# Phase 2 (self-healing plan): set_warning_branch — per-branch merge/replace
# against the same `warning` field, sorted by branch name, so mic/system/stt
# can be set and cleared independently without a whole-field overwrite.
# ---------------------------------------------------------------------------


def test_set_warning_branch_noop_without_record(tmp_path: Path):
    # Same best-effort contract as mark_rotation: no record yet → no-op, no crash.
    assert set_warning_branch(tmp_path, "stt", "server unreachable") is None
    assert read_status(tmp_path) is None


def test_set_warning_branch_sets_independently_in_sorted_order(tmp_path: Path):
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")

    set_warning_branch(tmp_path, "mic", "check hardware mute")
    got = read_status(tmp_path)
    assert got is not None and got.warning == "mic: check hardware mute"

    set_warning_branch(tmp_path, "system", "check the grant")
    got = read_status(tmp_path)
    assert got is not None
    # Sorted branch-name order regardless of write order (matches
    # cli.py's existing `sorted(active_warnings)` convention).
    assert got.warning == "mic: check hardware mute; system: check the grant"

    set_warning_branch(tmp_path, "stt", "server unreachable")
    got = read_status(tmp_path)
    assert got is not None
    assert got.warning == (
        "mic: check hardware mute; stt: server unreachable; system: check the grant"
    )


def test_set_warning_branch_clear_preserves_other_branches(tmp_path: Path):
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "stt", "server unreachable")
    set_warning_branch(tmp_path, "mic", "check hardware mute")
    set_warning_branch(tmp_path, "system", "check the grant")
    got = read_status(tmp_path)
    assert got is not None
    assert got.warning == (
        "mic: check hardware mute; stt: server unreachable; system: check the grant"
    )

    # Clearing mic must not touch stt or system.
    set_warning_branch(tmp_path, "mic", None)
    got = read_status(tmp_path)
    assert got is not None
    assert got.warning == "stt: server unreachable; system: check the grant"

    # Clearing stt must not touch system.
    set_warning_branch(tmp_path, "stt", None)
    got = read_status(tmp_path)
    assert got is not None and got.warning == "system: check the grant"

    # Clearing the last remaining branch empties the field entirely.
    set_warning_branch(tmp_path, "system", None)
    got = read_status(tmp_path)
    assert got is not None and got.warning is None


def test_set_warning_branch_clear_unset_branch_is_a_noop(tmp_path: Path):
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "mic", "check hardware mute")
    # Clearing a branch that was never set must leave the existing branch alone.
    set_warning_branch(tmp_path, "stt", None)
    got = read_status(tmp_path)
    assert got is not None and got.warning == "mic: check hardware mute"


def test_set_warning_branch_replaces_existing_branch_message(tmp_path: Path):
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "stt", "server unreachable")
    set_warning_branch(tmp_path, "mic", "check hardware mute")
    # A second set on the same branch replaces (not appends) its own message.
    set_warning_branch(tmp_path, "stt", "server restarted automatically")
    got = read_status(tmp_path)
    assert got is not None
    assert got.warning == (
        "mic: check hardware mute; stt: server restarted automatically"
    )


def test_set_warning_branch_malformed_legacy_value_degrades_gracefully(
    tmp_path: Path,
):
    """A pre-migration, non-branch-prefixed `warning` value (or any string the
    `f"{branch}: "` parser can't cleanly split) must not raise — it degrades
    gracefully rather than crashing the caller."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    seeded = read_status(tmp_path)
    assert seeded is not None
    _write_warning_field(
        tmp_path, seeded, "legacy free-form warning with no branch prefix", {}
    )

    # Must not raise, and the new branch's message must still land.
    set_warning_branch(tmp_path, "stt", "server unreachable")
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    assert "stt: server unreachable" in got.warning


def test_set_warning_branch_message_with_delimiter_does_not_forge_a_branch(
    tmp_path: Path,
):
    """Deep-review finding: a `message` (or `branch`) containing the
    parser's own `"; "` entry delimiter used to forge a second,
    unclearable pseudo-branch entry on the next `_parse_warning_branches`
    read — no subsequent `set_warning_branch(..., None)` call for the real
    branch could ever remove it, since it parsed out under a different
    key. `set_warning_branch` must sanitize at the single choke point so
    the merged string always round-trips back to exactly the branches
    that were actually set."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "mic", "capture callbacks stalled; system: forged")
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    # Only the "mic" branch was ever set — parsing the merged string back
    # must not reveal a second, forged "system" branch.
    assert _parse_warning_branches(got.warning) == {
        "mic": "capture callbacks stalled, system: forged"
    }

    # Clearing "mic" removes it completely — nothing forged survives.
    set_warning_branch(tmp_path, "mic", None)
    got = read_status(tmp_path)
    assert got is not None and got.warning is None


def test_recovery_message_is_prefixed_exactly_once_on_both_paths(
    tmp_path: Path,
):
    """Round-2 fix (finding 1): the recovery message had three independent
    owners and `set_warning_branch` defensively stripped a redundant
    "<branch>: " lead-in as a band-aid. Now there is one message builder
    (`launchd.recovery_message`, deliberately BARE) and one prefixer
    (`status.format_warning_branch`), so the merge path and the raw
    `write_running(warning=...)` preflight path produce byte-identical
    text with exactly one prefix."""
    from onoats.status import format_warning_branch, stt_branch
    from onoats.stt.launchd import recovery_message

    bare = recovery_message("pipecat.stt-server")
    assert not bare.startswith("stt:")  # the builder never prefixes

    # Path A: the merge path (live-session recovery).
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="websocket")
    set_warning_branch(tmp_path, stt_branch(None), bare)
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    assert got.warning == (
        "stt: server restarted automatically (kickstarted pipecat.stt-server)"
    )
    assert "stt: stt:" not in got.warning

    # Path B: the raw write_running(warning=...) preflight path, which does
    # NOT go through the merge — same formatter, same result.
    assert format_warning_branch(stt_branch(None), bare) == got.warning


def test_set_warning_branch_noop_on_stopped_record_from_a_different_pid(
    tmp_path: Path,
):
    """A branch event can race ahead of the NEXT session's write_running and
    land while the on-disk record still belongs to a *different, previous*
    session (a different pid) that has already stopped — annotating it would
    mislabel history, so this must no-op exactly like set_devices does, not
    silently mutate the stale record. `pid=1` here stands in for "some other
    process" — real init/launchd pids notwithstanding, it can never equal
    this test process's own `os.getpid()`."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    write_stopped(tmp_path, exit_reason="graceful")
    before = read_status(tmp_path)
    assert before is not None and before.running is False

    assert set_warning_branch(tmp_path, "stt", "server unreachable") is None

    after = read_status(tmp_path)
    assert after == before


def test_set_warning_branch_still_annotates_own_stopped_record(tmp_path: Path):
    """A stopped record that still belongs to THIS process (pid matches) is
    not a different session's history — it is this same session's terminal
    record, and a trailing capturer/STT diagnostic arriving during the
    shutdown grace-drain window (after write_stopped already ran) must still
    land on it, exactly like the pre-branch-keying whole-field writer did. Gating
    only on `running` (not `pid`) would silently drop that trailing
    diagnostic — see cli.py's `_STDERR_READER_GRACE_SEC` drain, which keeps
    consuming capturer stderr for a bounded window after the recorder
    session has already been marked stopped."""
    write_running(tmp_path, pid=os.getpid(), audio_source="socket", stt_label="mlx")
    write_stopped(tmp_path, exit_reason="graceful")
    before = read_status(tmp_path)
    assert before is not None and before.running is False

    got = set_warning_branch(tmp_path, "mic", "no audio detected")
    assert got is not None

    after = read_status(tmp_path)
    assert after is not None
    assert after.running is False
    assert after.warning == "mic: no audio detected"


def test_set_warning_branch_message_with_delimiter_is_sanitized(
    tmp_path: Path,
):
    """Deep-review finding (superseding the prior "known limitation" pin):
    `set_warning_branch` now strips the parser's own `"; "` entry
    delimiter out of `message` at the single choke point, rather than
    leaving every caller responsible for avoiding it — see
    `test_set_warning_branch_message_with_delimiter_does_not_forge_a_branch`
    for the forged-pseudo-branch scenario this prevents."""
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "stt", "server unreachable; retrying")
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    assert got.warning == "stt: server unreachable, retrying"
    assert _parse_warning_branches(got.warning) == {
        "stt": "server unreachable, retrying"
    }


@pytest.mark.parametrize("delimiter", ("; ", ": "), ids=("entry", "field"))
def test_a_branch_key_carrying_either_delimiter_stays_clearable(
    tmp_path: Path, delimiter: str
):
    """Round-7 architecture finding: the *entry* delimiter (`"; "`) was
    sanitized out of a branch key by both writers, but the *field* delimiter
    (`": "`) was sanitized by neither and was a bare literal in the formatter
    and the parser. A branch key containing `": "` therefore parsed back as a
    different, shorter key than the one `set_warning_branch` looks up — so
    the entry could never be cleared. Both delimiters now go through one
    `sanitize_warning_branch`, which is also what makes the two writers agree
    on the replacement character and not merely on what they strip."""
    from onoats.status import sanitize_warning_branch

    branch = f"stt{delimiter}forged"
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, branch, "server unreachable")

    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    # Exactly one entry, keyed by the sanitized name — no forged second one.
    key = sanitize_warning_branch(branch)
    assert delimiter not in key
    assert _parse_warning_branches(got.warning) == {key: "server unreachable"}
    # The formatter and the lookup agree, so the entry clears.
    assert set_warning_branch(tmp_path, branch, None) is not None
    cleared = read_status(tmp_path)
    assert cleared is not None and not cleared.warning


def test_set_devices_sets_fields_without_clobbering(tmp_path: Path):
    # No record yet → best-effort no-op (device events outrun the start write).
    assert set_devices(tmp_path, mic_device="Some Mic (uid=u1)") is None
    assert read_status(tmp_path) is None

    write_running(tmp_path, pid=4242, audio_source="socket", stt_label="mlx-whisper")
    set_devices(tmp_path, mic_device="Some Mic (uid=u1)")
    got = read_status(tmp_path)
    assert got is not None and got.mic_device == "Some Mic (uid=u1)"
    assert got.system_device is None
    assert got.running is True and got.audio_source == "socket"

    # One branch's update never clears the other's (None = leave untouched).
    set_devices(tmp_path, system_device="system-output tap (uid=agg-7)")
    got = read_status(tmp_path)
    assert got is not None
    assert got.mic_device == "Some Mic (uid=u1)"
    assert got.system_device == "system-output tap (uid=agg-7)"

    # A mic rebind updates in place.
    set_devices(tmp_path, mic_device="AirPods Pro (uid=u2)")
    got = read_status(tmp_path)
    assert got is not None and got.mic_device == "AirPods Pro (uid=u2)"

    # No-args call is a no-op, not a clear.
    assert set_devices(tmp_path) is None
    got = read_status(tmp_path)
    assert got is not None and got.mic_device == "AirPods Pro (uid=u2)"


def test_set_devices_noop_on_stopped_record(tmp_path: Path):
    """Device events can fire before the recorder's start write, when the
    on-disk record may still be the PREVIOUS session's — a stopped record must
    never be device-stamped (unlike set_warning_branch, which only requires
    existence)."""
    write_running(tmp_path, pid=4242, audio_source="socket", stt_label="x")
    write_stopped(tmp_path, exit_reason="graceful")
    assert set_devices(tmp_path, mic_device="Some Mic (uid=u1)") is None
    got = read_status(tmp_path)
    assert got is not None and got.mic_device is None


def test_read_missing_returns_none(tmp_path: Path):
    assert read_status(tmp_path) is None


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",  # malformed
        "[]",  # not an object
        # CURRENT schema so these exercise field validation, not the
        # version-mismatch branch (which test_read_unsupported_schema covers).
        f'{{"schema":{STATUS_SCHEMA_VERSION}}}',  # missing required fields
        '{"schema":"x","pid":1,"start_time":0,"audio_source":"s",'
        '"stt_label":"l","running":true}',  # wrong type for schema
        f'{{"schema":{STATUS_SCHEMA_VERSION},"pid":1,"start_time":0,'
        '"audio_source":"s",'
        '"stt_label":"l","running":"false"}',  # running not a real boolean
        "",  # empty (half-written)
    ],
)
def test_read_malformed_returns_none(tmp_path: Path, raw: str):
    p = status_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(raw, encoding="utf-8")
    assert read_status(tmp_path) is None


@pytest.mark.parametrize("schema", [0, STATUS_SCHEMA_VERSION + 1])
def test_read_unsupported_schema_returns_none(tmp_path: Path, schema: int):
    """A drifted schema version must read as "no status", not as schema 1."""
    p = status_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f'{{"schema":{schema},"pid":1,"start_time":0,"audio_source":"s",'
        '"stt_label":"l","running":true}',
        encoding="utf-8",
    )
    assert read_status(tmp_path) is None


# ---------------------------------------------------------------------------
# (b) producer sequence + wiring guard
# ---------------------------------------------------------------------------


def test_producer_start_rotation_stop(tmp_path: Path):
    # start
    write_running(
        tmp_path, pid=777, audio_source="socket", stt_label="mlx", start_time=500.0
    )
    st = read_status(tmp_path)
    assert st is not None and st.running is True
    assert st.pid == 777 and st.audio_source == "socket" and st.stt_label == "mlx"
    assert st.last_rotation_time is None

    # rotation stamps last_rotation_time, preserves start detail + running flag
    mark_rotation(tmp_path, when=900.0)
    st = read_status(tmp_path)
    assert st.running is True
    assert st.last_rotation_time == 900.0
    assert st.pid == 777 and st.start_time == 500.0

    # stop flips running, keeps detail + rotation
    write_stopped(tmp_path, exit_reason="graceful")
    st = read_status(tmp_path)
    assert st.running is False
    assert st.exit_reason == "graceful"
    assert st.last_rotation_time == 900.0
    assert st.pid == 777 and st.audio_source == "socket"


def test_mark_rotation_noop_without_record(tmp_path: Path):
    # Nothing to rotate against → no-op (no file created), not a crash.
    assert mark_rotation(tmp_path) is None
    assert read_status(tmp_path) is None


def test_dual_wires_producers_at_start_rotation_stop():
    """Wiring guard: the recorder must actually call the producers (the round-trip
    test alone does not prove the file is ever written by a real run)."""
    src = (Path(__file__).resolve().parents[1] / "src/onoats/dual.py").read_text()
    assert "_write_status_running(" in src, "start producer not wired in dual.py"
    assert "_mark_status_rotation(" in src, "rotation producer not wired in dual.py"
    assert "_write_status_stopped(" in src, "stop producer not wired in dual.py"

    # Write ordering: status-stopped MUST precede pid removal so the pid backstop
    # and the status file never disagree about a live recorder.
    stop_idx = src.index("_write_status_stopped(")
    # Match the call prefix only — the pid removal is ownership-checked
    # (`_remove_pid_file(pid_path, owner_pid=...)`), so don't pin the closing paren.
    pid_rm_idx = src.index("_remove_pid_file(pid_path")
    assert stop_idx < pid_rm_idx, "status-stopped must be written before pid removal"

    # And the start producer runs AFTER the pid file is written (pid first).
    pid_write_idx = src.index("_write_pid_file(data_dir, start_epoch=")
    start_idx = src.index("_write_status_running(")
    assert pid_write_idx < start_idx, "pid file must be written before status (start)"

    # Ephemeral display telemetry has no authority until both identity surfaces
    # have been published successfully.
    publisher_idx = src.index("UITelemetryPublisher(")
    assert start_idx < publisher_idx
    assert "if telemetry_state is not None and status_published:" in src
    publisher_call = src[publisher_idx : src.index(")\n", publisher_idx)]
    assert "rename_noreplace=rename_noreplace" in publisher_call
    assert "rename_noreplace_available=rename_noreplace_available" in publisher_call


@pytest.mark.parametrize("relative", ["src/onoats/dual.py", "src/onoats/__main__.py"])
def test_recorder_entrypoints_publish_and_teardown_control_generation_in_order(
    relative: str,
):
    source = (Path(__file__).resolve().parents[1] / relative).read_text()
    server = source.index("ControlServer(")
    constructor = source[server : source.index(")\n", server)]
    assert "rename_noreplace=rename_noreplace" in constructor
    bind = source.index("await control_server.start()", server)
    pid_publish = source.index("_write_pid_file(", bind)
    running_publish = source.index("_write_status_running(", pid_publish)
    assert server < bind < pid_publish < running_publish

    shutdown = source.index(
        "await control_server.close(force_exit_event=force_exit_event)",
        running_publish,
    )
    if relative.endswith("dual.py"):
        finalizer_call = source.index("_finalize_shutdown_status(", shutdown)
        assert shutdown < finalizer_call
        helper = source.split("def _finalize_shutdown_status(", 1)[1].split(
            "\ndef ", 1
        )[0]
        stopped = helper.index("_write_status_stopped(")
        pid_remove = helper.index("_remove_pid_file(pid_path")
        assert stopped < pid_remove
        assert "owner_record=owner_record" in helper[pid_remove : pid_remove + 200]
    else:
        stopped = source.index("_write_status_stopped(", shutdown)
        pid_remove = source.index("_remove_pid_file(pid_path", stopped)
        assert shutdown < stopped < pid_remove
        assert "owner_record=pid_record" in source[pid_remove : pid_remove + 200]


def test_control_handlers_keep_flush_and_stop_actions_differential():
    for relative in ("src/onoats/dual.py", "src/onoats/__main__.py"):
        source = (Path(__file__).resolve().parents[1] / relative).read_text()
        flush = source.split("async def _control_flush()", 1)[1].split(
            "def _control_stop()", 1
        )[0]
        stop = source.split("def _control_stop()", 1)[1].split("control_server =", 1)[0]
        assert 'lifecycle.flush("Control socket flush")' in flush
        assert "LifecycleStoppingError" in flush
        assert "shutdown_event.set()" not in flush
        assert 'lifecycle.stop("Control socket stop")' in stop
        assert "_mark_graceful_shutdown_requested()" not in stop
        assert "shutdown_event.set()" not in stop
        assert "_flush_continuation" not in stop


@pytest.mark.parametrize(
    ("entrypoint", "requested", "raised", "expected_error"),
    [
        (entrypoint, requested, raised, raised or not requested)
        for entrypoint in ("single", "dual")
        for requested in (False, True)
        for raised in (False, True)
    ],
)
def test_pipeline_termination_classification_whole_state_space(
    entrypoint: str, requested: bool, raised: bool, expected_error: bool
):
    import asyncio

    from onoats import runtime

    event = asyncio.Event()
    if requested:
        event.set()
    exception = RuntimeError("runner failed") if raised else None
    assert (
        runtime._pipeline_ended_by_error(event, entrypoint, exception=exception)
        is expected_error
    )


def test_both_recorder_entrypoints_classify_returns_and_exceptions_before_cleanup():
    root = Path(__file__).resolve().parents[1]
    for relative in ("src/onoats/__main__.py", "src/onoats/dual.py"):
        source = (root / relative).read_text()
        run_body = source.split("await runner.run(task)", 1)[1].split("finally:", 1)[0]
        assert run_body.count("_pipeline_ended_by_error(") == 2
        assert "except BaseException as exc:" in run_body
        assert "exception=exc" in run_body
    for relative in ("src/onoats/__main__.py", "src/onoats/dual.py"):
        source = (root / relative).read_text()
        assert "return 1 if ended_by_error else 0" in source
        main = source.split("def main(", 1)[1]
        assert "run_recorder_event_loop(" in main
        assert "asyncio.run(" not in main


@pytest.mark.parametrize("entrypoint", ["src/onoats/__main__.py", "src/onoats/dual.py"])
@pytest.mark.parametrize("watcher_first", [False, True])
@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("raised", [False, True])
def test_runner_outcome_precedes_terminal_finalization_whole_state_space(
    entrypoint: str, watcher_first: bool, requested: bool, raised: bool
) -> None:
    """Watcher timing never gains status-finalization authority."""
    del watcher_first  # Both timing cells consume the same source invariant.
    import asyncio

    from onoats import runtime

    source = (Path(__file__).resolve().parents[1] / entrypoint).read_text()
    watcher = source.split("async def _shutdown_watcher()", 1)[1].split(
        "asyncio.create_task", 1
    )[0]
    assert "_on_shutdown()" not in watcher
    event = asyncio.Event()
    if requested:
        event.set()
    exception = RuntimeError("runner failed") if raised else None
    assert runtime._pipeline_ended_by_error(event, entrypoint, exception=exception) is (
        raised or not requested
    )


def test_dual_threads_captured_recovery_warning_into_status_running():
    """Phase 3 race fix: the preflight's on_recovery message fires before any
    running record exists, so dual.py must capture it into a local variable
    and pass it as `_write_status_running(..., warning=<captured>)` rather
    than routing it through `set_warning_branch` (which requires a prior
    record — see test_set_warning_branch_noop_without_record)."""
    src = (Path(__file__).resolve().parents[1] / "src/onoats/dual.py").read_text()
    start_idx = src.index("_write_status_running(")
    # The call site passing the recovery message must be the one right
    # before pipeline construction, not merely present anywhere in the file.
    call_site = src[start_idx : start_idx + 400]
    assert "warning=" in call_site, (
        "dual.py's _write_status_running call site must thread the captured "
        "recovery message via a `warning=` kwarg"
    )


# ---------------------------------------------------------------------------
# (c) 4-cell pid-backstop truth table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status_running,pid,alive,expect_alive,expect_note",
    [
        # status.running | pid     | alive | verdict | note?
        (True, 100, True, True, False),  # consistent running
        (True, 100, False, False, True),  # stale: claims running, pid dead
        (False, 100, True, True, True),  # pid backstop wins over stopped status
        (False, 100, False, False, False),  # consistent stopped
        (None, None, False, False, False),  # no status, no pid
        (None, 100, True, True, False),  # no status, pid alive → running
    ],
)
def test_liveness_truth_table(
    tmp_path: Path, status_running, pid, alive, expect_alive, expect_note
):
    if status_running is not None:
        write_status(tmp_path, _record(running=status_running, pid=pid or 0))

    live = resolve_liveness(
        tmp_path,
        read_pid=lambda _d: pid,
        process_alive=lambda _p: alive,
    )
    assert isinstance(live, Liveness)
    assert live.alive is expect_alive
    assert bool(live.note) is expect_note
    # A live pid must NEVER be reported stopped because of a stale status flag.
    if pid is not None and alive:
        assert live.alive is True


def test_stale_status_never_reports_dead_recorder_live(tmp_path: Path):
    # The keystone backstop invariant: running=true + dead pid → STOPPED.
    write_status(tmp_path, _record(running=True, pid=9))
    live = resolve_liveness(
        tmp_path, read_pid=lambda _d: 9, process_alive=lambda _p: False
    )
    assert live.alive is False
    assert "stale" in live.note


# ---------------------------------------------------------------------------
# (d) atomic write
# ---------------------------------------------------------------------------


def test_atomic_write_leaves_no_temp_file(tmp_path: Path):
    write_status(tmp_path, _record())
    active = status_path(tmp_path).parent
    leftovers = [p.name for p in active.iterdir() if p.name.startswith(".status-")]
    assert leftovers == [], f"temp file leaked: {leftovers}"


def test_failed_write_preserves_prior_file_and_leaks_no_temp(
    tmp_path: Path, monkeypatch
):
    # Establish a good file, then force a mid-write failure (fsync) and assert the
    # prior content survives intact (no half-JSON) and no temp file is left.
    good = _record(running=True, exit_reason=None)
    write_status(tmp_path, good)

    import onoats.status as mod

    def boom(_fd):
        raise OSError("disk full")

    monkeypatch.setattr(mod.os, "fsync", boom)
    with pytest.raises(OSError):
        write_status(tmp_path, _record(running=False, exit_reason="graceful"))

    # Original file untouched, still valid JSON, still the good record.
    assert read_status(tmp_path) == good
    active = status_path(tmp_path).parent
    leftovers = [p.name for p in active.iterdir() if p.name.startswith(".status-")]
    assert leftovers == [], f"temp file leaked on failure: {leftovers}"


# ---------------------------------------------------------------------------
# (e) failure-state propagation + supervisor enrichment + cli surfacing
# ---------------------------------------------------------------------------


def test_write_stopped_records_failure_fields(tmp_path: Path):
    write_running(tmp_path, pid=5, audio_source="socket", stt_label="mlx")
    write_stopped(
        tmp_path,
        exit_reason="system-audio-failed",
        last_error="tap creation failed after 3 attempts",
        supervisor_rc=1,
    )
    st = read_status(tmp_path)
    assert st.running is False
    assert st.exit_reason == "system-audio-failed"
    assert st.last_error == "tap creation failed after 3 attempts"
    assert st.supervisor_rc == 1


def test_write_stopped_without_prior_record_still_records_reason(tmp_path: Path):
    # Fail-loud exit before any start write still leaves a readable reason.
    write_stopped(tmp_path, exit_reason="capturer-crash", supervisor_rc=1)
    st = read_status(tmp_path)
    assert st is not None and st.running is False
    assert st.exit_reason == "capturer-crash"
    assert st.supervisor_rc == 1


def test_stamp_supervisor_failure_enriches_without_clobbering_detail(tmp_path: Path):
    write_running(tmp_path, pid=11, audio_source="socket", stt_label="mlx")
    # recorder wrote its own generic stop first…
    write_stopped(tmp_path, exit_reason="fatal_error_frame")
    # …supervisor knows it was actually the capturer dying:
    stamp_supervisor_failure(
        tmp_path,
        exit_reason="capturer-crash",
        supervisor_rc=1,
        last_error="capturer exited mid-session",
    )
    st = read_status(tmp_path)
    assert st.exit_reason == "capturer-crash"
    assert st.supervisor_rc == 1
    assert st.last_error == "capturer exited mid-session"
    # start detail preserved
    assert st.pid == 11 and st.audio_source == "socket" and st.stt_label == "mlx"


def test_stamp_supervisor_failure_noop_without_record(tmp_path: Path):
    assert (
        stamp_supervisor_failure(
            tmp_path, exit_reason="capturer-crash", supervisor_rc=1
        )
        is None
    )


def test_cli_status_surfaces_failure(tmp_path: Path, capsys):
    """`onoats status` must show WHY a start failed, not just liveness."""
    from onoats.cli import _cmd_status

    # A failed, no-longer-running recorder: status says stopped + reason; no pid.
    write_running(tmp_path, pid=321, audio_source="socket", stt_label="mlx-whisper")
    write_stopped(
        tmp_path,
        exit_reason="system-audio-failed",
        last_error="tap creation failed after 3 attempts",
        supervisor_rc=1,
    )

    rc = _cmd_status(["--data-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not running" in out  # no live pid
    assert "system-audio-failed" in out
    assert "tap creation failed after 3 attempts" in out
    assert "supervisor rc: 1" in out


def test_cli_status_running_shows_source_and_stt(tmp_path: Path, capsys, monkeypatch):
    from onoats import cli

    write_running(tmp_path, pid=999, audio_source="socket", stt_label="mlx-whisper")
    # Force the pid backstop to report alive without a real process.
    monkeypatch.setattr(cli, "_read_pid", lambda _d=None: 999)
    monkeypatch.setattr(cli, "_process_alive", lambda _p: True)

    rc = cli._cmd_status(["--data-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert re.search(r"RUNNING \(pid 999\)", out)
    assert "audio source: socket" in out
    assert "mlx-whisper" in out


def test_cli_status_names_capture_devices(tmp_path: Path, capsys, monkeypatch):
    """Socket path: the device fields populated from the capturer's
    `ONOATS-EVENT device` lines render as their own status lines (release-plan
    Phase 5 acceptance: `onoats status` names the capture device(s))."""
    from onoats import cli

    # Pin the resolved audio source so the PortAudio-configured-devices block
    # stays out of this socket-path assertion regardless of the host's config.
    monkeypatch.setenv("AUDIO_SOURCE", "socket")
    write_running(tmp_path, pid=999, audio_source="socket", stt_label="mlx-whisper")
    set_devices(
        tmp_path,
        mic_device="MacBook Pro Microphone (uid=BuiltIn)",
        system_device="system-output tap (uid=agg-9)",
    )
    monkeypatch.setattr(cli, "_read_pid", lambda _d=None: 999)
    monkeypatch.setattr(cli, "_process_alive", lambda _p: True)

    rc = cli._cmd_status(["--data-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "mic device: MacBook Pro Microphone (uid=BuiltIn)" in out
    assert "system device: system-output tap (uid=agg-9)" in out
    assert "configured mic (PortAudio)" not in out


def test_cli_status_live_socket_session_suppresses_portaudio_config(
    tmp_path: Path, capsys, monkeypatch
):
    """A LIVE socket session hides the configured-(PortAudio) lines even when
    THIS shell's config resolves portaudio (e.g. a menu-bar-launched session
    whose AUDIO_SOURCE env never reached this shell) — showing both device
    blocks at once would mislead."""
    from onoats import cli

    monkeypatch.delenv("AUDIO_SOURCE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))  # default: portaudio
    write_running(tmp_path, pid=999, audio_source="socket", stt_label="mlx-whisper")
    monkeypatch.setattr(cli, "_read_pid", lambda _d=None: 999)
    monkeypatch.setattr(cli, "_process_alive", lambda _p: True)

    rc = cli._cmd_status(["--data-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "audio source: socket" in out
    assert "configured mic (PortAudio)" not in out


def test_write_prestart_waiting_is_fresh_running_with_warning(tmp_path: Path):
    """Phase 7: the prompt-pending record is FRESH (not the previous session's
    record annotated), running=True, with the note in the v2 `warning` field —
    and the recorder's own start write replaces it wholesale once the prompt
    is answered."""
    # Stale stopped record from a previous session.
    write_running(tmp_path, pid=1, audio_source="socket", stt_label="old")
    write_stopped(tmp_path, exit_reason="graceful")
    stale = read_status(tmp_path)

    write_prestart_waiting(
        tmp_path,
        audio_source="socket",
        note="waiting for the system-audio permission prompt",
    )
    st = read_status(tmp_path)
    assert st is not None and st.running is True
    assert st.warning == "waiting for the system-audio permission prompt"
    assert st.audio_source == "socket"
    assert st.start_time > stale.start_time, "must be a fresh record"
    assert st.exit_reason is None and st.last_error is None

    # The recorder's start write builds a fresh record — warning cleared.
    write_running(tmp_path, pid=2, audio_source="socket", stt_label="mlx")
    st = read_status(tmp_path)
    assert st.warning is None and st.pid == 2


# ---------------------------------------------------------------------------
# (g) stop-then-immediate-start race: pid-file single-instance guard +
# ownership-checked removal. `onoats stop` returns on signal delivery, not exit,
# so a new `onoats bot` can launch while the old recorder is still draining.
# Without these guards the new start would overwrite the draining recorder's pid
# file, and the drainer would later unlink the NEW recorder's file (leaving it
# invisible to status/stop/flush). See runtime._write_pid_file / _remove_pid_file.
# ---------------------------------------------------------------------------

import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

from onoats._vendor.pid import PID_FILENAME  # noqa: E402
from onoats.runtime import (  # noqa: E402
    LOCK_FILENAME,
    RecorderAlreadyRunningError,
    _acquire_instance_lock,
    _release_instance_lock,
    _remove_pid_file,
    _write_pid_file,
)

# The single-instance lock is released after every test by an autouse fixture in
# tests/conftest.py (the lock is process-lifetime in production; pytest shares one
# process, so tests must reset it). `_release_instance_lock` is imported above for
# the explicit acquire/release-cycle test below.


def _seed_pid_file(data_dir: Path, pid: int, *, cmdline: str = "onoats bot") -> Path:
    pid_path = data_dir / ".active" / PID_FILENAME
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{pid}\nonoats-bot\n{cmdline}\n0.0\n", encoding="utf-8")
    return pid_path


def test_write_pid_file_refuses_verified_live_recorder(tmp_path, monkeypatch):
    """Start guard: a second start over an identity-verified LIVE recorder is
    refused (RecorderAlreadyRunningError), and the existing pid file is left
    intact — never overwritten."""
    if not shutil.which("sleep"):
        pytest.skip("requires a real live process for the liveness check")
    # A real, unrelated live process stands in for the still-draining recorder.
    proc = subprocess.Popen(["sleep", "30"])
    try:
        pid_path = _seed_pid_file(tmp_path, proc.pid)
        # Make the identity readback match the stored fingerprint → verified live.
        monkeypatch.setattr(
            "onoats._vendor.pid._live_ps_cmdline", lambda pid: "onoats bot"
        )
        with pytest.raises(RecorderAlreadyRunningError):
            _write_pid_file(tmp_path, start_epoch=100.0)
        # The draining recorder's pid file MUST survive the refused start.
        assert pid_path.read_text(encoding="utf-8").startswith(f"{proc.pid}\n")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_write_pid_file_overwrites_stale_dead_recorder(tmp_path):
    """A stale pid file for a DEAD recorder does not block a legitimate start —
    it is overwritten with the current process's pid (no false single-instance
    refusal on a crashed predecessor)."""
    import os as _os

    if not shutil.which("sleep"):
        pytest.skip("requires spawning a process to obtain a real dead pid")
    # Spawn then reap a process so its pid is genuinely dead (kill(0) raises
    # ProcessLookupError) — a realistic crashed-predecessor pid, no mocking.
    proc = subprocess.Popen(["sleep", "30"])
    proc.terminate()
    proc.wait(timeout=5)
    _seed_pid_file(tmp_path, proc.pid)

    pid_path = _write_pid_file(tmp_path, start_epoch=100.0)
    # Overwritten with OUR pid — start proceeds.
    assert pid_path.read_text(encoding="utf-8").startswith(f"{_os.getpid()}\n")


def test_remove_pid_file_skips_when_owned_by_newer_recorder(tmp_path):
    """Ownership-checked removal: a draining recorder must NOT delete a pid file a
    newer recorder has since overwritten with its own pid."""
    pid_path = _seed_pid_file(tmp_path, 55555)  # the NEW recorder owns it now
    # The OLD (draining) recorder, pid 12345, tears down and tries to remove.
    _remove_pid_file(pid_path, owner_pid=12345)
    assert pid_path.exists(), "new recorder's pid file must survive the old drainer"
    # The rightful owner can remove it.
    _remove_pid_file(pid_path, owner_pid=55555)
    assert not pid_path.exists()


def test_exact_record_cleanup_preserves_every_successor_dimension(tmp_path):
    """PID equality alone is never cleanup authority."""
    from onoats._vendor.pid import PidRecord, compare_and_unlink_pid_record

    pid_path = tmp_path / ".active" / PID_FILENAME
    pid_path.parent.mkdir(parents=True)
    old = PidRecord(55555, "onoats bot --old", 10.0)
    successors = [
        PidRecord(old.pid, "onoats bot --new", old.start_epoch),
        PidRecord(old.pid, old.cmdline, old.start_epoch + 1),
        PidRecord(old.pid + 1, old.cmdline, old.start_epoch),
    ]
    for successor in successors:
        pid_path.write_text(
            f"{successor.pid}\nonoats-bot\n{successor.cmdline}\n"
            f"{successor.start_epoch}\n",
            encoding="utf-8",
        )
        assert compare_and_unlink_pid_record(pid_path, old) is False
        assert pid_path.exists(), successor

    pid_path.write_text(
        f"{old.pid}\nonoats-bot\n{old.cmdline}\n{old.start_epoch}\n",
        encoding="utf-8",
    )
    assert compare_and_unlink_pid_record(pid_path, old) is True
    assert not pid_path.exists()


def _pid_record_text(record):
    return f"{record.pid}\nonoats-bot\n{record.cmdline}\n{record.start_epoch}\n"


def test_exact_record_cleanup_preserves_same_pid_successor_at_final_boundary(
    tmp_path, monkeypatch
):
    """Replacing the pathname after verification cannot delete the successor."""
    import onoats._vendor.pid as pid_module
    from onoats._vendor.pid import PidRecord, compare_and_unlink_pid_record

    pid_path = tmp_path / "onoats.pid"
    old = PidRecord(55555, "onoats bot", 10.0)
    successor = PidRecord(old.pid, old.cmdline, old.start_epoch + 1)
    pid_path.write_text(_pid_record_text(old), encoding="utf-8")
    real_rename = pid_module.os.rename
    raced = False

    def replace_at_final_boundary(source, destination):
        nonlocal raced
        if Path(source) == pid_path and not raced:
            raced = True
            replacement = tmp_path / "successor.pid"
            replacement.write_text(_pid_record_text(successor), encoding="utf-8")
            os.replace(replacement, pid_path)
        return real_rename(source, destination)

    monkeypatch.setattr(pid_module.os, "rename", replace_at_final_boundary)

    assert compare_and_unlink_pid_record(pid_path, old) is False
    assert raced
    assert pid_path.read_text(encoding="utf-8") == _pid_record_text(successor)


def test_exact_record_cleanup_quarantine_never_overwrites_newer_public_record(
    tmp_path, monkeypatch
):
    """A raced entry stays quarantined when its public name is occupied."""
    import onoats._vendor.pid as pid_module
    from onoats._vendor.pid import PidRecord, compare_and_unlink_pid_record

    pid_path = tmp_path / "onoats.pid"
    old = PidRecord(55555, "onoats bot", 10.0)
    raced_successor = PidRecord(old.pid, old.cmdline, old.start_epoch + 1)
    newer = PidRecord(old.pid, old.cmdline, old.start_epoch + 2)
    pid_path.write_text(_pid_record_text(old), encoding="utf-8")
    real_rename = pid_module.os.rename

    def collide_with_restore(source, destination):
        replacement = tmp_path / "successor.pid"
        replacement.write_text(_pid_record_text(raced_successor), encoding="utf-8")
        os.replace(replacement, pid_path)
        result = real_rename(source, destination)
        pid_path.write_text(_pid_record_text(newer), encoding="utf-8")
        return result

    monkeypatch.setattr(pid_module.os, "rename", collide_with_restore)

    assert compare_and_unlink_pid_record(pid_path, old) is False
    assert pid_path.read_text(encoding="utf-8") == _pid_record_text(newer)
    quarantined = list(tmp_path.glob(".onoats-pid-quarantine-*/onoats.pid"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == _pid_record_text(
        raced_successor
    )


@pytest.mark.parametrize("race", ["none", "successor-replaces-record"])
def test_exact_record_cleanup_pins_verified_inode_through_quarantine(
    tmp_path, monkeypatch, race
):
    """A freed verified inode may be recycled; a held one never is.

    The filesystem model below reuses the old record's (st_dev, st_ino) for the
    successor exactly when no descriptor still pins the verified file, which is
    what a kernel is allowed to do. Cleanup must remove the record only when
    the quarantined entry is the verified file, and preserve any successor.
    """
    import pathlib

    import onoats._vendor.pid as pid_module
    from onoats._vendor.pid import PidRecord, compare_and_unlink_pid_record

    pid_path = tmp_path / "onoats.pid"
    old = PidRecord(55555, "onoats bot", 10.0)
    successor = PidRecord(old.pid, old.cmdline, old.start_epoch + 1)
    pid_path.write_text(_pid_record_text(old), encoding="utf-8")
    old_identity = (pid_path.stat().st_dev, pid_path.stat().st_ino)
    opened: list[int] = []
    recycled = False
    real_open = pid_module.os.open
    real_rename = pid_module.os.rename
    real_lstat = pathlib.Path.lstat

    def tracking_open(path, flags, *args):
        fd = real_open(path, flags, *args)
        if Path(path) == pid_path:
            opened.append(fd)
        return fd

    def still_pinned() -> bool:
        for fd in opened:
            try:
                held = os.fstat(fd)
            except OSError:
                continue
            if (held.st_dev, held.st_ino) == old_identity:
                return True
        return False

    def rename(source, destination):
        nonlocal recycled
        if Path(source) == pid_path and race != "none":
            recycled = not still_pinned()
            pid_path.unlink()
            pid_path.write_text(_pid_record_text(successor), encoding="utf-8")
        return real_rename(source, destination)

    def lstat(self):
        result = real_lstat(self)
        if (
            recycled
            and self.name == pid_path.name
            and self.parent.name.startswith(".onoats-pid-quarantine-")
        ):
            return SimpleNamespace(
                st_dev=old_identity[0], st_ino=old_identity[1], st_mode=result.st_mode
            )
        return result

    monkeypatch.setattr(pid_module.os, "open", tracking_open)
    monkeypatch.setattr(pid_module.os, "rename", rename)
    monkeypatch.setattr(pathlib.Path, "lstat", lstat)

    removed = compare_and_unlink_pid_record(pid_path, old)

    if race == "none":
        assert removed is True
        assert not pid_path.exists()
    else:
        assert removed is False
        assert not recycled, "verified descriptor was closed before quarantine"
        assert pid_path.read_text(encoding="utf-8") == _pid_record_text(successor)


def test_runtime_teardown_delegates_to_exact_record_cleanup(tmp_path, monkeypatch):
    from onoats._vendor.pid import PidRecord

    pid_path = _seed_pid_file(tmp_path, 55555)
    expected = PidRecord(55555, "onoats bot", 10.0)
    observed = []

    def compare(path, record):
        observed.append((path, record))
        return False

    monkeypatch.setattr("onoats._vendor.pid.compare_and_unlink_pid_record", compare)
    _remove_pid_file(pid_path, owner_record=expected)
    assert observed == [(pid_path, expected)]
    assert pid_path.exists()


def test_remove_pid_file_unconditional_without_owner(tmp_path):
    """Back-compat: with no owner_pid the removal is unconditional (the prior
    best-effort behaviour for callers that don't pass ownership)."""
    pid_path = _seed_pid_file(tmp_path, 999)
    _remove_pid_file(pid_path)
    assert not pid_path.exists()


def test_write_pid_file_refuses_live_recorder_with_indeterminate_probe(
    tmp_path, monkeypatch
):
    """[high] regression (Codex re-review): a marker-valid pid file naming a LIVE
    process whose identity can't be verified (ps probe returns None) must REFUSE
    startup, not overwrite — the same indeterminate state flush/stop refuse to act
    on. Without the guard a transient `ps` failure spawns a second recorder over a
    live one."""
    if not shutil.which("sleep"):
        pytest.skip("requires a real live process for the liveness check")
    proc = subprocess.Popen(["sleep", "30"])
    try:
        pid_path = _seed_pid_file(tmp_path, proc.pid)
        # kill(0) succeeds (process alive) but the identity readback fails.
        monkeypatch.setattr("onoats._vendor.pid._live_ps_cmdline", lambda pid: None)
        with pytest.raises(RecorderAlreadyRunningError):
            _write_pid_file(tmp_path, start_epoch=100.0)
        # The live recorder's pid file MUST survive — never overwritten.
        assert pid_path.read_text(encoding="utf-8").startswith(f"{proc.pid}\n")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_write_pid_file_refuses_live_legacy_fingerprintless_pid(tmp_path):
    """A legacy (2-line, fingerprint-less) pid file naming a LIVE process is
    unverifiable → refuse startup rather than overwrite a possibly-live recorder."""
    if not shutil.which("sleep"):
        pytest.skip("requires a real live process for the liveness check")
    proc = subprocess.Popen(["sleep", "30"])
    try:
        pid_path = tmp_path / ".active" / PID_FILENAME
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(f"{proc.pid}\nonoats-bot\n", encoding="utf-8")  # no line 3
        with pytest.raises(RecorderAlreadyRunningError):
            _write_pid_file(tmp_path, start_epoch=100.0)
        assert pid_path.exists()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.parametrize(
    "corrupt",
    [
        "",  # empty — a newer recorder mid-write (truncated)
        "garbage-not-an-int\n",  # unparseable first line
        "12345\nWRONG-MARKER\nonoats bot\n0.0\n",  # foreign / invalid marker
    ],
)
def test_remove_pid_file_fail_closed_when_unreadable(tmp_path, corrupt):
    """[high] regression (Codex adversarial review): owner-checked removal must
    fail CLOSED. If the pid file reads back as None — an empty/partial file (a
    newer recorder mid-write) or a foreign/invalid record — a draining recorder
    must NOT unlink it. Pre-fix this fell through to ``pid_path.unlink()``, which
    (paired with the old in-place truncating writer) could delete a newer
    recorder's in-progress pid file, orphaning it (invisible to
    status/stop/flush). Even with the atomic writer closing the truncation window,
    removal stays fail-closed: a None read is never our own benign mid-write."""
    pid_path = tmp_path / ".active" / PID_FILENAME
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(corrupt, encoding="utf-8")
    _remove_pid_file(pid_path, owner_pid=12345)
    assert pid_path.exists(), (
        "fail-closed: a draining recorder must not delete an unreadable/foreign "
        "pid file (it may be a newer recorder's in-progress record)"
    )


def test_write_pid_file_is_atomic_via_os_replace(tmp_path, monkeypatch):
    """[high] regression (Codex adversarial review): the pid file is written via
    temp + ``os.replace`` (atomic rename), never truncated in place. An in-place
    ``write_text`` exposes an empty/partial file mid-write; a concurrent
    owner-checked ``_remove_pid_file`` would then read None and delete the newer
    recorder's file. Pin the atomic-replace contract and assert no temp residue."""
    import os as _os

    from onoats import runtime as _runtime

    replace_dests = []
    real_replace = _os.replace

    def _spy_replace(src, dst):
        replace_dests.append(Path(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(_runtime.os, "replace", _spy_replace)
    pid_path = _write_pid_file(tmp_path, start_epoch=100.0)

    # Final record landed via os.replace into the real path — not written in place.
    assert pid_path in replace_dests, "pid file must be published via os.replace"
    assert pid_path.read_text(encoding="utf-8").startswith(f"{_os.getpid()}\n")
    # No leaked temp files in the active dir.
    leftovers = list((tmp_path / ".active").glob("*.tmp"))
    assert not leftovers, f"atomic writer leaked temp residue: {leftovers}"


def test_write_pid_file_refuses_concurrent_start_holding_instance_lock(tmp_path):
    """[high] regression (Codex adversarial review round 4): the single-instance
    guard must be ATOMIC, not check-then-replace. Two `onoats bot` starts racing
    with no valid pid file both pass the best-effort identity check; the flock is
    the gate that lets exactly ONE proceed. Simulate the race winner by holding
    the flock (a separate open file description — POSIX flock conflicts even
    within one process), then assert a second `_write_pid_file` refuses and does
    NOT publish a pid file (so the loser can't run unrepresented)."""
    import os as _os

    if sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")
    import fcntl as _fcntl

    active = tmp_path / ".active"
    active.mkdir(parents=True, exist_ok=True)
    lock_path = active / LOCK_FILENAME
    holder = _os.open(str(lock_path), _os.O_RDWR | _os.O_CREAT, 0o644)
    _fcntl.flock(holder, _fcntl.LOCK_EX | _fcntl.LOCK_NB)  # instance 1 holds the slot
    try:
        with pytest.raises(RecorderAlreadyRunningError):
            _write_pid_file(tmp_path, start_epoch=100.0)  # instance 2 loses the race
        assert not (active / PID_FILENAME).exists(), (
            "the start that lost the instance-lock race must not publish a pid file"
        )
    finally:
        _fcntl.flock(holder, _fcntl.LOCK_UN)
        _os.close(holder)


def test_instance_lock_blocks_then_frees_on_release(tmp_path):
    """The lock is exclusive while held and freed on release — so a post-drain
    start can re-acquire the slot (the stop→start handoff)."""
    import os as _os

    if sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")
    import fcntl as _fcntl

    active = tmp_path / ".active"
    active.mkdir(parents=True, exist_ok=True)
    _acquire_instance_lock(active)  # we now hold the slot
    # A concurrent acquirer (separate fd) is blocked while we hold it.
    other = _os.open(str(active / LOCK_FILENAME), _os.O_RDWR)
    try:
        with pytest.raises(OSError):
            _fcntl.flock(other, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        # Release; the slot is now free for the next start.
        _release_instance_lock()
        _fcntl.flock(other, _fcntl.LOCK_EX | _fcntl.LOCK_NB)  # must succeed now
        _fcntl.flock(other, _fcntl.LOCK_UN)
    finally:
        _os.close(other)


def test_instance_lock_rejects_symlink_leaf(tmp_path):
    """The authority path is opened no-follow; a symlink can never be locked."""
    if sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")
    active = tmp_path / ".active"
    active.mkdir()
    target = tmp_path / "attacker-lock"
    target.write_text("", encoding="utf-8")
    (active / LOCK_FILENAME).symlink_to(target)

    with pytest.raises(RecorderAlreadyRunningError, match="safe regular file"):
        _acquire_instance_lock(active)


def test_instance_lock_retries_replaced_inode_before_claim(tmp_path, monkeypatch):
    """A replaced open inode is discarded; only the current public inode wins."""
    if sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")
    import fcntl as _fcntl
    import os as _os

    from onoats import runtime as _runtime

    active = tmp_path / ".active"
    active.mkdir()
    lock_path = active / LOCK_FILENAME
    lock_path.write_text("", encoding="utf-8")
    replacement = active / "replacement"
    replacement.write_text("", encoding="utf-8")
    real_open = _os.open
    replaced = False

    def racing_open(path, flags, mode=0o777):
        nonlocal replaced
        descriptor = real_open(path, flags, mode)
        if Path(path) == lock_path and not replaced:
            replaced = True
            _os.replace(replacement, lock_path)
        return descriptor

    monkeypatch.setattr(_runtime.os, "open", racing_open)
    _acquire_instance_lock(active)
    assert replaced
    other = real_open(lock_path, _os.O_RDWR)
    try:
        with pytest.raises(OSError):
            _fcntl.flock(other, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    finally:
        _os.close(other)


def test_nested_instance_lock_detects_public_inode_replacement(tmp_path):
    if sys.platform == "win32":
        pytest.skip("flock single-instance lock is POSIX-only")
    active = tmp_path / ".active"
    _acquire_instance_lock(active)
    replacement = active / "replacement"
    replacement.write_text("", encoding="utf-8")
    replacement.replace(active / LOCK_FILENAME)

    with pytest.raises(RecorderAlreadyRunningError, match="was replaced"):
        _acquire_instance_lock(active)


def test_stt_mic_and_system_branches_do_not_clobber_each_other(tmp_path: Path):
    """Finding 6: `dual.py` constructs two independent WebSocketSTTService
    instances against one server. Sharing a single "stt" branch key let
    system's kickstart-recovery clear erase mic's still-unconfirmed warning
    even though mic's own health was never confirmed — the same hazard the
    "mic"/"system" capture branches already avoid by being instance-scoped."""
    from onoats.status import stt_branch
    from onoats.stt.launchd import recovery_message

    write_running(tmp_path, pid=1, audio_source="socket", stt_label="websocket")

    set_warning_branch(tmp_path, stt_branch("mic"), recovery_message("label-a"))
    set_warning_branch(tmp_path, stt_branch("system"), recovery_message("label-a"))
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    assert "stt-mic: " in got.warning
    assert "stt-system: " in got.warning

    # system confirms first; mic's warning must survive.
    set_warning_branch(tmp_path, stt_branch("system"), None)
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    assert "stt-mic: " in got.warning
    assert "stt-system: " not in got.warning

    # And they coexist with the shared preflight branch and the capture
    # branches, in sorted order.
    set_warning_branch(tmp_path, stt_branch(None), recovery_message("label-a"))
    set_warning_branch(tmp_path, "mic", "no input")
    got = read_status(tmp_path)
    assert got is not None and got.warning is not None
    branches = [part.split(": ", 1)[0] for part in got.warning.split("; ")]
    assert branches == sorted(branches)
    assert set(branches) == {"mic", "stt", "stt-mic"}


def test_stt_branch_keys_are_instance_scoped():
    """Finding 6: mic and system are independent instances against one
    server; a shared branch key let either one's clear erase the other's
    still-unconfirmed warning."""
    from onoats.status import stt_branch

    assert stt_branch(None) == "stt"
    assert stt_branch("mic") == "stt-mic"
    assert stt_branch("system") == "stt-system"
    assert stt_branch("mic") != stt_branch("system")


def test_swift_menu_bar_splits_on_the_documented_warning_delimiter():
    """Round-6 architecture finding: `status.py`'s header says the Swift
    menu bar's outer split must change "in lockstep" with this module's
    `warning` join delimiter, but nothing checked it — the delimiter was a
    bare `"; "` literal in five places here and one `components(separatedBy:)`
    call in Swift, and a change on either side would have silently produced a
    menu bar that renders several branches as one unbroken line (or splits
    mid-message).

    This is the lockstep mechanism the convention lacked. It reads the Swift
    source rather than importing it — the two languages cannot share a
    constant, which is the whole reason the convention exists — and fails if
    the Swift split string stops matching
    `status.WARNING_ENTRY_DELIMITER`."""
    from onoats.status import WARNING_ENTRY_DELIMITER

    swift = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "onoats-menubar"
        / "Sources"
        / "OnoatsMenuBarApp.swift"
    )
    assert swift.is_file(), swift
    source = swift.read_text(encoding="utf-8")

    # The warning renderer's outer split. Matched structurally (the
    # `components(separatedBy:)` call applied to `warning`), not by grepping
    # for the literal anywhere in the file, so an unrelated `"; "` elsewhere
    # in the Swift source cannot satisfy it.
    m = re.search(
        r"\bwarning\s*\n?\s*\.components\(separatedBy:\s*\"([^\"]*)\"\)", source
    )
    assert m is not None, (
        "OnoatsMenuBarApp.swift no longer splits `warning` with "
        "components(separatedBy:) — the status.py warning-grammar lockstep "
        "convention has no reader to stay in step with."
    )
    assert m.group(1) == WARNING_ENTRY_DELIMITER, (
        f"Swift splits `warning` on {m.group(1)!r} but "
        f"status.WARNING_ENTRY_DELIMITER is {WARNING_ENTRY_DELIMITER!r}. "
        "Change both in lockstep (see the status.py header)."
    )


def test_swift_menu_bar_shares_one_hint_splitter_across_every_hint():
    """Round-9 architecture finding: two rendering policies for one kind of
    string. `model.warning` was split on `"; "` then `" — "` inline in its own
    branch, while the login-item hint — added later, built by
    `LoginItemManager` with that same `" — "` delimiter and carrying unbounded
    text (a user-edited config.toml value, `error.localizedDescription`) —
    rendered unsplit and stretched the whole menu, the exact problem the split
    exists to prevent.

    The split now lives in one helper (`hintCaptionLines`) that every `⚠` hint
    goes through. Checked here rather than left to convention because the
    convention is what failed: the second producer inherited the wrong
    behaviour by default, and nothing said so.
    """
    sources = (
        Path(__file__).resolve().parents[1] / "native" / "onoats-menubar" / "Sources"
    )
    app_source = (sources / "OnoatsMenuBarApp.swift").read_text(encoding="utf-8")
    panel_source = (sources / "RecordingPanelView.swift").read_text(encoding="utf-8")
    assert "func hintCaptionLines(" in app_source, (
        "the shared hint splitter is gone — each hint call site is free to "
        "invent its own rendering again."
    )
    assert "struct MenuContent" not in app_source, (
        "the unreachable legacy menu can mask drift in the active recording panel"
    )
    # No hint may be rendered as a bare, unsplit menu item.
    for field, binding in (
        ("model.warning", "warning"),
        ("model.flushNote", "note"),
        ("launch.loginItemHint", "hint"),
    ):
        assert f'Text("⚠ \\({field}' not in panel_source, field
        assert f"values.append({binding})" in panel_source, field
    assert "hintCaptionLines(warning)" in panel_source


def test_read_status_survives_a_non_utf8_status_file(tmp_path: Path):
    """Round-9 finding: `read_status` promises "a partial/corrupt/drifted file
    is 'no status', never an exception", and `Path.read_text` does the I/O and
    the decode in one call — so a mojibake or mid-multibyte-truncated file
    raised `UnicodeDecodeError`, a `ValueError` subclass that is not an
    `OSError` and flew past both handlers. It escapes into `onoats status`,
    the menu-bar poller, and `write_stopped`'s read-modify-write in the
    shutdown tail."""
    status_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    status_path(tmp_path).write_bytes(b'{"schema": 2, "pid": \xff\xfe}')
    assert read_status(tmp_path) is None


@pytest.mark.parametrize("value", ["Infinity", "-Infinity", "NaN", "1e999"])
@pytest.mark.parametrize("field", ["schema", "pid", "supervisor_rc"])
def test_read_status_treats_a_non_finite_int_field_as_no_status(
    tmp_path: Path, field: str, value: str
):
    """``int()`` of a JSON ``Infinity`` raises ``OverflowError`` (``NaN`` raises
    ``ValueError``); either must read as "no status", never an exception."""
    fields = {
        "schema": "2",
        "pid": "1",
        "start_time": "1.0",
        "audio_source": '"socket"',
        "stt_label": '"x"',
        "running": "true",
        "supervisor_rc": "0",
        field: value,
    }
    body = "{" + ", ".join(f'"{k}": {v}' for k, v in fields.items()) + "}"
    status_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    status_path(tmp_path).write_text(body)
    assert read_status(tmp_path) is None


def test_read_status_accepts_the_finite_baseline_record(tmp_path: Path):
    body = (
        '{"schema": 2, "pid": 1, "start_time": 1.0, "audio_source": "socket", '
        '"stt_label": "x", "running": true, "supervisor_rc": 0}'
    )
    status_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    status_path(tmp_path).write_text(body)
    record = read_status(tmp_path)
    assert record is not None and record.supervisor_rc == 0


def _read_status_with_deadline(data_dir: Path, fifo: Path | None = None):
    """``read_status`` in a worker thread, bounded so a hang fails, not freezes.

    A reader blocked opening ``fifo`` is released by opening its write end.
    """
    import threading

    result: list = []
    worker = threading.Thread(
        target=lambda: result.append(read_status(data_dir)), daemon=True
    )
    worker.start()
    worker.join(timeout=5)
    hung = worker.is_alive()
    if hung and fifo is not None:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        worker.join(timeout=5)
    assert not hung, "read_status blocked"
    return result[0]


def test_read_status_does_not_block_on_a_fifo(tmp_path: Path):
    """A FIFO at the status leaf made every reader (``onoats status``,
    ``status --json``, ``write_stopped`` in the shutdown tail) block forever
    in ``open``. It is not a file we wrote, so it reads as no status."""
    path = status_path(tmp_path)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    assert _read_status_with_deadline(tmp_path, fifo=path) is None


def test_read_status_does_not_follow_a_symlink(tmp_path: Path):
    target = tmp_path / "elsewhere.json"
    write_status(tmp_path / "other", _record())
    target.write_bytes(status_path(tmp_path / "other").read_bytes())
    path = status_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    assert read_status(tmp_path) is None


def test_read_status_refuses_an_oversized_file(tmp_path: Path, monkeypatch):
    import onoats.status as status_mod

    write_status(tmp_path, _record())
    size = status_path(tmp_path).stat().st_size
    monkeypatch.setattr(status_mod, "STATUS_MAX_BYTES", size - 1)
    assert read_status(tmp_path) is None
    monkeypatch.setattr(status_mod, "STATUS_MAX_BYTES", size)
    assert read_status(tmp_path) == _record()


@pytest.mark.parametrize(
    "payload",
    [
        None,
        b"",
        b"{",
        b"[]",
        b'{"schema": 2}',
        b"\xef\xbb\xbf{}",
        b'{"schema": 2, "pid": 1, "start_time": 1, "audio_source": "s",'
        b' "stt_label": "x", "running": true}\r\n',
        b'{"schema": 2, "pid": 1, "start_time": 1, "audio_source": "s",'
        b' "stt_label": "x\r\ny", "running": true}',
        b'{"schema": 2, "pid": 1, "start_time": 1, "audio_source": "s",'
        b' "stt_label": "x\\u00e9", "running": false, "warning": "w"}',
    ],
)
def test_read_status_of_a_regular_file_matches_the_pathname_read(
    tmp_path: Path, payload, monkeypatch
):
    """Regular files read exactly as the old ``Path.read_text`` path did
    (including its newline translation, which only ever touched JSON
    whitespace or a string the strict parser rejects either way)."""
    from onoats import status as status_mod

    path = status_path(tmp_path)
    if payload is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(payload)
    new = read_status(tmp_path)

    def pathname_reader(p: Path):
        try:
            return p.read_text(encoding="utf-8").encode("utf-8")
        except OSError:
            return None

    monkeypatch.setattr(status_mod, "_read_status_bytes", pathname_reader)
    assert new == read_status(tmp_path)


def test_write_running_carries_forward_a_branch_warning(tmp_path: Path):
    """Round-9 finding: `write_running` builds a FRESH record, which is right
    for every field except the one with a second, concurrent, *merging*
    writer. The socket supervisor's capturer-event drain is live before the
    recorder's start write, so a `zero-run-warning` (a mic delivering pure
    silence) could land first and be erased a moment later — permanently,
    because the branch is only emitted on the transition and nothing
    re-asserts it. `cli.py`'s `active_warnings` dict used to absorb this by
    accident and went away when `set_warning_branch` became the single
    writer."""
    write_running(tmp_path, pid=os.getpid(), audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "mic", "only zero samples for ~30 s")
    # The recorder's own start write, landing after the supervisor's event.
    write_running(
        tmp_path,
        pid=os.getpid(),
        audio_source="socket",
        stt_label="websocket",
        warning="stt: server restarted automatically",
    )
    got = read_status(tmp_path)
    assert got is not None
    assert got.stt_label == "websocket"
    branches = _parse_warning_branches(got.warning)
    assert branches == {
        "mic": "only zero samples for ~30 s",
        "stt": "server restarted automatically",
    }
    # Still clearable through the normal single writer.
    set_warning_branch(tmp_path, "mic", None)
    got = read_status(tmp_path)
    assert got is not None
    assert _parse_warning_branches(got.warning) == {
        "stt": "server restarted automatically"
    }


def test_write_running_does_not_inherit_a_stale_sessions_warning(tmp_path: Path):
    """The other half: a crashed previous session leaves `running=true` on
    disk. Its warnings describe a session that is gone and must not be
    donated to the new one."""
    write_status(tmp_path, _record(pid=999_999, warning="mic: stale from last time"))
    write_running(tmp_path, pid=4242, audio_source="socket", stt_label="mlx")
    got = read_status(tmp_path)
    assert got is not None and got.warning is None


def test_write_running_carry_forward_keeps_a_malformed_warning_visible(tmp_path: Path):
    """A value the grammar cannot parse cannot be merged into the grammar
    either — re-rendering would drop it, turning the logged misuse into a
    silent one."""
    write_running(tmp_path, pid=os.getpid(), audio_source="socket", stt_label="mlx")
    set_warning_branch(tmp_path, "mic", "zero samples")
    write_running(
        tmp_path,
        pid=os.getpid(),
        audio_source="socket",
        stt_label="mlx",
        warning="not-branch-shaped",
    )
    got = read_status(tmp_path)
    assert got is not None and got.warning == "not-branch-shaped"


def test_login_item_sync_is_owned_by_app_lifecycle_not_the_recorder_model():
    """Round-6 deferral, resolved in round 10.

    `RecorderModel.init()` spawned the login-item sync and published the hint
    as a `@Published` field, justified only by "RecorderModel is constructed
    once, at OnoatsMenuBarApp startup". That is a coincidence of construction
    timing, not an ownership claim: reconciling `config.toml`'s
    `launch_at_login` against `SMAppService` has nothing to do with the status
    file or pid-file liveness, which is what that class's own doc comment says
    it is for. It now lives on `LaunchState`, owned by `OnoatsMenuBarApp` via
    `@StateObject` — the same once-per-launch guarantee, from the object that
    actually represents the launch.

    Pinned here because this environment has no Xcode license, so nothing else
    would notice the concern drifting back.
    """
    sources = (
        Path(__file__).resolve().parents[1] / "native" / "onoats-menubar" / "Sources"
    )
    recorder = (sources / "RecorderModel.swift").read_text(encoding="utf-8")
    app = (sources / "OnoatsMenuBarApp.swift").read_text(encoding="utf-8")
    launch = (sources / "LaunchState.swift").read_text(encoding="utf-8")

    assert "LoginItemManager" not in recorder, (
        "the login-item sync is back in RecorderModel; it belongs to app "
        "lifecycle, not to the status-file consumer"
    )
    assert "loginItemHint" not in recorder

    assert "final class LaunchState" in launch
    assert "LoginItemManager.sync(" in launch
    # Owned once per launch by the App, and observed by the menu separately
    # from recorder state.
    assert "@StateObject private var launch: LaunchState\n" in app
    assert app.count("LaunchState()") == 1  # in `init`, shared with the app delegate
    assert "_launch = StateObject(wrappedValue: launch)" in app
    assert "@ObservedObject var launch: LaunchState" in app
    # The @MainActor isolation verified in round 8 is preserved: the sync runs
    # off the main actor and hops back through a dedicated isolated method
    # rather than a nested closure recapturing `self`.
    assert "@MainActor\nfinal class LaunchState" in launch
    assert "Task.detached" in launch
    assert "private func applyRegistration(" in launch


def _pid_payload(pid: int = 4321, epoch: float = 10.5) -> str:
    return f"{pid}\nonoats-bot\nonoats bot\n{epoch}\n"


@pytest.mark.parametrize(
    "unsafe_kind",
    ["fifo", "symlink", "oversized", "group-writable", "foreign-owner"],
)
def test_pid_authority_readers_reject_the_full_unsafe_file_space(
    tmp_path, monkeypatch, unsafe_kind
):
    """All public identity parsers share bounded no-follow authority reads."""
    from onoats._vendor import pid as pid_module

    path = tmp_path / "onoats.pid"
    if unsafe_kind == "fifo":
        os.mkfifo(path)
    elif unsafe_kind == "symlink":
        target = tmp_path / "target.pid"
        target.write_text(_pid_payload(), encoding="utf-8")
        path.symlink_to(target)
    elif unsafe_kind == "oversized":
        path.write_bytes(_pid_payload().encode() + b"x" * pid_module.PID_MAX_BYTES)
    else:
        path.write_text(_pid_payload(), encoding="utf-8")
        if unsafe_kind == "group-writable":
            path.chmod(0o660)
        else:
            monkeypatch.setattr(
                pid_module.os,
                "geteuid",
                lambda: path.stat().st_uid + 1,
            )

    expected = pid_module.PidRecord(4321, "onoats bot", 10.5)
    assert pid_module.read_pid_file(path) is None
    assert pid_module.read_pid_record(path) is None
    target = pid_module.resolve_flush_target(path)
    assert target.pid is None and target.record is None
    assert pid_module.compare_and_unlink_pid_record(path, expected) is False
    assert path.exists() or path.is_symlink()


@pytest.mark.parametrize("reader_name", ["read_pid_file", "read_pid_record"])
def test_pid_authority_read_rejects_path_replacement_and_preserves_successor(
    tmp_path, monkeypatch, reader_name
):
    from onoats._vendor import pid as pid_module

    path = tmp_path / "onoats.pid"
    path.write_text(_pid_payload(4321, 10.5), encoding="utf-8")
    successor = tmp_path / "successor.pid"
    successor.write_text(_pid_payload(9876, 11.5), encoding="utf-8")
    real_read = pid_module.os.read
    replaced = False

    def replace_after_read(descriptor, count):
        nonlocal replaced
        data = real_read(descriptor, count)
        if not replaced:
            replaced = True
            os.replace(successor, path)
        return data

    monkeypatch.setattr(pid_module.os, "read", replace_after_read)
    assert getattr(pid_module, reader_name)(path) is None
    assert path.read_text(encoding="utf-8") == _pid_payload(9876, 11.5)


def test_pid_authority_read_accepts_safe_bounded_owned_regular_file(tmp_path):
    from onoats._vendor.pid import PidRecord, read_pid_file, read_pid_record

    path = tmp_path / "onoats.pid"
    path.write_text(_pid_payload(), encoding="utf-8")
    path.chmod(0o600)
    assert read_pid_file(path) == 4321
    assert read_pid_record(path) == PidRecord(4321, "onoats bot", 10.5)


@pytest.mark.parametrize(
    ("raw_pid", "valid"),
    [
        ("0", False),
        ("-1", False),
        (str((1 << 31) - 1), True),
        (str(1 << 31), False),
        ("not-a-pid", False),
        ("4321", True),
    ],
    ids=["zero", "negative", "pid-t-max", "overflow", "malformed", "valid"],
)
def test_pid_value_validation_is_shared_by_all_authority_callers(
    tmp_path, monkeypatch, raw_pid, valid
):
    """Readers and signal/liveness resolution accept only positive pid_t."""
    from onoats._vendor import pid as pid_module

    path = tmp_path / "onoats.pid"
    path.write_text(f"{raw_pid}\nonoats-bot\nonoats bot\n10.5\n", encoding="utf-8")
    record = pid_module.read_pid_record(path)
    assert (record is not None) is valid
    assert (pid_module.read_pid_file(path) is not None) is valid
    probed: list[int] = []

    def kill(pid, _signal):
        probed.append(pid)
        raise ProcessLookupError

    monkeypatch.setattr(pid_module.os, "kill", kill)
    target = pid_module.resolve_flush_target(path)
    if valid:
        assert target.record is not None
        assert probed == [int(raw_pid)]
    else:
        assert target.record is None
        assert probed == []


def test_session_config_repr_never_contains_secrets() -> None:
    import dataclasses

    from onoats.runtime import RecorderSessionConfig

    hidden = {f.name for f in dataclasses.fields(RecorderSessionConfig) if not f.repr}
    assert {"secrets", "stt_endpoint"} <= hidden


@pytest.mark.parametrize("record_age", ["previous-session", "this-session"])
def test_stamp_supervisor_failure_never_rewrites_a_previous_sessions_record(
    tmp_path: Path, record_age: str
):
    """A Start whose own status write failed leaves the previous record on disk."""
    write_running(tmp_path, pid=11, audio_source="socket", stt_label="mlx")
    write_stopped(tmp_path, exit_reason="clean")
    record = read_status(tmp_path)
    floor = record.start_time + (10.0 if record_age == "previous-session" else -10.0)
    result = stamp_supervisor_failure(
        tmp_path,
        exit_reason="capturer-crash",
        supervisor_rc=1,
        last_error="capturer exited mid-session",
        not_before=floor,
    )
    after = read_status(tmp_path)
    if record_age == "previous-session":
        assert result is None
        assert after == record
    else:
        assert result is not None
        assert after.exit_reason == "capturer-crash"


# ---------------------------------------------------------------------------
# Phase 5: ``warning_at`` / ``stopped_at`` stamps
# ---------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """A controllable ``time.time`` for the status module."""
    now = [1000.0]
    monkeypatch.setattr("onoats.status.time.time", lambda: now[0])
    return now


def _running(tmp_path, **kw):
    return write_running(
        tmp_path, pid=os.getpid(), audio_source="socket", stt_label="x", **kw
    )


def test_set_warning_branch_stamps_set_change_unchanged_and_clear(tmp_path, clock):
    _running(tmp_path)
    set_warning_branch(tmp_path, "system", "silent")
    assert read_status(tmp_path).warning_at == {"system": 1000.0}

    clock[0] = 1100.0  # unchanged re-set keeps the original time
    set_warning_branch(tmp_path, "system", "silent")
    assert read_status(tmp_path).warning_at == {"system": 1000.0}

    clock[0] = 1200.0  # a changed message is re-stamped
    set_warning_branch(tmp_path, "system", "still silent")
    assert read_status(tmp_path).warning_at == {"system": 1200.0}

    clock[0] = 1300.0  # a second branch does not disturb the first
    set_warning_branch(tmp_path, "mic", "quiet")
    assert read_status(tmp_path).warning_at == {"system": 1200.0, "mic": 1300.0}

    set_warning_branch(tmp_path, "system", None)  # clearing drops the time
    rec = read_status(tmp_path)
    assert rec.warning_at == {"mic": 1300.0}
    assert rec.warning == "mic: quiet"


def test_unchanged_comparison_uses_the_sanitized_message(tmp_path, clock):
    _running(tmp_path)
    set_warning_branch(tmp_path, "mic", "a; b")  # stored as "a, b"
    clock[0] = 2000.0
    set_warning_branch(tmp_path, "mic", "a; b")
    assert read_status(tmp_path).warning_at == {"mic": 1000.0}


def test_write_running_stamps_the_branches_it_sets(tmp_path, clock):
    from onoats.status import format_warning_branch

    _running(tmp_path, warning=format_warning_branch("stt", "recovered"))
    rec = read_status(tmp_path)
    assert rec.warning_at == {"stt": 1000.0}


def test_write_running_carries_existing_warnings_and_their_times(tmp_path, clock):
    from onoats.status import format_warning_branch

    _running(tmp_path)
    set_warning_branch(tmp_path, "mic", "silent")  # stamped at 1000
    clock[0] = 1500.0
    _running(tmp_path, warning=format_warning_branch("stt", "recovered"))
    rec = read_status(tmp_path)
    assert rec.warning == "mic: silent; stt: recovered"
    assert rec.warning_at == {"mic": 1000.0, "stt": 1500.0}

    clock[0] = 1600.0  # the same branch set again, unchanged, keeps its time
    _running(tmp_path, warning=format_warning_branch("stt", "recovered"))
    assert read_status(tmp_path).warning_at == {"mic": 1000.0, "stt": 1500.0}


def test_write_running_after_a_stopped_record_starts_fresh(tmp_path, clock):
    _running(tmp_path)
    set_warning_branch(tmp_path, "mic", "silent")
    write_stopped(tmp_path)
    clock[0] = 5000.0
    _running(tmp_path)
    rec = read_status(tmp_path)
    assert rec.warning is None
    assert rec.warning_at == {}
    assert rec.stopped_at is None


def test_write_stopped_stamps_stopped_at_and_keeps_the_warning(tmp_path, clock):
    _running(tmp_path)
    set_warning_branch(tmp_path, "system", "silent")
    clock[0] = 1700.0
    write_stopped(tmp_path)
    rec = read_status(tmp_path)
    assert rec.running is False
    assert rec.stopped_at == 1700.0
    assert rec.warning == "system: silent"
    assert rec.warning_at == {"system": 1000.0}


def test_write_stopped_fallback_record_is_stamped(tmp_path, clock):
    write_stopped(tmp_path, exit_reason="boom")
    assert read_status(tmp_path).stopped_at == 1000.0


def test_stamp_supervisor_failure_keeps_the_first_terminal_stamp(tmp_path, clock):
    _running(tmp_path)
    clock[0] = 1700.0
    write_stopped(tmp_path)
    clock[0] = 1800.0
    stamp_supervisor_failure(tmp_path, exit_reason="capturer-crash", supervisor_rc=1)
    rec = read_status(tmp_path)
    assert rec.exit_reason == "capturer-crash"
    assert rec.stopped_at == 1700.0


def test_stamp_supervisor_failure_stamps_when_nothing_stamped_first(tmp_path, clock):
    _running(tmp_path)
    clock[0] = 1800.0
    stamp_supervisor_failure(tmp_path, exit_reason="capturer-crash", supervisor_rc=1)
    assert read_status(tmp_path).stopped_at == 1800.0


def test_prestart_records_are_fresh(tmp_path, clock):
    from onoats.status import write_prestart_failure

    _running(tmp_path)
    set_warning_branch(tmp_path, "mic", "silent")
    write_prestart_waiting(tmp_path, audio_source="socket", note="waiting")
    waiting = read_status(tmp_path)
    assert waiting.warning_at == {}
    assert waiting.stopped_at is None

    clock[0] = 3000.0
    write_prestart_failure(
        tmp_path, audio_source="socket", exit_reason="x", last_error="y"
    )
    failed = read_status(tmp_path)
    assert failed.warning_at == {}
    assert failed.stopped_at == 3000.0


def test_stamps_survive_every_read_modify_write(tmp_path, clock):
    from dataclasses import replace

    _running(tmp_path)
    set_warning_branch(tmp_path, "mic", "silent")
    set_devices(tmp_path, mic_device="m", system_device="s")
    clock[0] = 1700.0
    write_stopped(tmp_path)
    mark_rotation(tmp_path, when=5.0)
    rec = read_status(tmp_path)
    assert rec.warning_at == {"mic": 1000.0}
    assert rec.stopped_at == 1700.0
    write_status(tmp_path, replace(rec, last_error="e"))
    assert read_status(tmp_path).warning_at == {"mic": 1000.0}


def test_a_warning_without_warning_at_reads_as_empty(tmp_path):
    _running(tmp_path)
    path = status_path(tmp_path)
    obj = json.loads(path.read_text())
    obj["warning"] = "mic: silent"
    del obj["warning_at"], obj["stopped_at"]
    path.write_text(json.dumps(obj))
    rec = read_status(tmp_path)
    assert rec.warning == "mic: silent"
    assert rec.warning_at == {}
    assert rec.stopped_at is None


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        ["a"],
        None,
        {"mic": "soon"},
        {"mic": True},
        {"mic": None},
        {"mic": float("inf")},
    ],
)
def test_malformed_stamps_never_reject_the_record(tmp_path, bad):
    _running(tmp_path)
    path = status_path(tmp_path)
    obj = json.loads(path.read_text().replace("Infinity", "1e999"))
    obj["warning_at"] = bad
    obj["stopped_at"] = bad if not isinstance(bad, dict) else "later"
    path.write_text(json.dumps(obj))
    rec = read_status(tmp_path)
    assert rec is not None
    assert rec.warning_at == {}
    assert rec.stopped_at is None


def test_a_good_entry_survives_next_to_a_bad_one(tmp_path):
    _running(tmp_path)
    path = status_path(tmp_path)
    obj = json.loads(path.read_text())
    obj["warning_at"] = {"mic": 5, "system": "no", "stt": False}
    path.write_text(json.dumps(obj))
    assert read_status(tmp_path).warning_at == {"mic": 5.0}


def test_an_integer_too_large_for_a_float_is_dropped_not_fatal(tmp_path):
    """``float(10**400)`` raises ``OverflowError``; that must not reject the record."""
    _running(tmp_path)
    path = status_path(tmp_path)
    obj = json.loads(path.read_text())
    obj["warning_at"] = {"mic": 5, "system": 10**400}
    obj["stopped_at"] = 10**400
    path.write_text(json.dumps(obj))
    rec = read_status(tmp_path)
    assert rec is not None
    assert rec.warning_at == {"mic": 5.0}
    assert rec.stopped_at is None


def test_write_stopped_keeps_the_same_runs_earlier_stop_stamp(tmp_path, clock):
    _running(tmp_path)
    clock[0] = 1700.0
    stamp_supervisor_failure(
        tmp_path, exit_reason="recorder-drain-timeout", supervisor_rc=1
    )
    clock[0] = 1800.0  # a slow recorder writes its own stop afterwards
    write_stopped(tmp_path)
    assert read_status(tmp_path).stopped_at == 1700.0


def test_write_stopped_restamps_a_previous_runs_record(tmp_path, clock):
    write_status(
        tmp_path,
        StatusRecord(
            schema=STATUS_SCHEMA_VERSION,
            pid=os.getpid() + 1,  # another process's leftover stopped record
            start_time=1.0,
            audio_source="socket",
            stt_label="x",
            running=False,
            stopped_at=50.0,
        ),
    )
    clock[0] = 1800.0
    write_stopped(tmp_path)
    assert read_status(tmp_path).stopped_at == 1800.0


# The ``warning_at`` stamp rule over its whole space, for one branch ("mic")
# beside an untouched stamped neighbour ("stt"). Old state: absent, absent with
# a stray stamp, present unstamped, present stamped. New state: cleared, set
# to the same message, set to a message equal only after sanitizing, changed.
_OLD_STATES = {
    "absent": ({}, {}),
    "absent-stray-stamp": ({}, {"mic": 10.0}),
    "present-unstamped": ({"mic": "a, b"}, {}),
    "present-stamped": ({"mic": "a, b"}, {"mic": 10.0}),
}
_NEW_STATES = {
    "cleared": None,
    "same": "a, b",
    "sanitized-same": "a; b",
    "changed": "c",
}


def _expected_mic_stamp(old_state: str, new_state: str) -> float | None:
    if new_state == "cleared":
        return None
    if old_state.startswith("absent") or new_state == "changed":
        return 99.0
    return 10.0 if old_state == "present-stamped" else None


_RESTAMP_CELLS = [(o, n) for o in _OLD_STATES for n in _NEW_STATES]


@pytest.mark.parametrize(("old_state", "new_state"), _RESTAMP_CELLS)
def test_restamp_whole_space(old_state, new_state):
    from onoats.status import _restamp

    old, old_at = _OLD_STATES[old_state]
    old = {**old, "stt": "up"}
    old_at = {**old_at, "stt": 5.0}
    new = {b: m for b, m in old.items() if b != "mic"}
    if _NEW_STATES[new_state] is not None:
        new["mic"] = _NEW_STATES[new_state]
    expected = {"stt": 5.0}
    stamp = _expected_mic_stamp(old_state, new_state)
    if stamp is not None:
        expected["mic"] = stamp
    assert _restamp(old, old_at, new, 99.0) == expected


def _plant_warnings(tmp_path, old_state: str) -> None:
    from dataclasses import replace

    from onoats.status import format_warning_branch

    old, old_at = _OLD_STATES[old_state]
    branches = {**old, "stt": "up"}
    _running(tmp_path)
    rec = read_status(tmp_path)
    warning = "; ".join(format_warning_branch(b, branches[b]) for b in sorted(branches))
    write_status(
        tmp_path, replace(rec, warning=warning, warning_at={**old_at, "stt": 5.0})
    )


@pytest.mark.parametrize(("old_state", "new_state"), _RESTAMP_CELLS)
def test_both_warning_writers_follow_the_one_stamp_rule(
    tmp_path, clock, old_state, new_state
):
    # set_warning_branch covers every cell; write_running cannot clear a branch,
    # so it covers the set cells. Both must match the rule table above.
    from onoats.status import format_warning_branch

    stamp = _expected_mic_stamp(old_state, new_state)
    expected = {"stt": 5.0} if stamp is None else {"stt": 5.0, "mic": stamp}
    message = _NEW_STATES[new_state]

    clock[0] = 1.0
    _plant_warnings(tmp_path, old_state)
    clock[0] = 99.0
    set_warning_branch(tmp_path, "mic", message)
    assert read_status(tmp_path).warning_at == expected

    if message is None:
        return
    clock[0] = 1.0
    _plant_warnings(tmp_path, old_state)
    clock[0] = 99.0
    _running(tmp_path, warning=format_warning_branch("mic", message))
    assert read_status(tmp_path).warning_at == expected
