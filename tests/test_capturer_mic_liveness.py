"""Source pins for the capturer's liveness/recovery invariants.

The heartbeat state space also has a direct Swift harness. These source checks
pin the load-bearing integration shape that the pure harness cannot see.
"""

from __future__ import annotations

import re
from pathlib import Path

SOURCES = Path(__file__).resolve().parents[1] / "native" / "onoats-capturer" / "Sources"
MIC = (SOURCES / "MicCapture.swift").read_text()
RESAMPLER = (SOURCES / "Resampler.swift").read_text()
SYSTEM = (SOURCES / "SystemCapture.swift").read_text()
MAIN = (SOURCES / "main.swift").read_text()
WRITER = (SOURCES / "FrameWriter.swift").read_text()
WATCHDOG = (SOURCES / "ProcessSuspensionWatchdog.swift").read_text()
SUPPORT = (SOURCES / "Support.swift").read_text()


def _body(src: str, header: str) -> str:
    """Text from ``header`` to the next 4-space-indented ``func``/declaration."""
    start = src.index(header)
    m = re.search(
        r"\n    (?:@discardableResult\n    )?(?:private )?func ",
        src[start + len(header) :],
    )
    end = start + len(header) + (m.start() if m else len(src))
    return src[start:end]


def test_first_bind_is_bounded_and_off_the_main_thread():
    """start() must not run bind() inline: a blocked AudioDeviceStart would
    wedge main (no "streaming", no signal handling) — observed 2026-09-25."""
    start = _body(MIC, "    func start() throws {")
    assert "DispatchQueue.global().async" in start
    assert "done.wait(timeout:" in start
    assert not re.search(r"^ {8}try bind\(\)\s*$", start, re.MULTILINE), (
        "bind() called inline on the caller's thread again"
    )


def test_start_holds_for_the_first_coreaudio_call_before_the_bind_bound():
    """The listener install is the capturer's first CoreAudio call and pays for
    HAL client initialisation. start() must wait for it (bounded, loud) BEFORE
    the 5 s bind bound begins, so the system tap is never created ahead of the
    mic (2026-09-26 bisect) and the bind bound is not spent on HAL init."""
    start = _body(MIC, "    func start() throws {")
    assert "installDeviceListener()" in start
    assert start.index("halReady.wait(timeout:") < start.index("done.wait(timeout:")
    assert "halInitCapSec" in start and "throw CapturerError(" in start
    # The cap is checked before the "holding" warning so the last iteration
    # does not promise a hold it then abandons.
    cap = start.index("waited >= Self.halInitCapSec")
    assert cap < start.index("holding the system-audio")
    # On the bind thread: install, THEN release the hold, THEN the tracked bind.
    assert (
        start.index("installDeviceListener()")
        < start.index("halReady.signal()")
        < start.index("runTrackedBind")
    )
    # The retry loop only starts after the first call returned, so a "first call
    # pending" retry guard would be dead code; it must not come back unnoticed.
    assert "halInitPending" not in MIC and "halInitIsPending" not in MIC


def test_stale_first_bind_without_a_listener_starts_the_retry_loop():
    """A first bind discarded as stale commits nothing. With the device-change
    listener installed the notification that made it stale queues a rebind;
    without one nothing would, and 'me' would stay on paced silence all session."""
    start = _body(MIC, "    func start() throws {")
    assert "let bound = try bind()" in start
    assert "outcome.finish(error: nil, bound: bound)" in start
    branch = start[start.index("!outcome.bound") :]
    assert "listenerInstalled" in branch
    assert "retryStalledBind(attempt: 1)" in branch


def test_device_identity_is_read_off_the_bind_path():
    """The name/UID reads are coreaudiod round trips. They must run on
    announceQueue after the commit, not inside bind()'s synchronous path, or a slow
    coreaudiod holds start() (and so the system tap) behind a bind that already
    captures."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    commit = bind.index("deviceID = device")
    announce = bind.index("announceQueue.async")
    assert commit < announce
    assert bind.index("deviceIdentity(device)") > announce


def test_default_change_counter_is_read_before_the_device_lookup():
    """bind() skips the post-start "is the default still this device" round trip
    unless a change notification arrived. The counter must be read BEFORE the
    lookup: read after, a change notified in between is missed and the rebind it
    queued discards itself behind this bind, leaving the mic on the old device."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    assert bind.index("let changeAtLookup = defaultChangeCount") < bind.index(
        "let device = defaultInputDeviceID()"
    )
    # No listener (not installed / install failed) means nothing reports a change.
    assert "!listening && defaultInputDeviceID() != device" in bind
    listener = MIC[MIC.index("private lazy var deviceListener") :].split("init(emit:")[
        0
    ]
    assert "defaultChangeCount &+= 1" in listener
    assert listener.index("defaultChangeCount &+= 1") < listener.index("rebind(")


def test_default_change_counter_is_compared_under_the_commit_lock():
    """A notification counted between an early compare and the commit queues a
    rebind that may already have unbound; its bind then finds this commit's
    ioProcID and discards itself, leaving capture on the old device. The compare
    must sit in the same bindLock section that decides ``stale``."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    stale = bind.index("let stale =")
    section = bind[
        bind.rfind("bindLock.lock()", 0, stale) : bind.index("bindLock.unlock()", stale)
    ]
    assert "defaultChangeCount != changeAtLookup" in section
    assert "ioProcID = proc" in section
    # No compare of the counter outside that section.
    assert bind.count("defaultChangeCount != changeAtLookup") == 1


def test_retry_tick_decides_from_one_bind_state_snapshot():
    """Settled state and the youngest in-flight bind are read in ONE bindLock
    section: read apart, a young bind can commit and drop its token in between,
    and the tick starts a redundant bind (a second IOProc until it discards)."""
    retry = _body(MIC, "    private func retryStalledBind(attempt: Int) {")
    lock = retry.index("bindLock.lock()")
    unlock = retry.index("bindLock.unlock()")
    snapshot = retry[lock:unlock]
    assert "ioProcID != nil || bindClosed" in snapshot
    assert "inFlightBinds.values.max()" in snapshot
    assert retry.count("bindLock.lock()") == 1
    assert "youngestInFlightBindAgeSec" not in MIC
    # The final ERROR must not promise a rebind when no listener exists.
    assert "listenerInstalled" in snapshot
    assert "no device-change listener" in retry


def test_retry_bind_is_held_while_a_young_bind_is_still_running():
    """A slow-but-alive bind must not be duplicated (a second bind only queues on
    the same coreaudiod lock); a stuck one still gets its retry."""
    retry = _body(MIC, "    private func retryStalledBind(attempt: Int) {")
    assert "youngestBindStart" in retry
    assert "stuckBindSec" in retry
    assert "scheduleStallRetry(attempt: attempt)" in retry  # held: same attempt
    assert "scheduleStallRetry(attempt: attempt + 1)" in retry  # retried: next
    assert "runTrackedBind" in retry
    start = _body(MIC, "    func start() throws {")
    assert "runTrackedBind" in start
    # The hold is judged BEFORE the exhaustion guard: after the last retry the
    # next tick finds that bind young, and must wait for it instead of logging
    # "still not bound" (ERROR at ~75 s, not ~65 s) while it may still commit.
    assert retry.index("Self.stuckBindSec") < retry.index(
        "guard attempt <= Self.maxStallRetries"
    )


def test_late_announcements_and_torn_down_binds_are_dropped():
    """announceQueue submission happens outside bindLock, so announcements can
    reach the queue out of commit order; a generation stamped under bindLock at
    commit (and bumped by unbind) lets a stale one drop itself before it reads
    the identity of a superseded/removed device. A bind that starts after stop()
    must not start IO at all."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    commit = bind.index("deviceID = device")
    assert commit < bind.index("announceGeneration = bindGeneration")
    announce = bind.index("announceQueue.async")
    assert announce < bind.index("bindGeneration == announceGeneration")
    identity = bind.index("deviceIdentity(device)")
    assert bind.index("bindGeneration == announceGeneration") < identity
    # Checked again after the (blocking) identity reads, before anything is
    # logged or emitted: a rebind or stop() can land while they block.
    recheck = bind.find("bindGeneration == announceGeneration", identity)
    assert recheck != -1
    assert recheck < bind.index("emitEvent(", identity)
    assert recheck < bind.index("logLine(", identity)
    unbind = _body(MIC, "    private func unbind() {")
    assert "bindGeneration &+= 1" in unbind
    # stop() already ran: return before any HAL call.
    assert bind.index("if closed { return false }") < bind.index(
        "let device = defaultInputDeviceID()"
    )


def test_event_lines_cannot_be_split_by_field_text():
    """Device name/UID reach ``emitEvent`` from coreaudiod unsanitized; a newline
    in one would start a forged ``ONOATS-EVENT`` line the supervisor parses. The
    sink replaces every C0/DEL/C1 control character before the single newline."""
    emit = SUPPORT[SUPPORT.index("func emitEvent(") :].split("\n}\n")[0]
    clean = SUPPORT[SUPPORT.index("func singleLine(") :].split("\n}\n")[0]
    assert "singleLine(type)" in emit and "singleLine(fields)" in emit
    assert emit.count('"\\n"') == 1
    assert "scalar.value < 0x20" in clean
    assert "(0x7F...0x9F).contains(scalar.value)" in clean


def test_bind_commit_is_guarded_against_double_iproc():
    """bind() can run on several threads (first attempt, rebind, stall retry);
    a late finisher must discard its own IOProc rather than double-feed."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    assert "bindLock.lock()" in bind
    assert "ioProcID != nil" in bind and "bindClosed" in bind
    assert "AudioDeviceDestroyIOProcID(device, proc)" in bind.split("if stale")[1]
    assert "bindClosed = true" in _body(MIC, "    func stop() {")


def test_stale_data_rebind_is_mic_only_and_requires_a_committed_bind():
    """The system tap legitimately delivers nothing while nothing renders audio,
    so it must never get the stale-data rebind; on the mic it must skip the
    never-bound case (retryStalledBind's job) to avoid parking rebindQueue in a
    stuck AudioDeviceStart."""
    assert "onStale" not in SYSTEM
    assert "var onStale" in RESAMPLER
    hook = MIC[MIC.index("chunker.onStale = ") :].split("chunker.activate()")[0]
    assert "ioProcID != nil" in hook
    assert "guard bound else { return }" in hook


def test_system_heartbeat_stall_is_content_independent_and_off_lock():
    """The system branch may not infer failure from silence or its IOProc.
    The pacer samples process uptime before locking and dispatches terminal
    action only after releasing the chunker lock."""
    assert "static let thresholdNs: UInt64 = 2_000_000_000" in WATCHDOG
    assert "gap > Self.thresholdNs" in WATCHDOG
    assert "onHeartbeatStall" in SYSTEM

    pacer = _body(RESAMPLER, "    private func runPacer() {")
    assert pacer.index("let now = MonotonicClock.nowNanos()") < pacer.index(
        "lock.lock()"
    )
    callback = pacer.index("callback(gap)")
    assert pacer.rfind("lock.unlock()", 0, callback) != -1
    assert "samples.contains" not in pacer

    assert "captureHeartbeatStalled" in MAIN
    assert "hardExitAfterSeconds: 2.0" in MAIN
    assert MAIN.index("hardExitAfterSeconds: 2.0") < MAIN.index(
        "try systemCapture.start()"
    )

    heartbeat = MAIN[MAIN.index("onHeartbeatStall:") : MAIN.index("emit: { pcm, ns in")]
    assert "logLine(" not in heartbeat
    trigger = _body(MAIN, "    func trigger(")
    assert trigger.index("guard terminalAdmission.admit()") < trigger.index(
        'if logAsError { logLine("ERROR:'
    )


def test_losing_startup_failure_cannot_replace_terminal_owner():
    """A startup fail racing an admitted terminal event must wait for that
    owner. It may not call exit with its losing rc or emit a losing ERROR."""
    fail = MAIN[MAIN.index("func fail(") : MAIN.index("// MARK: - arguments")]
    assert "if !Teardown.shared.trigger" in fail
    assert "while true" in fail
    assert "exit(rc)" not in fail
    assert "logLine(" not in fail


def test_terminal_admission_quiesces_both_branches_before_cleanup():
    """No branch may emit queued audio while the other branch blocks in Core Audio."""
    trigger = _body(MAIN, "    func trigger(")
    mic_quiesce = trigger.index("mic?.quiesce()")
    system_quiesce = trigger.index("system?.quiesce()")
    writers_quiesce = trigger.index("for writer in writers { writer.shutdown() }")
    mic_stop = trigger.index("mic?.stop()")
    system_stop = trigger.index("system?.stop()")
    assert max(mic_quiesce, system_quiesce, writers_quiesce) < min(
        mic_stop, system_stop
    )
    assert "quiesce()" in _body(MIC, "    func stop() {")
    assert "quiesce()" in _body(SYSTEM, "    func stop() {")
    shutdown = _body(WRITER, "    func shutdown() {")
    assert "closed = true" in shutdown
    assert "queue.removeAll()" in shutdown
    assert "Darwin.shutdown(fd, SHUT_RDWR)" in shutdown


def test_mic_starts_before_the_system_tap() -> None:
    """AudioDeviceStart on the mic stalls for minutes when a process tap already
    exists in the same process (2026-09-26 bisect); the mic must start first in
    both the production path and the concurrent selftest."""
    main = (SOURCES / "main.swift").read_text()
    assert main.index("try micCapture.start()") < main.index(
        "try systemCapture.start()"
    )
    assert main.index("try mic.start()") < main.index("try sys.start()")
    # its frames are dropped until the mic writer exists, then attached
    assert "micWriterBox.attach(micWriter)" in main
