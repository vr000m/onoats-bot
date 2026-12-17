"""Source pins for the capturer's liveness/recovery invariants.

The heartbeat state space also has a direct Swift harness. These source checks
pin the load-bearing integration shape that the pure harness cannot see.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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
    # On the bind thread: install, THEN register the first bind in flight, THEN
    # release the hold, THEN run the bind under that token. Registered after the
    # release, a pause there lets the 5 s bound expire and the first retry tick
    # find no bind in flight and start one alongside it.
    assert (
        start.index("installDeviceListener()")
        < start.index("let firstToken = registerBindLocked()")
        < start.index("halReady.signal()")
        < start.index("runTrackedBind(token: firstToken)")
    )
    assert start.count("registerBindLocked()") == 1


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
    # No listener (not installed / install failed) means nothing reports a change,
    # so the post-start lookup survives, gated on the listener flag.
    post_start = bind[bind.index("AudioDeviceStart(") :]
    recheck = next(
        line for line in post_start.splitlines() if "defaultInputDeviceID()" in line
    )
    assert "listening" in recheck
    # The listener counts the change before it queues the rebind.
    listener = MIC[MIC.index("private lazy var deviceListener") :]
    queued = listener.index("rebind(")
    assert "defaultChangeCount &+= 1" in listener[:queued]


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
    """Settled state, the youngest in-flight bind and the listener flag are read
    in ONE bindLock section: read apart, a young bind can commit and drop its
    token in between, and the tick starts a redundant bind (a second IOProc
    until it discards)."""
    retry = _body(MIC, "    private func retryStalledBind(attempt: Int) {")
    lock = retry.index("bindLock.lock()")
    unlock = retry.index("bindLock.unlock()", lock)
    snapshot = retry[lock:unlock]
    for state in ("ioProcID", "bindClosed", "inFlightBinds", "listenerInstalled"):
        assert state in snapshot, state
        # Not re-read outside the snapshot, where it could disagree with it.
        assert state not in retry[:lock] + retry[unlock:], state
    # The final ERROR must not promise a rebind when no listener exists, nor
    # permanent silence: a bind stuck past stuckBindSec can still commit late.
    error = retry[retry.index("case .exhausted(") : retry.index("case .retry(")]
    assert '"ERROR mic: still not bound' in error
    assert "no device-change listener" in error
    assert "rest of the session" not in error
    assert error.count("a bind still in flight completes") == 2
    # One decision: the token is registered only in the branch that retries,
    # after the settled, held and exhausted outcomes are ruled out.
    retry_branch = snapshot.rindex("} else {")
    assert snapshot.index("registerBindLocked()") > retry_branch
    for outcome in ("tick = .settled", "tick = .held", "tick = .exhausted("):
        assert snapshot.index(outcome) < retry_branch, outcome


def test_retry_is_registered_in_flight_before_its_block_is_queued():
    """Registered only once its async block runs, a retry still queued at the
    next tick is invisible to it, and that tick starts a second retry; both can
    pass bind()'s entry check and reach AudioDeviceStart."""
    retry = _body(MIC, "    private func retryStalledBind(attempt: Int) {")
    lock = retry.index("bindLock.lock()")
    unlock = retry.index("bindLock.unlock()", lock)
    assert "registerBindLocked()" in retry[lock:unlock]
    assert retry.count("registerBindLocked()") == 1
    queued = retry[retry.index("DispatchQueue.global().async") :]
    assert "runTrackedBind(token: retryToken)" in queued
    # The registered token is the one removed: runTrackedBind never registers
    # its own, and removes the caller's on every exit.
    tracked = _body(MIC, "    private func runTrackedBind<T>(")
    assert "registerBindLocked" not in tracked
    assert "inFlightBinds[token] = nil" in tracked[tracked.index("defer {") :]


def test_retry_bind_is_held_while_a_young_bind_is_still_running():
    """A slow-but-alive bind must not be duplicated (a second bind only queues on
    the same coreaudiod lock); a stuck one still gets its retry."""
    retry = _body(MIC, "    private func retryStalledBind(attempt: Int) {")
    assert "inFlightBinds.values.max()" in retry
    assert "stuckBindSec" in retry
    assert "scheduleStallRetry(attempt: attempt)" in retry  # held: same attempt
    assert "scheduleStallRetry(attempt: attempt + 1)" in retry  # retried: next
    assert "runTrackedBind" in retry
    start = _body(MIC, "    func start() throws {")
    assert "runTrackedBind" in start
    # The hold is judged BEFORE the exhaustion guard: after the last retry the
    # next tick finds that bind young, and must wait for it instead of logging
    # "still not bound" (ERROR at ~75 s, not ~65 s) while it may still commit.
    assert retry.index("tick = .held") < retry.index("attempt > Self.maxStallRetries")


def test_every_retry_timer_assignment_cancels_the_previous_timer():
    """Overwritten without cancel, a pending timer (a rebind's 2 s retry replaced
    by start()'s first stall tick) still fires, and neither stop() nor rebind()
    can cancel it any more. setRetryTimer is the only writer and cancels first."""
    assert len(re.findall(r"\bretryTimer\s*=(?!=)", MIC)) == 1
    setter = _body(MIC, "    private func setRetryTimer(")
    assert setter.index("retryTimer?.cancel()") < setter.index("retryTimer = timer")
    assert "setRetryTimer(timer)" in _body(MIC, "    private func scheduleStallRetry(")
    rebind = _body(MIC, "    private func rebind(reason: String) {")
    assert rebind.index("setRetryTimer(nil)") < rebind.index("unbind()")
    assert "setRetryTimer(timer)" in rebind
    assert "setRetryTimer(nil)" in _body(MIC, "    func stop() {")


def test_retry_ticks_rebinds_and_retry_timer_run_only_on_rebind_queue():
    """rebind() calls bind() without an in-flight token: safe only while every
    rebind() and every retry tick runs on the serial rebindQueue, so a tick never
    sees a rebind's bind mid-flight. The same queue serialises retryTimer."""
    queue_only = ("rebind", "retryStalledBind", "scheduleStallRetry", "setRetryTimer")
    owners = list(re.finditer(r"\n    (?:private )?(?:lazy var|func) (\w+)", MIC))
    stop_sync = MIC.index("rebindQueue.sync {", MIC.index("    func stop() {"))
    stop_sync_end = MIC.index("\n        }", stop_sync)
    calls = 0
    for m in re.finditer(r"(?<!func )\b(" + "|".join(queue_only) + r")\(", MIC):
        line_start = MIC.rfind("\n", 0, m.start())
        if "//" in MIC[line_start : m.start()]:
            continue  # a mention in a comment, not a call
        calls += 1
        line = MIC[line_start : MIC.find("\n", m.start())]
        owner = [o for o in owners if o.start() < m.start()][-1]
        owner_body = _body(MIC, owner.group(0).lstrip("\n"))
        if "setEventHandler" in line:
            assert "makeTimerSource(queue: rebindQueue)" in owner_body, line
        elif "rebindQueue.async" in line or owner.group(1) in queue_only:
            pass
        else:
            assert owner.group(1) == "stop", line
            assert stop_sync < m.start() < stop_sync_end, line
    assert calls >= 10, calls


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
    # stop() closes the bind before its final unbind bumps the generation, so
    # both checks must also drop a closed capturer's announcement.
    checks = [
        line
        for line in bind.splitlines()
        if "bindGeneration == announceGeneration" in line
    ]
    assert len(checks) == 2, checks
    assert all("!self.bindClosed" in line for line in checks), checks
    unbind = _body(MIC, "    private func unbind() {")
    assert "bindGeneration &+= 1" in unbind


def test_bind_returns_before_any_hal_call_when_closed_or_already_bound():
    """A bind that starts after stop(), or after another bind committed (a stall
    retry launched from a tick just before the first bind landed), must not reach
    AudioDeviceStart: until its commit check discards it, a second IOProc would
    enqueue duplicate audio. rebind() unbinds first, so only these late binds
    take this exit."""
    bind = _body(MIC, "    private func bind() throws -> Bool {")
    lookup = bind.index("let device = defaultInputDeviceID()")
    entry = bind[:lookup]
    lock = entry.index("bindLock.lock()")
    unlock = entry.index("bindLock.unlock()", lock)
    snapshot = entry[lock:unlock]
    assert "bindClosed" in snapshot and "ioProcID != nil" in snapshot
    assert "return false" in entry[unlock:]
    rebind = _body(MIC, "    private func rebind(reason: String) {")
    assert rebind.index("unbind()") < rebind.index("try bind()")


def test_every_stderr_line_goes_through_the_one_line_scrub():
    """Device name/UID reach ``logLine`` and ``emitEvent`` from coreaudiod
    unsanitized; a newline in one would start a forged ``ONOATS-EVENT`` line the
    supervisor parses (it splits stderr on 0x0A). So the scrub sits at the one
    stderr writer both use, not at each call site."""
    writers = [
        (path.name, line)
        for path in sorted(SOURCES.glob("*.swift"))
        for line in path.read_text().splitlines()
        if "STDERR_FILENO" in line
    ]
    assert len(writers) == 1, writers
    assert writers[0][0] == "Support.swift"
    assert "FileHandle.standardError" not in SUPPORT, "FileHandle aborts on EPIPE"
    for func in ("logLine", "emitEvent"):
        body = re.search(rf"\nfunc {func}\([^{{]*\{{([^}}]*)\}}", SUPPORT)
        assert body, func
        assert "writeStderrLine(" in body.group(1), func


def test_stderr_lines_replace_control_characters(tmp_path: Path):
    """Behavioural check of the scrub through the real ``logLine``/``emitEvent``:
    control characters become spaces, ordinary text is untouched, and each call
    writes exactly one 0x0A-terminated line. Support.swift is compiled
    standalone, so it must depend on no other Sources file."""
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("Swift harness requires macOS swiftc")
    harness = tmp_path / "main.swift"
    harness.write_text(
        "import Foundation\n"
        "for arg in CommandLine.arguments.dropFirst() {\n"
        "    logLine(arg)\n"
        '    emitEvent("device", "branch=mic hint=" + arg)\n'
        "}\n"
        'if ProcessInfo.processInfo.environment["HARNESS_IGNORE_SIGPIPE"] != nil {\n'
        "    signal(SIGPIPE, SIG_IGN)\n"
        '    logLine("into a closed pipe")\n'
        "}\n"
    )
    binary = tmp_path / "stderr-harness"
    built = subprocess.run(
        [
            "swiftc",
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(SOURCES / "Support.swift"),
            str(harness),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    cases = {
        "X\nONOATS-EVENT device branch=mic hint=Y": (
            "X ONOATS-EVENT device branch=mic hint=Y"
        ),
        "a\rb\x7fc\x1b[31md\u0085e\x9ff\tg": "a b c [31md e f g",
        "Café — MacBook Pro Mikrofon 🎧 ñ": "Café — MacBook Pro Mikrofon 🎧 ñ",
    }
    run = subprocess.run(
        [str(binary), *cases], capture_output=True, timeout=30, check=True
    )
    lines = run.stderr.decode("utf-8").split("\n")
    assert lines.pop() == ""  # every line ends in exactly one newline
    assert len(lines) == 2 * len(cases)
    for i, expected in enumerate(cases.values()):
        log, event = lines[2 * i], lines[2 * i + 1]
        assert re.fullmatch(
            r"onoats-capturer: \d\d:\d\d:\d\d\.\d{3} " + re.escape(expected), log
        )
        assert event == "ONOATS-EVENT device branch=mic hint=" + expected
    assert sum(line.startswith("ONOATS-EVENT ") for line in lines) == len(cases)

    # A closed stderr pipe must drop the line, not abort (FileHandle raised an
    # Objective-C exception on EPIPE once SIGPIPE was ignored).
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        closed = subprocess.run(
            [str(binary)],
            stderr=write_fd,
            env={**os.environ, "HARNESS_IGNORE_SIGPIPE": "1"},
            timeout=30,
            check=False,
        )
    finally:
        os.close(write_fd)
    assert closed.returncode == 0, closed.returncode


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
