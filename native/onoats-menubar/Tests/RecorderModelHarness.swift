import AppKit
import CoreAudio
import Foundation
import ServiceManagement
import SwiftUI

private func testMenuBarStatus() throws {
    let scenarios: [(RecorderState, Bool, Bool, Bool, String, String)] = [
        (.stopped, false, false, false, "Idle", "no active recording"),
        (.stopped, true, true, true, "Idle", "no active recording"),
        (.starting, false, false, false, "Busy", "starting recording"),
        (.starting, false, false, true, "Busy", "recovering recording"),
        (.running(ours: true), false, false, false, "Recording", "recording"),
        (.running(ours: false), false, false, false, "Recording", "recording"),
        (.running(ours: true), false, true, false, "Warning", "recording with a warning"),
        (.running(ours: false), false, true, false, "Warning", "recording with a warning"),
        (.running(ours: false), true, true, false, "Busy", "stopping recording"),
        (.stopping, false, false, false, "Busy", "stopping recording"),
        (.failed(reason: "capture", detail: nil), false, true, false, "Failed", "recording failed"),
    ]
    for (state, stop, warning, recovery, glyph, label) in scenarios {
        let presentation = MenuBarStatus(
            state: state, stopRequested: stop, hasWarning: warning, isRecovering: recovery)
        try require(presentation.imageName == "OnoatsMenuBarTemplate\(glyph)",
                    "wrong glyph for \(state)")
        let image = presentation.image()
        try require(image.isTemplate && image.accessibilityDescription == "Onoats, \(label)",
                    "the native menu image does not describe \(label)")
    }
}

private func testLoginItemRegistration() throws {
    var status = SMAppService.Status.enabled
    var calls: [String] = []
    var reject = false
    var loseService = false
    let service = LoginItemManager.Service(
        status: { status },
        register: {
            calls.append("register")
            if reject { throw HarnessFailure(description: "register failed") }
            status = .requiresApproval
        },
        unregister: {
            calls.append("unregister")
            if loseService { status = .notFound }
            if reject { throw HarnessFailure(description: "unregister failed") }
            if !loseService { status = .notRegistered }
        })

    var result = LoginItemManager.sync(
        usesSystemRegistration: false, readLegacy: { .absent }, service: service)
    try require(result.isRegistered == true && calls.isEmpty, "an absent key must leave a login item alone")
    status = .notRegistered
    result = LoginItemManager.sync(
        usesSystemRegistration: true, readLegacy: { .value("true") }, service: service)
    try require(result.isRegistered == false && calls.isEmpty, "a later macOS change must survive launch")
    result = LoginItemManager.sync(
        usesSystemRegistration: false, readLegacy: { .malformed }, service: service)
    try require(result.warning != nil && calls.isEmpty, "malformed config must warn without a mutation")

    result = LoginItemManager.sync(
        usesSystemRegistration: false, readLegacy: { .value("true") }, service: service)
    try require(result.requiresApproval && result.isRegistered == true && calls == ["register"],
                "a pending approval must stay visible as a registered login item")
    result = LoginItemManager.setEnabled(true, service: service)
    try require(result.requiresApproval && calls == ["register"], "enabling a pending item must be idempotent")
    reject = true
    result = LoginItemManager.setEnabled(false, service: service)
    try require(result.isRegistered == true && result.warning != nil, "a rejected disable must still show enabled")
    loseService = true
    result = LoginItemManager.setEnabled(false, service: service)
    try require(result.isRegistered == nil && result.operationWarning != nil,
                "a lost service must not hide an unregister error")
    loseService = false
    reject = false
    status = .requiresApproval
    result = LoginItemManager.sync(
        usesSystemRegistration: false, readLegacy: { .value("false") }, service: service)
    try require(result.isRegistered == false && result.warning == nil, "legacy false must remove a pending item")
    reject = true
    result = LoginItemManager.setEnabled(true, service: service)
    try require(result.isRegistered == false && result.warning != nil, "a rejected enable must still show disabled")

    status = .enabled
    reject = false
    loseService = true
    result = LoginItemManager.setEnabled(false, service: service)
    try require(result.isRegistered == nil && result.warning != nil,
                "an unregister call must be confirmed by a known status")

    let unavailable = LoginItemManager.Service(
        status: { .notFound }, register: {}, unregister: { calls.append("unexpected unregister") })
    result = LoginItemManager.setEnabled(false, service: unavailable)
    try require(result.isRegistered == nil && result.warning != nil && calls.last != "unexpected unregister",
                "a failed initial lookup must not be treated as confirmed Off")
}

private final class LoginItemServiceProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var status: SMAppService.Status = .requiresApproval
    let unregisterStarted = DispatchSemaphore(value: 0)
    let finishUnregister = DispatchSemaphore(value: 0)

    func setStatus(_ value: SMAppService.Status) { lock.withLock { status = value } }

    func service() -> LoginItemManager.Service {
        LoginItemManager.Service(
            status: { self.lock.withLock { self.status } },
            register: {},
            unregister: {
                self.unregisterStarted.signal()
                guard self.finishUnregister.wait(timeout: .now() + 5) == .success else {
                    throw HarnessFailure(description: "unregister did not settle")
                }
                self.setStatus(.notRegistered)
            })
    }
}

/// Lines of text x height that is offered: a notice takes its own height and no more.
@MainActor
private func testNoticeTakesItsOwnHeight(_ root: URL) throws {
    func height(_ lines: Int, offered: CGFloat) -> CGFloat {
        var seen: CGFloat = -1
        let view = NSHostingView(rootView: CappedHeight(limit: 128) {
            ScrollView { Text(Array(repeating: "x", count: lines).joined(separator: "\n")).font(.caption) }
        }
        .background(GeometryReader { box in Color.clear.onAppear { seen = box.size.height } })
        .frame(width: 300, height: offered))
        view.frame = NSRect(x: 0, y: 0, width: 300, height: offered)
        let window = NSWindow(
            contentRect: NSRect(x: -3000, y: -3000, width: 300, height: offered),
            styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = view
        view.layoutSubtreeIfNeeded()
        _ = waitUntil(1) { seen >= 0 }
        return seen
    }
    for offered: CGFloat in [200, 500] {
        let one = height(1, offered: offered)
        try require(one > 5 && one < 25, "one line took \(one) points of \(offered)")
        let three = height(3, offered: offered)
        try require(three > 2 * one && three < 4 * one, "three lines took \(three) points")
        try require(height(40, offered: offered) == 128, "a long notice must stop at the limit")
    }
}

@MainActor
private func testLaunchStateRefreshAndQuit(_ root: URL) throws {
    NSApplication.shared.setActivationPolicy(.prohibited)
    let suite = "onoats.harness.login-items"
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    defer { defaults.removePersistentDomain(forName: suite) }
    let ownershipKey = "usesSystemLoginItemRegistration"
    let probe = LoginItemServiceProbe()
    defer { probe.finishUnregister.signal() }
    let launch = LaunchState(defaults: defaults, makeService: { probe.service() })
    try require(waitUntil(2) { launch.registration?.requiresApproval == true && !launch.loginItemBusy },
                "initial service approval state was not published")

    let model = makeModel(FakeSystemOps(), suite: "onoats.harness.login-items-panel",
                          directory: DirectoryChoice(root))
    defer { cleanupSuite("onoats.harness.login-items-panel") }
    let panel = NSHostingView(rootView: SettingsPanelView(
        model: model, launch: launch, appearance: .constant(.system), goBack: {}))
    let window = NSWindow(
        contentRect: NSRect(x: -2000, y: -2000, width: 360, height: 650),
        styleMask: .borderless, backing: .buffered, defer: false)
    window.contentView = panel
    panel.layoutSubtreeIfNeeded()
    try require(waitUntil(2) { !launch.loginItemBusy }, "the initial Settings refresh did not settle")
    probe.setStatus(.enabled)
    let otherWindow = NSWindow(
        contentRect: .zero, styleMask: .borderless, backing: .buffered, defer: false)
    NotificationCenter.default.post(name: NSWindow.didBecomeKeyNotification, object: otherWindow)
    try require(!waitUntil(0.1) { launch.registration?.status == .enabled },
                "an unrelated window must not refresh Settings")
    NotificationCenter.default.post(name: NSWindow.didBecomeKeyNotification, object: window)
    try require(waitUntil(2) { launch.registration?.status == .enabled && !launch.loginItemBusy },
                "a retained Settings view did not pick up macOS approval")

    launch.setOpenAtLogin(false)
    try require(waitUntil(2) { probe.unregisterStarted.wait(timeout: .now()) == .success },
                "the login-item change did not start")
    var quitCount = 0
    var savedBeforeQuit = false
    launch.quitWhenReady {
        quitCount += 1
        savedBeforeQuit = defaults.bool(forKey: ownershipKey)
    }
    launch.quitWhenReady { quitCount += 1 }
    try require(launch.isQuitPending && quitCount == 0 && !defaults.bool(forKey: ownershipKey),
                "Quit must wait for the result of a login-item change")
    launch.cancelQuit()
    try require(!launch.isQuitPending, "a wait that was given up kept Start and Quit disabled")
    launch.quitWhenReady {
        quitCount += 1
        savedBeforeQuit = defaults.bool(forKey: ownershipKey)
    }
    probe.finishUnregister.signal()
    try require(waitUntil(2) { quitCount == 1 }, "Quit was not delivered after the login-item change")
    try require(savedBeforeQuit && !launch.isQuitPending && launch.registration?.isRegistered == false,
                "the confirmed change and ownership handoff must be published before Quit")
}

private struct HarnessFailure: Error, CustomStringConvertible {
    let description: String
}

private func require(_ condition: @autoclosure () -> Bool, _ message: String) throws {
    if !condition() { throw HarnessFailure(description: message) }
}

private final class FakePoll: PollHandle {
    private(set) var cancelled = false
    func cancel() { cancelled = true }
}

private final class FakeProcess: ProcessHandle {
    let pid: Int32
    var isRunning = true
    var terminationStatus: Int32 = 0
    private(set) var terminateCount = 0

    init(pid: Int32) { self.pid = pid }
    func terminate() { terminateCount += 1 }
}

private struct FakeSpawnError: Error {}

private func checkResult(_ output: String, status: Int32 = 0) -> SessionResult {
    SessionResult(
        status: status, outputTail: Data("a warning\n".utf8), outputTruncated: false,
        wasSignaled: false, timedOut: false, standardOutput: Data(output.utf8))
}

private func modelJSON(cached: Bool) -> String {
    #"{"schema": 1, "service": "whisper", "repo_id": "mlx-community/x", "cached": \#(cached)}"# + "\n"
}

@MainActor
private final class FakeSystemOps: SystemOps {
    var nowValue = Date(timeIntervalSince1970: 1_700_000_000)
    var files: [String: Data] = [:]
    var nonRegularFiles: Set<String> = []
    var alive: Set<Int32> = []
    var commands: [Int32: String] = [:]
    var executable = true
    /// What the app's own runtime folder holds, and the arguments of the last read.
    var runtime = RuntimeStatus.notInstalled
    var runtimeArguments: [String] = []
    /// What `onoats` answers to a check, by its arguments. A held check answers when the
    /// test says so (`answerCheck`).
    var checkAnswers: ([String]) -> SessionResult = { arguments in
        checkResult(arguments == ["--version"] ? "onoats 1.9.0\n" : modelJSON(cached: true))
    }
    /// The installer's folder: one that does not exist, unless a test sets its own.
    var runtimeStore = RuntimeStore(
        root: URL(fileURLWithPath: "/nonexistent/onoats-runtime"),
        bundle: RuntimeBundle(
            uv: URL(fileURLWithPath: "/nonexistent/uv"), resources: URL(fileURLWithPath: "/nonexistent")),
        ops: NativeRuntimeOps(), log: { _ in }) {
        didSet { usesRuntimeStore = true }
    }
    private(set) var usesRuntimeStore = false
    var runtimeRunner = BackgroundRunner.inline
    var holdChecks = false
    private(set) var checks: [[String]] = []
    private(set) var heldChecks: [(arguments: [String], completion: SttCommands.Completion)] = []
    func runCheck(
        _ arguments: [String], timeout: TimeInterval, through commands: () -> SttCommands,
        completion: @escaping SttCommands.Completion
    ) {
        checks.append(arguments)
        if holdChecks {
            heldChecks.append((arguments, completion))
        } else {
            completion(.success(checkAnswers(arguments)))
        }
    }
    func answerCheck(_ index: Int = 0, _ result: Result<SessionResult, Error>? = nil) {
        let held = heldChecks.remove(at: index)
        held.completion(result ?? .success(checkAnswers(held.arguments)))
    }
    var nextPid: Int32 = 900
    var requests: [ProcessRequest] = []
    var processes: [FakeProcess] = []
    var exits: [ObjectIdentifier: @MainActor (ProcessHandle) -> Void] = [:]
    var scheduledIntervals: [TimeInterval] = []
    var failSpawn = false
    /// Counts production PID-record reads, which go through the bounded
    /// `readData(at:maxBytes:)` (RecorderRecordReader.pid). SystemOps has no
    /// unbounded read requirement, so the fake defines none either.
    var pidReadCount = 0
    var processAliveCount = 0
    var commandLineCount = 0
    /// PIDs whose identity probe times out (`.unknown`) instead of answering.
    var unknownCommands: Set<Int32> = []
    var telemetryReadCount = 0
    var boundedReadLimits: [Int] = []
    var opened: [URL] = []
    var deleted: [URL] = []
    var tailReadLimits: [Int] = []
    var failReservation = false
    var applicationTerminations = 0
    var pollActions: [@MainActor () -> Void] = []
    var oneShotActions: [(TimeInterval, FakePoll, @MainActor () -> Void)] = []
    /// A thread-safe reader for the 1 s poll in place of `storageReader`, set
    /// only together with its runner (`readOffMain`).
    private(set) var background: RefreshReader?
    var backgroundReader: RefreshReader { background ?? storageReader }
    /// The poll's reads of this fake's own storage. Uncounted (they stand for
    /// off-main reads) and main-actor bound, so only an inline runner may run them.
    private var storageReader: RefreshReader {
        RefreshReader(
            readData: { [unowned self] url, maxBytes in
                MainActor.assumeIsolated {
                    files[url.path].flatMap { $0.count <= maxBytes ? $0 : nil }
                }
            },
            processIsAlive: { [unowned self] pid in
                MainActor.assumeIsolated { alive.contains(pid) }
            },
            commandLine: { [unowned self] pid in
                MainActor.assumeIsolated {
                    unknownCommands.contains(pid)
                        ? .unknown : commands[pid].map(CommandLineProbe.command) ?? .absent
                }
            },
            runtimeStatus: { [unowned self] _, _ in MainActor.assumeIsolated { runtime } })
    }
    /// Where the poll's reads run: inline by default (its result still hops),
    /// `.concurrent` for a reader that blocks, or stepped by hand.
    private(set) var runOffMain = BackgroundRunner.inline
    var backgroundRunner: BackgroundRunner { runOffMain }
    /// `storageReader` traps off the main actor, so another runner always
    /// comes with a thread-safe reader.
    func readOffMain(_ reader: RefreshReader, on runner: BackgroundRunner) {
        (background, runOffMain) = (reader, runner)
    }
    /// For a test that polls nothing, so that Quit's signals do not hold the main actor.
    func signalOffMain() { runOffMain = .concurrent }
    func readInline() { (background, runOffMain) = (nil, .inline) }
    /// Main-actor calls that can block on the disk or the process table, and
    /// how many had been made at each spawn: a Start's launch step makes none
    /// between its final mic read and the spawn but the run-log reservation.
    var blockingCalls = 0
    var reservations = 0
    var blockingCallsAtSpawn: [Int] = []
    /// The real main queue unless a test delivers main-actor work by hand.
    var hop = MainActorHop.mainQueue
    var mainActorHop: MainActorHop { hop }
    var refusesExit = false
    func terminateApplication() -> Bool {
        applicationTerminations += 1
        return !refusesExit
    }

    func spawn(
        _ request: ProcessRequest,
        onExit: @escaping @MainActor (ProcessHandle) -> Void
    ) throws -> ProcessHandle {
        if failSpawn { throw FakeSpawnError() }
        blockingCallsAtSpawn.append(blockingCalls)
        requests.append(request)
        if let log = request.appendOutputTo, files[log.path] == nil {
            files[log.path] = Data()
        }
        let process = FakeProcess(pid: nextPid)
        nextPid += 1
        processes.append(process)
        exits[ObjectIdentifier(process)] = onExit
        return process
    }

    func finish(_ process: FakeProcess, status: Int32) {
        process.isRunning = false
        process.terminationStatus = status
        exits.removeValue(forKey: ObjectIdentifier(process))?(process)
    }

    func processIsAlive(_ pid: Int32) -> Bool {
        processAliveCount += 1
        blockingCalls += 1
        return alive.contains(pid)
    }
    func commandLine(_ pid: Int32) -> CommandLineProbe {
        commandLineCount += 1
        blockingCalls += 1
        if unknownCommands.contains(pid) { return .unknown }
        return commands[pid].map(CommandLineProbe.command) ?? .absent
    }
    func runtimeStatus(appVersion: String, service: String) -> RuntimeStatus {
        blockingCalls += 1
        runtimeArguments = [appVersion, service]
        if usesRuntimeStore { return runtimeStore.status(appVersion: appVersion, service: service) }
        return runtime
    }
    func readData(at url: URL, maxBytes: Int) -> Data? {
        blockingCalls += 1
        boundedReadLimits.append(maxBytes)
        if url.lastPathComponent == UiTelemetryContract.fileName { telemetryReadCount += 1 }
        if url.lastPathComponent == "onoats.pid" { pidReadCount += 1 }
        guard let data = files[url.path], data.count <= maxBytes else { return nil }
        return data
    }
    /// Test-only inspector of fake storage; not a SystemOps read and never
    /// counted as one.
    func storedText(at url: URL) -> String? {
        files[url.path].flatMap { String(data: $0, encoding: .utf8) }
    }
    func write(_ data: Data, to url: URL) throws { files[url.path] = data }
    func deleteRegularFile(at url: URL) throws {
        guard isRegularFile(at: url) else { throw FakeSpawnError() }
        deleted.append(url)
        files[url.path] = nil
    }
    func reserveFile(at url: URL) throws -> Bool {
        blockingCalls += 1
        reservations += 1
        if failReservation { throw FakeSpawnError() }
        guard files[url.path] == nil else { return false }
        files[url.path] = Data()
        return true
    }
    func fileExists(at url: URL) -> Bool {
        blockingCalls += 1
        return files[url.path] != nil
    }
    func isRegularFile(at url: URL) -> Bool {
        blockingCalls += 1
        return files[url.path] != nil && !nonRegularFiles.contains(url.path)
    }
    func contentsOfDirectory(at url: URL) -> [URL] {
        blockingCalls += 1
        return files.keys.compactMap { path in
            let candidate = URL(fileURLWithPath: path)
            return candidate.deletingLastPathComponent().path == url.path ? candidate : nil
        }
    }
    func readTail(at url: URL, maxBytes: Int) -> String? {
        blockingCalls += 1
        tailReadLimits.append(maxBytes)
        guard let data = files[url.path] else { return nil }
        return String(decoding: data.suffix(maxBytes), as: UTF8.self)
    }
    func open(_ url: URL) { opened.append(url) }
    func isExecutable(at url: URL) -> Bool { executable }
    func now() -> Date { nowValue }
    func schedule(
        every interval: TimeInterval, _ action: @escaping @MainActor () -> Void
    ) -> PollHandle {
        scheduledIntervals.append(interval)
        pollActions.append(action)
        return FakePoll()
    }
    func schedule(
        after interval: TimeInterval, _ action: @escaping @MainActor () -> Void
    ) -> PollHandle {
        let poll = FakePoll()
        oneShotActions.append((interval, poll, action))
        return poll
    }
    func fireNextOneShot() throws {
        guard !oneShotActions.isEmpty else {
            throw HarnessFailure(description: "no one-shot action was scheduled")
        }
        let (delay, poll, action) = oneShotActions.removeFirst()
        nowValue = nowValue.addingTimeInterval(delay)
        if !poll.cancelled { action() }
    }

    func put(_ text: String, _ path: URL) { files[path.path] = Data(text.utf8) }
    func putJSON(_ object: [String: Any], _ path: URL) throws {
        files[path.path] = try JSONSerialization.data(withJSONObject: object)
    }
}

private extension BackgroundRunner {
    static let inline = BackgroundRunner { $0() }
}

private func active(_ directory: URL, _ name: String) -> URL {
    directory.appendingPathComponent(".active/\(name)")
}

@MainActor
private func putPid(
    _ ops: FakeSystemOps, directory: URL, pid: Int32, epoch: Double,
    command: String = "onoats bot"
) {
    ops.put("\(pid)\nonoats-bot\n\(command)\n\(epoch)\n", active(directory, "onoats.pid"))
    ops.alive.insert(pid)
    ops.commands[pid] = command
}

@MainActor
private func removePid(_ ops: FakeSystemOps, directory: URL, pid: Int32) {
    ops.files[active(directory, "onoats.pid").path] = nil
    ops.alive.remove(pid)
}

private func status(
    pid: Int32, epoch: Double, warning: String? = nil, running: Bool = true,
    stamps: Bool = false, extra: [String: Any] = [:]
) -> [String: Any] {
    var record: [String: Any] = [
        "schema": 2,
        "pid": pid,
        "start_time": epoch,
        "audio_source": "socket",
        "stt_label": running ? "websocket" : "",
        "running": running,
        "last_rotation_time": NSNull(),
        "last_error": NSNull(),
        "exit_reason": NSNull(),
        "supervisor_rc": NSNull(),
        "warning": warning ?? NSNull(),
        "mic_device": NSNull(),
        "system_device": NSNull(),
    ]
    // Additive Python-side fields: a record that carries them must decode the
    // same, and a record without them (every other case) must still decode.
    if stamps {
        record["warning_at"] = ["system": epoch]
        record["stopped_at"] = epoch
    }
    record.merge(extra) { _, new in new }
    return record
}

private func stoppedStatus(
    pid: Int32, epoch: Double, reason: String, detail: String = "capturer exited"
) -> [String: Any] {
    var record = status(pid: pid, epoch: epoch, running: false)
    record["exit_reason"] = reason
    record["last_error"] = detail
    record["supervisor_rc"] = 1
    return record
}

private func telemetry(pid: Int32, epoch: Double, now: Double) -> [String: Any] {
    [
        "schema": 2,
        "transcript_run_id": "0123456789abcdef0123456789abcdef",
        "pid": pid,
        "start_epoch": epoch,
        "updated_at": now,
        "audio": [
            "me": ["level": 0.25, "observed_at": now],
            "them": ["level": 0.75, "observed_at": now],
        ],
        "stt": [
            "me": ["state": "ready", "detail": NSNull()],
            "them": ["state": "ready", "detail": NSNull()],
            "aggregate": "ready",
        ],
        "transcript": ["text": "private preview", "source": "them"],
        "locked_category": "seminars",
    ]
}

private final class DirectoryChoice {
    var url: URL
    init(_ url: URL) { self.url = url }
}

@MainActor
private func makeModel(
    _ ops: FakeSystemOps, suite: String, directory: DirectoryChoice
) -> RecorderModel {
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    defaults.set("/fake/onoats", forKey: "cliPath")
    return RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory.url }, appVersion: "1.9.0", startPolling: false)
}

@MainActor
private func cleanupSuite(_ suite: String) {
    UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite)
}

@MainActor
private func testUpdateCandidateLifetimes() throws {
    let updates = UpdateModel()
    try require(!updates.mayInstallOnExit, "a fresh updater must allow ordinary Quit")
    updates.beginDownload("first")
    updates.endDownload("other")
    try require(updates.mayInstallOnExit, "an unrelated failure cleared the download guard")
    updates.endDownload("first")
    try require(!updates.mayInstallOnExit, "a cancelled pre-extraction download stayed guarded")

    updates.beginDownload("prepared")
    updates.beginExtraction("prepared")
    updates.endDownload("prepared")
    updates.cycleFinished()
    try require(updates.mayInstallOnExit, "extraction left a candidate eligible to install on exit")
    updates.beginDownload("later")
    updates.endDownload("later")
    updates.confirmDiscard("later")
    try require(updates.mayInstallOnExit, "another download retired an already prepared update")
    updates.confirmDiscard("prepared")
    try require(!updates.mayInstallOnExit, "confirmed discard left a retired candidate guarded")

    updates.resumeInstallation("resumed")
    updates.cycleFinished()
    updates.finishUpdateCycle(.finished)
    try require(updates.mayInstallOnExit, "a resumed install was unguarded after cycle completion")
    updates.requestDiscard("resumed")
    updates.cycleFinished()
    try require(updates.mayInstallOnExit, "closing the UI confirmed a skip before Sparkle finished")
    updates.finishUpdateCycle(.interrupted)
    updates.finishUpdateCycle(.finished)
    try require(updates.mayInstallOnExit, "an unrelated cycle cleared an interrupted skip")

    updates.requestDiscard("resumed")
    updates.finishUpdateCycle(.finished)
    try require(updates.mayInstallOnExit, "a cycle end confirmed a one-way installer cancellation")
    updates.confirmDiscard("resumed")

    updates.beginExtraction("bad-archive")
    updates.cycleFinished()
    try require(updates.mayInstallOnExit, "closing the UI cleared a candidate during extraction")
    updates.finishUpdateCycle(.rejectedArchive)
    try require(!updates.mayInstallOnExit, "a rejected archive left Quit guarded")

    updates.resumeInstallation("waiting")
    updates.beginExtraction("other-archive")
    updates.finishUpdateCycle(.rejectedArchive)
    try require(updates.mayInstallOnExit, "an archive failure retired another prepared update")
    updates.confirmDiscard("waiting")
    try require(!updates.mayInstallOnExit, "a rejected archive survived after the other update retired")

    updates.beginExtraction("cancelled-launch")
    updates.installerStarted("unrelated-build")
    updates.finishUpdateCycle(.installerDidNotLaunch)
    try require(!updates.mayInstallOnExit, "authorization cancellation left an unlaunched installer guarded")

    updates.beginExtraction("launched")
    updates.installerStarted("launched")
    updates.finishUpdateCycle(.installerDidNotLaunch)
    try require(updates.mayInstallOnExit, "an uncertain failure cleared a launched installer")
    updates.confirmDiscard("launched")

    var resumed = false
    updates.postponeRelaunch("skipped-with-continuation") { resumed = true }
    updates.requestDiscard("skipped-with-continuation")
    updates.finishUpdateCycle(.finished)
    updates.continueRelaunch()
    try require(!resumed && updates.mayInstallOnExit,
                "a skip must abandon the continuation but keep Quit guarded")
}

@MainActor
private func testUpdateNoticeAndPreferenceBridge() throws {
    let updates = UpdateModel()
    var checks = 0
    var preferences: [Bool] = []
    let configure: (String?) -> Void = { moveNotice in
        updates.configure(
            configured: true, moveNotice: moveNotice, duplicateNotice: nil,
            check: { checks += 1 }, setAutomatic: { preferences.append($0) })
    }
    configure(nil)
    let date = Date(timeIntervalSince1970: 1_700_000_000)
    updates.updatePreferences(automatic: false, lastCheck: date, canCheck: true)
    try require(!updates.automaticChecks && updates.lastCheck == date,
                "the settings model discarded the adapter's persisted choice or last check")
    updates.setAutomaticChecks(true)
    try require(preferences == [true], "the user's setting did not reach its persistence owner")
    updates.offer("2.0.0")
    try require(checks == 0 && updates.offeredVersion == "2.0.0", "the notice opened the updater by itself")
    updates.checkForUpdates()
    try require(checks == 1, "a notice could not bring the updater forward")
    configure("Move to Applications")
    updates.updatePreferences(automatic: true, lastCheck: date, canCheck: true)
    updates.checkForUpdates()
    updates.setAutomaticChecks(false)
    try require(checks == 1 && preferences == [true] && !updates.canCheck,
                "the move notice allowed access to updater controls")
}

private func instanceLock(_ directory: URL) -> URL {
    active(directory, "onoats.lock")
}

private func contenderCanLock(_ directory: URL) throws -> Bool {
    let fd = open(instanceLock(directory).path, O_RDWR | O_NOFOLLOW)
    try require(fd >= 0, "could not open the public recorder lock")
    defer { close(fd) }
    if flock(fd, LOCK_EX | LOCK_NB) == 0 { return true }
    let error = errno
    try require(error == EWOULDBLOCK, "unexpected contender flock error \(error)")
    return false
}

private func testUpdateLockResolvesAliasesAndRejectsReplacedPublicInode(_ root: URL) throws {
    let directory = root.appendingPathComponent("update-lock-identity")
    let alias = root.appendingPathComponent("update-lock-alias")
    let fm = FileManager.default
    try fm.createDirectory(at: directory, withIntermediateDirectories: true)
    try fm.createSymbolicLink(at: alias, withDestinationURL: directory)
    let lock = instanceLock(directory)
    let reservation = RecorderRestartLocks()
    defer { reservation.release() }
    let blocker = reservation.acquire([directory, alias, directory], legacyBlocker: { _ in nil })
    try require(blocker == nil, "aliases contended with the reservation itself: \(blocker ?? "")")
    let unlocked = try contenderCanLock(directory)
    try require(!unlocked, "reservation did not use the recorder's public inode")
    let replaced = lock.deletingLastPathComponent().appendingPathComponent("old.lock")
    try fm.moveItem(at: lock, to: replaced)
    try fm.createSymbolicLink(at: lock, withDestinationURL: replaced)
    try require(
        reservation.revalidate([alias], legacyBlocker: { _ in nil }) != nil,
        "a symlink to the formerly public inode passed revalidation")
    let next = RecorderRestartLocks()
    defer { next.release() }
    try require(next.acquire([directory], legacyBlocker: { _ in nil }) != nil,
                "a fresh reservation opened a symlink lock leaf")
}

private func testUpdateLockRefusesUnavailableRootAndLinkedActiveDirectory(_ root: URL) throws {
    let directory = root.appendingPathComponent("update-lock-unavailable")
    let target = root.appendingPathComponent("update-lock-link-target")
    let fm = FileManager.default
    let unavailable = RecorderRestartLocks()
    defer { unavailable.release() }
    try require(unavailable.acquire([directory], legacyBlocker: { _ in nil }) != nil
                    && !fm.fileExists(atPath: directory.path),
                "an unavailable data root was created during Quit")

    try fm.createDirectory(at: directory, withIntermediateDirectories: true)
    try fm.createDirectory(at: target, withIntermediateDirectories: true)
    try fm.createSymbolicLink(
        at: instanceLock(directory).deletingLastPathComponent(), withDestinationURL: target)
    let linked = RecorderRestartLocks()
    defer { linked.release() }
    try require(linked.acquire([directory], legacyBlocker: { _ in nil }) != nil,
                "a fresh reservation followed a symlink lock directory")
    let targetEntries = try fm.contentsOfDirectory(atPath: target.path)
    try require(targetEntries.isEmpty, "lock acquisition wrote into the symlink target")
}

@MainActor
private func testUpdateRestartWaitsForPrePIDRecorderAndReleasesAfterQuitTimeout(_ root: URL) throws {
    let suite = "onoats.harness.update-restart"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let directory = DirectoryChoice(root.appendingPathComponent(suite))
    try FileManager.default.createDirectory(
        at: instanceLock(directory.url).deletingLastPathComponent(), withIntermediateDirectories: true)
    let guardProcess = Process()
    let ready = Pipe()
    let lifetime = Pipe()
    guardProcess.executableURL = URL(fileURLWithPath: CommandLine.arguments[0])
    guardProcess.arguments = ["--hold-recorder-lock", instanceLock(directory.url).path]
    guardProcess.standardInput = lifetime
    guardProcess.standardOutput = ready
    try guardProcess.run()
    defer {
        try? lifetime.fileHandleForWriting.close()
        guardProcess.waitUntilExit()
    }
    try require(ready.fileHandleForReading.readData(ofLength: 1) == Data([1]), "lock holder failed")
    try require(!FileManager.default.fileExists(atPath: active(directory.url, "onoats.pid").path),
                "the contender must exercise the pre-publication window")
    let model = makeModel(ops, suite: suite, directory: directory)
    model.updates.beginDownload("prepared")
    model.updates.beginExtraction("prepared")
    var continuationCalls = 0
    model.updates.postponeRelaunch("prepared") { continuationCalls += 1 }
    model.retryUpdateRestart()
    pumpMain { model.updateRestartBlocker != nil && model.spawnAdmission.openGeneration != nil }
    try require(continuationCalls == 0 && model.updateRestartBlocker != nil,
                "the terminal recorder's lock did not block the continuation")
    var replies: [Bool] = []
    let allowedImmediately = model.mayTerminate { replies.append($0) }
    try require(!allowedImmediately, "an AppKit Quit bypassed the pre-PID recorder")
    pumpMain { !replies.isEmpty }
    try require(replies == [false], "AppKit Quit did not decline while the recorder held the lock")
    model.quitApp()
    pumpMain { !model.isQuitting && model.updateRestartBlocker != nil }
    try require(!model.isQuitting && ops.applicationTerminations == 0 && guardProcess.isRunning,
                "Settings Quit exited or stopped the pre-PID recorder")
    try lifetime.fileHandleForWriting.close()
    guardProcess.waitUntilExit()
    try require(guardProcess.terminationStatus == 0, "lock holder exited unexpectedly")

    model.retryUpdateRestart()
    pumpMain { continuationCalls > 0 }
    try require(continuationCalls == 1, "the eligible retry did not run exactly once")
    try require(model.startRefusal == .updating, "Start was not blocked with the updater refusal")
    let lockFreeDuringUpdate = try contenderCanLock(directory.url)
    try require(!lockFreeDuringUpdate, "the reservation did not hold the public recorder lock")
    let replyCount = replies.count
    var finishQuit: (@MainActor () -> Void)?
    try require(!model.mayTerminate(quit: { finishQuit = $0 }) { replies.append($0) },
                "AppKit Quit did not wait for its preparation callback")
    pumpMain { finishQuit != nil }
    try require(finishQuit != nil, "reserved Quit never reached preparation")
    ops.nowValue += 16
    for action in ops.pollActions { action() }
    for (interval, poll, action) in ops.oneShotActions where interval >= 15 && !poll.cancelled { action() }
    try require(Array(replies.dropFirst(replyCount)) == [false], "Quit timeout did not decline once")
    try require(model.spawnAdmission.openGeneration != nil && model.updates.mayInstallOnExit,
                "Quit timeout did not reopen admission and retain the prepared candidate")
    let lockFreeAfterTimeout = try contenderCanLock(directory.url)
    try require(lockFreeAfterTimeout, "Quit timeout leaked the recorder lock")
    finishQuit?()
    try require(Array(replies.dropFirst(replyCount)) == [false], "stale Quit finished after timeout")

    ops.refusesExit = true
    model.quitApp()
    pumpMain { ops.applicationTerminations == 1 && model.spawnAdmission.openGeneration != nil }
    try require(ops.applicationTerminations == 1 && !model.isQuitting && model.updates.mayInstallOnExit,
                "a declined Settings Quit did not leave the app open with its candidate pending")
    let lockFreeAfterDecline = try contenderCanLock(directory.url)
    try require(lockFreeAfterDecline, "a declined Settings Quit leaked its recorder lock")

    var retryFinished = false
    let allowedOnRetry = model.mayTerminate { allowed in
        retryFinished = allowed
    }
    pumpMain { retryFinished || allowedOnRetry }
    try require(retryFinished || allowedOnRetry, "an eligible AppKit retry did not finish")
    let lockFreeAtExit = try contenderCanLock(directory.url)
    try require(continuationCalls == 1 && !lockFreeAtExit,
                "retry repeated the continuation or dropped the recorder lock before exit")
}

@MainActor
private func testUpdateLockCheckStaysSingleFlightPastTimeout(_ root: URL) throws {
    for revalidating in [false, true] {
        let suite = "onoats.harness.stalled-update-lock.\(revalidating)"
        defer { cleanupSuite(suite) }
        let directory = DirectoryChoice(root.appendingPathComponent(suite))
        try FileManager.default.createDirectory(at: directory.url, withIntermediateDirectories: true)
        let ops = FakeSystemOps()
        let background = ManualSerialRunner()
        let main = ManualMainHop()
        ops.hop = main.hop
        ops.readOffMain(RefreshReader(
            readData: { _, _ in nil }, processIsAlive: { _ in false }, commandLine: { _ in .absent },
            runtimeStatus: { _, _ in .notInstalled }), on: background.background)
        let model = makeModel(ops, suite: suite, directory: directory)
        main.deliverNext()  // the launch cleanup

        var continuations = 0
        model.updates.postponeRelaunch("prepared") { continuations += 1 }
        for _ in 0..<3 { model.retryUpdateRestart() }
        try require(background.count == 1, "relaunch ticks queued another acquisition")
        if revalidating {
            background.runNext()
            main.deliverNext()
            try require(continuations == 1, "setup: acquisition did not continue the relaunch")
        }

        var replies: [Bool] = []
        var abandoned = 0
        try require(!model.mayTerminate(giveUp: { abandoned += 1 }) { replies.append($0) },
                    "Quit did not wait for the lock check")
        try require(background.count == 1 && model.spawnAdmission.openGeneration == nil,
                    "Quit did not share the in-flight acquisition or enqueue exactly one revalidation")
        if revalidating {
            // Deliver a successful but stale revalidation after the Quit deadline.
            background.runNext()
            let locked = try !contenderCanLock(directory.url)
            try require(locked && main.count == 1, "setup: revalidation did not hold the recorder lock")
        }
        let deadlines = ops.oneShotActions.filter { $0.0 == 15 && !$0.1.cancelled }
        try require(deadlines.count == 1, "setup: no unique Quit deadline")
        deadlines[0].2()
        try require(replies == [false] && abandoned == 1 && model.updates.mayInstallOnExit
                    && model.spawnAdmission.openGeneration != nil,
                    "timeout did not decline Quit, retain the update and reopen admission")
        if revalidating {
            let lockFree = try contenderCanLock(directory.url)
            try require(lockFree, "timeout did not release the recorder lock")
        }

        for _ in 0..<3 { model.retryUpdateRestart() }
        model.quitApp()
        try require(background.count == (revalidating ? 0 : 1) && ops.applicationTerminations == 0
                    && model.spawnAdmission.openGeneration != nil,
                    "a timed-out check allowed another worker or Quit before it posted back")
        if !revalidating {
            background.runNext()
            model.retryUpdateRestart()
            try require(background.count == 0 && main.count == 1,
                        "a check waiting for main-actor delivery allowed another worker")
        }
        main.deliverNext()
        if revalidating {
            let lockFree = try contenderCanLock(directory.url)
            try require(lockFree, "a stale revalidation reacquired its reservation")
        } else {
            try require(!FileManager.default.fileExists(atPath: instanceLock(directory.url).path),
                        "a retired acquisition created a recorder lock")
        }
        try require(replies == [false] && continuations == (revalidating ? 1 : 0)
                    && ops.applicationTerminations == 0 && model.spawnAdmission.openGeneration != nil,
                    "a stale result changed the retired Quit")

        if !revalidating {
            for _ in 0..<3 { model.retryUpdateRestart() }
            try require(background.count == 1, "the next eligible tick did not submit exactly one worker")
            background.runNext()
            main.deliverNext()
        }
        model.quitApp()
        try require(background.count == 1, "the eligible Quit did not run a check")
        background.runNext()
        main.deliverNext()
        if revalidating {
            try require(background.count == 1, "Quit did not revalidate its fresh reservation")
            background.runNext()
            main.deliverNext()
        }
        let lockedAtExit = try !contenderCanLock(directory.url)
        try require(continuations == 1 && ops.applicationTerminations == 1 && lockedAtExit,
                    "the eligible retry repeated the continuation or exited without its recorder lock")
    }
}

@MainActor
private func testUpdateLockCanRecoverAfterFolderChange(_ root: URL) throws {
    let suite = "onoats.harness.update-lock-changed-folder"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let background = ManualSerialRunner()
    let main = ManualMainHop()
    ops.hop = main.hop
    ops.readOffMain(RefreshReader(
        readData: { _, _ in nil }, processIsAlive: { _ in false }, commandLine: { _ in .absent },
        runtimeStatus: { _, _ in .notInstalled }), on: background.background)
    let original = root.appendingPathComponent("stalled-update-folder")
    let replacement = root.appendingPathComponent("working-update-folder")
    for folder in [original, replacement] {
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    }
    let directory = DirectoryChoice(original)
    let model = makeModel(ops, suite: suite, directory: directory)
    main.deliverNext()  // launch cleanup
    var continuations = 0
    model.updates.postponeRelaunch("prepared") { continuations += 1 }
    try require(background.count == 1, "setup: missing initial acquisition")
    ops.oneShotActions.last { $0.0 == 15 && !$0.1.cancelled }?.2()
    try require(model.spawnAdmission.openGeneration != nil, "timeout kept admission closed")

    directory.url = replacement
    model.refresh()
    for _ in 0..<3 { model.retryUpdateRestart() }
    try require(background.count == 2, "the changed folder did not get exactly one new worker")
    background.run(at: 1)
    main.deliverNext()
    try require(continuations == 1, "the healthy folder did not continue the install")
    var replies: [Bool] = []
    try require(!model.mayTerminate { replies.append($0) }, "Quit skipped revalidation")
    try require(background.count == 2, "the healthy folder did not get a revalidation")

    background.runNext()
    main.deliverNext()
    try require(replies.isEmpty && continuations == 1 && model.isQuitting,
                "the retired acquisition answered or abandoned the new Quit")
    background.runNext()
    main.deliverNext()
    let lockIsFree = try contenderCanLock(replacement)
    try require(replies == [true] && !lockIsFree, "Quit finished without holding the replacement lock")
}

@MainActor
private func testPreparedUpdateCanQuitBeforeFirstRecording() throws {
    let files = FileManager.default
    let folder = URL(fileURLWithPath: NSHomeDirectory() + "/.local/share/onoats")
    try require(!files.fileExists(atPath: folder.path),
                "setup: the harness home already has a recorder folder")
    let suite = "onoats.harness.update-fresh-default"
    defer { cleanupSuite(suite) }

    // A hand-set value can name the same missing path without being implicit.
    let config = ConfigStore.configURL
    try require(!files.fileExists(atPath: config.path), "setup: the isolated home has a config")
    try ConfigStore.writeValue(section: "storage", key: "data_dir", value: folder.path)
    do {
        let explicit = RecorderModel(
            systemOps: FakeSystemOps(), userDefaults: UserDefaults(suiteName: suite)!,
            appVersion: "1.9.0", startPolling: false)
        explicit.updates.resumeInstallation("prepared")
        var replies: [Bool] = []
        try require(!explicit.mayTerminate { replies.append($0) }, "Quit bypassed explicit folder validation")
        pumpMain { !replies.isEmpty }
        try require(replies == [false] && !files.fileExists(atPath: folder.path),
                    "an explicitly configured missing root was created during Quit")
    }
    try files.removeItem(at: config)

    let model = RecorderModel(
        systemOps: FakeSystemOps(), userDefaults: UserDefaults(suiteName: suite)!,
        appVersion: "1.9.0", startPolling: false)
    try require(model.nextDataDir.path == folder.path, "setup: the recorder folder was configured")
    model.updates.resumeInstallation("prepared")
    var replies: [Bool] = []
    try require(!model.mayTerminate { replies.append($0) }, "Quit bypassed the restart guard")
    pumpMain { !replies.isEmpty }
    try require(replies == [true], "the missing implicit default blocked Quit")
    let lockIsFree = try contenderCanLock(folder)
    try require(!lockIsFree, "fresh-install Quit did not hold the recorder lock")
}

@MainActor
private func testPreparedUpdateRequiresReadableRecorderConfig(_ root: URL) throws {
    let suite = "onoats.harness.update-recorder-config"
    defer { cleanupSuite(suite) }
    let files = FileManager.default
    let config = ConfigStore.configURL
    try require(!files.fileExists(atPath: config.path), "setup: the isolated home has a config")
    defer { try? files.removeItem(at: config) }
    let fallback = URL(fileURLWithPath: NSHomeDirectory() + "/.local/share/onoats")
    try files.createDirectory(at: fallback, withIntermediateDirectories: true)
    let custom = root.appendingPathComponent("terminal-before-pid")
    let lock = instanceLock(custom)
    try files.createDirectory(at: lock.deletingLastPathComponent(), withIntermediateDirectories: true)
    let fd = open(lock.path, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
    try require(fd >= 0, "setup: could not open the custom recorder lock")
    defer { close(fd) }
    try require(flock(fd, LOCK_EX | LOCK_NB) == 0, "setup: terminal recorder could not lock")
    try ConfigStore.writeValue(section: "storage", key: "data_dir", value: custom.path)
    try Data([0xff]).write(to: config, options: .atomic)

    let ops = FakeSystemOps()
    let model = RecorderModel(
        systemOps: ops, userDefaults: UserDefaults(suiteName: suite)!,
        appVersion: "1.9.0", startPolling: false)
    try require(model.nextDataDir.path == fallback.path, "setup: the display fallback did not apply")
    model.updates.resumeInstallation("prepared")
    var replies: [Bool] = []
    try require(!model.mayTerminate { replies.append($0) }, "Quit skipped the folder check")
    pumpMain { !replies.isEmpty }
    try require(replies == [false] && model.updateRestartBlocker?.contains("configured recorder folder") == true,
                "an unreadable config let Quit substitute the idle fallback")

    // A verified folder can become unknown without changing the displayed path.
    try files.removeItem(at: config)
    var finishQuit: (@MainActor () -> Void)?
    try require(!model.mayTerminate(quit: { finishQuit = $0 }) { replies.append($0) },
                "Quit skipped preparation after the config was repaired")
    pumpMain { finishQuit != nil }
    guard let finishQuit else { throw HarnessFailure(description: "verified default did not allow Quit preparation") }
    try Data([0xff]).write(to: config, options: .atomic)
    finishQuit()
    pumpMain { replies.count == 2 }
    try require(replies == [false, false], "Quit accepted an unreadable config at the same path")
    let fallbackReleased = try contenderCanLock(fallback)
    try require(fallbackReleased && model.spawnAdmission.openGeneration != nil,
                "unverifiable config left the fallback lock or admission reserved")
}

@MainActor
private func testUpdateLockBoundsStalledFolderSets(_ root: URL) throws {
    let suite = "onoats.harness.update-lock-folder-limit"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let background = ManualSerialRunner()
    let main = ManualMainHop()
    ops.hop = main.hop
    ops.readOffMain(RefreshReader(
        readData: { _, _ in nil }, processIsAlive: { _ in false }, commandLine: { _ in .absent },
        runtimeStatus: { _, _ in .notInstalled }), on: background.background)
    let directory = DirectoryChoice(root.appendingPathComponent("update-lock-limit-0"))
    let model = makeModel(ops, suite: suite, directory: directory)
    main.deliverNext()
    model.updates.resumeInstallation("prepared")

    for index in 0...RecorderModel.maxUpdateLockChecks {
        directory.url = root.appendingPathComponent("update-lock-limit-\(index)")
        model.refresh()
        var replies: [Bool] = []
        try require(!model.mayTerminate { replies.append($0) }, "Quit bypassed the guarded path")
        if index < RecorderModel.maxUpdateLockChecks {
            try require(replies.isEmpty && background.count == index + 1, "unexpected worker admission")
            guard let deadline = ops.oneShotActions.last(where: { $0.0 == 15 && !$0.1.cancelled }) else {
                throw HarnessFailure(description: "no deadline for the admitted worker")
            }
            deadline.2()
        } else {
            // AppKit receives the synchronous refusal after mayTerminate returns.
            pumpMain { !replies.isEmpty }
        }
        try require(replies == [false] && model.spawnAdmission.openGeneration != nil,
                    "bounded Quit failed to reopen admission")
    }
    try require(background.count == RecorderModel.maxUpdateLockChecks,
                "switching folders accumulated too many workers")
    background.runNext()
    main.deliverNext()
    try require(!model.mayTerminate { _ in }, "a released slot bypassed the guarded path")
    try require(model.isQuitting && background.count == RecorderModel.maxUpdateLockChecks,
                "a retired worker's reply did not free one slot")
}

@MainActor
private func requirePreparedUpdateBlocked(_ model: RecorderModel, _ ops: FakeSystemOps, _ label: String) throws {
    let previousTerminations = ops.applicationTerminations
    model.updates.resumeInstallation("test-prepared")
    defer { model.updates.confirmDiscard("test-prepared") }
    try require(model.updateRestartBlocker != nil, "\(label): no restart blocker surfaced")
    model.quitApp()
    try require(ops.applicationTerminations == previousTerminations && !model.isQuitting,
                "\(label): Settings Quit finished or began stopping work")
    var replies: [Bool] = []
    let allowedImmediately = model.mayTerminate { replies.append($0) }
    try require(!allowedImmediately, "\(label): AppKit accepted a blocked Quit")
    pumpMain { !replies.isEmpty }
    try require(replies == [false], "\(label): AppKit did not decline Quit")
}

@MainActor
private func testPreparedUpdateQuitDoesNotStopWork(_ root: URL) throws {
    for blocker in ["owned", "external", "unknown", "spawn"] {
        let suite = "onoats.harness.update-blocked.\(blocker)"
        defer { cleanupSuite(suite) }
        let ops = FakeSystemOps()
        let directory = DirectoryChoice(root.appendingPathComponent(suite))
        try FileManager.default.createDirectory(at: directory.url, withIntermediateDirectories: true)
        let model = makeModel(ops, suite: suite, directory: directory)
        var spawned: FakeProcess?
        var pending: Int?
        switch blocker {
        case "owned":
            model.start()
            spawned = ops.processes.first
            try require(spawned != nil, "owned recorder fixture did not spawn")
        case "external", "unknown":
            let pid: Int32 = 777
            putPid(ops, directory: directory.url, pid: pid, epoch: ops.nowValue.timeIntervalSince1970)
            if blocker == "unknown" { ops.unknownCommands.insert(pid) }
            model.refresh()
            // A changed setting must not erase an already tracked directory.
            if blocker == "external" {
                directory.url = directory.url.appendingPathComponent("changed")
                try FileManager.default.createDirectory(at: directory.url, withIntermediateDirectories: true)
            }
        default:
            let generation = model.spawnAdmission.openGeneration!
            try require(model.spawnAdmission.beginSpawn(generation), "fixture could not admit a spawn")
            pending = generation
        }
        try requirePreparedUpdateBlocked(model, ops, blocker)
        try require((spawned?.terminateCount ?? 0) == 0,
                    "\(blocker): Quit stopped work before checking update eligibility")
        if let pending { model.spawnAdmission.finishSpawn(pending) }
    }
}

@MainActor
private func testPreparedUpdateBlockerTracksRecorder(_ root: URL) throws {
    let suite = "onoats.harness.update-blocker-recorder"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let directory = DirectoryChoice(root.appendingPathComponent(suite))
    let model = makeModel(ops, suite: suite, directory: directory)
    let pid: Int32 = 777
    putPid(ops, directory: directory.url, pid: pid, epoch: ops.nowValue.timeIntervalSince1970)
    model.refresh()
    model.updates.resumeInstallation("prepared")
    model.quitApp()
    try require(model.updateRestartBlocker?.contains("recording finish") == true,
                "Quit did not surface the active recording")

    removePid(ops, directory: directory.url, pid: pid)
    model.refresh()
    try require(model.updateRestartBlocker == nil && model.flushNote == nil,
                "the prepared update kept showing an ended recording as a blocker")
}

@MainActor
private func testUpdateQuitRevalidatesDirectoryBeforeExit(_ root: URL) throws {
    let suite = "onoats.harness.update-directory"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let original = root.appendingPathComponent(suite)
    let directory = DirectoryChoice(original)
    try FileManager.default.createDirectory(at: original, withIntermediateDirectories: true)
    let model = makeModel(ops, suite: suite, directory: directory)
    model.updates.resumeInstallation("resumed")
    var complete: (@MainActor () -> Void)?
    var replies: [Bool] = []
    try require(!model.mayTerminate(quit: { complete = $0 }) { replies.append($0) },
                "AppKit Quit bypassed preparation")
    pumpMain { complete != nil }
    try require(complete != nil, "idle Quit never reached preparation")
    let freeWhileWaiting = try contenderCanLock(original)
    try require(!freeWhileWaiting, "Quit failed to create and reserve an unused directory's lock")
    directory.url = root.appendingPathComponent("\(suite)-new")
    try FileManager.default.createDirectory(at: directory.url, withIntermediateDirectories: true)
    complete?()
    pumpMain { !replies.isEmpty }
    try require(replies == [false] && model.updates.mayInstallOnExit,
                "Quit authorized exit with a reservation for the old directory")
    let released = try contenderCanLock(original)
    try require(released && model.spawnAdmission.openGeneration != nil,
                "stale Quit left the old directory or admission reserved")
}

@MainActor
private func testQuitOwnershipMatrix(_ root: URL) throws {
    for mode in ["stopped", "failed", "starting", "running", "stopping", "external"] {
        for withAuxiliary in [false, true] {
            let suite = "onoats.harness.quit.\(mode).\(withAuxiliary)"
            defer { cleanupSuite(suite) }
            let ops = FakeSystemOps()
            let directory = DirectoryChoice(root.appendingPathComponent(suite))
            let model = makeModel(ops, suite: suite, directory: directory)
            var owned: FakeProcess?
            if ["starting", "running", "stopping"].contains(mode) {
                model.start()
                owned = ops.processes[0]
                if mode != "starting" {
                    putPid(ops, directory: directory.url, pid: owned!.pid,
                           epoch: ops.nowValue.timeIntervalSince1970)
                    model.refresh()
                }
                if mode == "stopping" { model.stop() }
            } else if mode == "failed" {
                ops.failSpawn = true
                model.start()
                ops.failSpawn = false
            } else if mode == "external" {
                putPid(ops, directory: directory.url, pid: 777,
                       epoch: ops.nowValue.timeIntervalSince1970)
                model.refresh()
            }
            var auxiliary: FakeProcess?
            if withAuxiliary && model.activeDataDir != nil {
                let processCount = ops.processes.count
                model.flush()
                if ops.processes.count > processCount { auxiliary = ops.processes.last }
            }
            model.quitApp()
            model.quitApp() // pending Quit must be idempotent
            if let owned {
                try require(owned.terminateCount == 1, "Quit duplicated or missed owned stop: \(mode)")
                try require(ops.applicationTerminations == 0, "Quit abandoned owned process: \(mode)")
                ops.finish(owned, status: 0)
            }
            if let auxiliary {
                try require(ops.applicationTerminations == 0, "Quit abandoned auxiliary: \(mode)")
                ops.finish(auxiliary, status: 0)
            }
            try require(ops.applicationTerminations >= 1, "Quit never completed: \(mode)")
        }
    }
    let suite = "onoats.harness.quit.timeout"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: suite, directory: DirectoryChoice(root))
    model.start()
    model.quitApp()
    ops.nowValue = ops.nowValue.addingTimeInterval(15)
    for action in ops.pollActions { action() }
    try require(ops.applicationTerminations == 0, "timeout abandoned supervisor")
    try require(model.flushNote?.contains("Quit timed out") == true, "timeout not surfaced")
    try require(ops.processes[0].terminateCount == 1, "timeout sent unsafe extra signal")
}

/// A Settings command (the Deepgram key, the diarizer download) is a child of the
/// app. Quit ends its group and waits until it is gone, and does not exit while
/// one is still running.
@MainActor
private func testQuitWaitsForSettingsCommands(_ root: URL) throws {
    let suite = "onoats.harness.quit.settings-command"
    defer { cleanupSuite(suite) }
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: suite, directory: DirectoryChoice(root.appendingPathComponent(suite)))
    let child = try SessionProcess.start(SessionSpec(
        executable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", "sleep 60 & wait"],
        environment: ["PATH": "/usr/bin:/bin"], workingDirectory: URL(fileURLWithPath: NSTemporaryDirectory()),
        standardInput: nil, inheritedDescriptors: [], maxOutputBytes: 4096))
    defer { _ = child.terminate(grace: 1) }
    try require(!SessionRegistry.shared.isEmpty, "the command is registered")
    // Quit with the inline runner ends the group, reaps it, and then completes.
    model.quitApp()
    try require(SessionRegistry.shared.isEmpty, "Quit ended and reaped the command's group")
    for action in ops.pollActions { action() }
    try require(ops.applicationTerminations >= 1, "Quit completed once the registry was empty")

    // After Quit has begun a Settings command is refused, not started.
    do {
        var outcome: String?
        let spawned = model.sttCommands.run(["diarizer", "status", "--json"], timeout: 5) { result in
            if case .failure(let error) = result { outcome = SttCommands.spawnFailure(error) }
        }
        _ = spawned
        for _ in 0..<50 where outcome == nil { RunLoop.current.run(until: Date().addingTimeInterval(0.02)) }
        try require(outcome == "The app is quitting.", "a command after Quit is refused (\(outcome ?? "nil"))")
        try require(SessionRegistry.shared.isEmpty, "a refused command started nothing")
    }

    // A runner that never runs the work: Quit must not exit while a command lives.
    let heldSuite = "onoats.harness.quit.settings-command-held"
    defer { cleanupSuite(heldSuite) }
    let held = FakeSystemOps()
    held.readOffMain(held.backgroundReader, on: BackgroundRunner { _ in })
    let heldModel = makeModel(held, suite: heldSuite, directory: DirectoryChoice(root.appendingPathComponent(heldSuite)))
    let second = try SessionProcess.start(SessionSpec(
        executable: URL(fileURLWithPath: "/bin/sleep"), arguments: ["60"],
        environment: [:], workingDirectory: URL(fileURLWithPath: NSTemporaryDirectory()),
        standardInput: nil, inheritedDescriptors: [], maxOutputBytes: 4096))
    heldModel.quitApp()
    for action in held.pollActions { action() }
    try require(held.applicationTerminations == 0, "Quit waits for a running Settings command")
    held.nowValue = held.nowValue.addingTimeInterval(15)
    for action in held.pollActions { action() }
    try require(held.applicationTerminations == 0 && heldModel.flushNote?.contains("Quit timed out") == true,
                "a command that never ends times Quit out instead of exiting")
    _ = second.terminate(grace: 1)
    try require(SessionRegistry.shared.isEmpty, "cleanup reaped the command")
}

private struct DelayedSettingsSpawn: SttCommandRunning {
    let started = DispatchSemaphore(value: 0)
    let resume = DispatchSemaphore(value: 0)
    let fail: Bool

    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        let delayed = spec.arguments == ["delayed"]
        if delayed {
            started.signal()
            _ = resume.wait(timeout: .now() + 5)
        }
        return try SessionCommandRunner().start(SessionSpec(
            executable: URL(fileURLWithPath: delayed && fail ? "/nonexistent/onoats" : "/bin/sh"),
            arguments: ["-c", delayed ? "sleep 60" : "exit 0"],
            environment: ["PATH": "/usr/bin:/bin"], workingDirectory: spec.workingDirectory,
            standardInput: nil, inheritedDescriptors: [], maxOutputBytes: 4096))
    }
}

@MainActor
private func testQuitWaitsForSettingsSpawn(_ root: URL) throws {
    for (timeout, fails) in [(false, false), (false, true), (true, false)] {
        let suite = "onoats.harness.quit.settings-pending.\(timeout).\(fails)"
        defer { cleanupSuite(suite) }
        let ops = FakeSystemOps()
        ops.readOffMain(ops.backgroundReader, on: .concurrent)
        let model = makeModel(ops, suite: suite, directory: DirectoryChoice(root.appendingPathComponent(suite)))
        let runner = DelayedSettingsSpawn(fail: fails)
        defer { runner.resume.signal() }
        model.sttCommandRunner = runner
        var finished = false
        model.sttCommands.run(["delayed"], timeout: 3) { _ in finished = true }
        try require(runner.started.wait(timeout: .now() + 2) == .success, "the helper reached spawn")
        try require(SessionRegistry.shared.isEmpty, "the pending helper is not yet registered")
        model.quitApp()
        try require(model.isQuitting && ops.applicationTerminations == 0, "Quit waits for an admitted spawn")

        if timeout {
            ops.nowValue = ops.nowValue.addingTimeInterval(15)
            for action in ops.pollActions { action() }
            try require(!model.isQuitting && ops.applicationTerminations == 0, "Quit timed out with a pending spawn")
            var accepted = false
            model.sttCommands.run(["new"], timeout: 2) { result in
                accepted = (try? result.get().status) == 0
            }
            try require(waitUntil(2) { accepted }, "new Settings commands work after a Quit timeout")
        }

        runner.resume.signal()
        try require(waitUntil(2) { finished }, "a late spawn was failed or cancelled and reaped")
        try require(SessionRegistry.shared.isEmpty, "a late spawn left no registered child")
        for action in ops.pollActions { action() }
        try require(ops.applicationTerminations == (timeout ? 0 : 1), "Quit completes only if still requested")
    }
}

@MainActor
private func testDirectoryAuthority(_ root: URL) throws {
    let old = root.appendingPathComponent("old")
    let new = root.appendingPathComponent("new")
    let choice = DirectoryChoice(old)
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: "onoats.harness.directory", directory: choice)

    model.seminarMode = true
    model.start()
    try require(ops.requests.count == 1, "Start did not spawn")
    try require(ops.requests[0].environment?[RecorderModel.dataDirEnvironment] == old.path,
                "Start did not export the pinned data directory")
    try require(ops.requests[0].arguments == ["bot", "--category", "seminars"],
                "Start category routing changed")
    try require(model.activeDataDir == old, "Start did not retain its directory")

    choice.url = new
    model.refresh()
    try require(model.activeDataDir == old, "mid-run config retargeted active reads")
    try require(model.nextDataDir == new, "next recording directory did not update")

    let owned = ops.processes[0]
    putPid(
        ops, directory: old, pid: owned.pid,
        epoch: ops.nowValue.timeIntervalSince1970)
    model.refresh()
    model.flush()
    try require(ops.requests.last?.arguments == [
        "flush", "--data-dir", old.path,
        "--expected-pid", String(owned.pid),
        "--expected-start-epoch", String(ops.nowValue.timeIntervalSince1970),
    ],
                "Flush did not use the active directory")

    model.stop()
    try require(owned.terminateCount == 1, "owned Stop did not terminate retained handle")
    try require(model.state == .stopping, "owned Stop did not enter draining state")
    putPid(
        ops, directory: old, pid: owned.pid,
        epoch: ops.nowValue.timeIntervalSince1970)
    model.refresh()
    try require(model.state == .stopping,
                "refresh resurrected Stop while the terminated handle/PID were still alive")
    try require(owned.terminateCount == 1, "refresh made Stop actionable a second time")
    ops.finish(owned, status: 0)
    try require(model.state == .stopped, "owned clean exit did not converge")
    try require(model.activeDataDir == nil, "old run retained directory after exit")
    try require(model.nextDataDir == new, "exit did not adopt next-run directory")

    try require(!model.canStart, "Start enabled while old Flush retains the sink")
    model.start()
    try require(ops.requests.count == 2,
                "next Start raced the still-running owned Flush writer")
    ops.finish(ops.processes[1], status: 0)
    model.start()
    try require(ops.requests.last?.environment?[RecorderModel.dataDirEnvironment] == new.path,
                "next Start did not adopt changed directory")
}


@MainActor
private func testStartPublicationAssociation(_ root: URL) throws {
    let directory = root.appendingPathComponent("publication-association")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.publication-association",
        directory: DirectoryChoice(directory))
    let attempt = ops.nowValue.timeIntervalSince1970
    model.start()
    let supervisor = ops.processes[0]

    putPid(ops, directory: directory, pid: 701, epoch: attempt + 1)
    model.refresh()
    try require(model.state == .starting,
                "an unrelated racing PID record was claimed by the current Start")

    putPid(ops, directory: directory, pid: supervisor.pid, epoch: attempt - 1)
    try ops.putJSON(status(pid: supervisor.pid, epoch: attempt - 1),
                    active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.state == .starting,
                "a same-supervisor PID publication older than the Start was claimed")

    putPid(ops, directory: directory, pid: supervisor.pid, epoch: attempt)
    try ops.putJSON(status(pid: supervisor.pid, epoch: attempt),
                    active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.state == .running(ours: true),
                "a matching post-attempt recorder publication was not claimed")
}

@MainActor
private func testPollingDiscipline(_ root: URL) throws {
    let directory = root.appendingPathComponent("polling")
    let ops = FakeSystemOps()
    let defaults = UserDefaults(suiteName: "onoats.harness.polling")!
    defaults.removePersistentDomain(forName: "onoats.harness.polling")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { AudioDeviceSnapshot() }))
    try require(ops.scheduledIntervals == [1.0, 0.25],
                "poll intervals must be lifecycle=1.0s and telemetry=0.25s")
    putPid(ops, directory: directory, pid: 88, epoch: 40)
    try ops.putJSON(telemetry(pid: 88, epoch: 40, now: ops.nowValue.timeIntervalSince1970),
                    active(directory, "onoats.ui.json"))

    let telemetryBeforeRefresh = ops.telemetryReadCount
    model.refresh()
    try require(ops.telemetryReadCount == telemetryBeforeRefresh,
                "lifecycle refresh read/decoded telemetry")

    let pidReads = ops.pidReadCount
    let livenessReads = ops.processAliveCount
    let commandReads = ops.commandLineCount
    model.refreshTelemetry()
    try require(pidReads > 0, "lifecycle refresh never read the PID record")
    try require(ops.pidReadCount == pidReads,
                "telemetry refresh reread the PID file instead of cached identity")
    try require(ops.processAliveCount == livenessReads && ops.commandLineCount == commandReads,
                "telemetry refresh reprobed process identity/liveness")
    try require(model.telemetryAvailable, "cached authoritative identity rejected telemetry")
}

@MainActor
private func testGenerationCacheRequiresPidCommandAndPositiveEpoch(_ root: URL) throws {
    let directory = root.appendingPathComponent("generation-cache")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.generation-cache",
        directory: DirectoryChoice(directory))

    putPid(ops, directory: directory, pid: 88, epoch: 40, command: "onoats bot --one")
    model.refresh()
    let firstReads = ops.commandLineCount
    try require(model.state == .running(ours: false), "complete generation was rejected")

    // A live PID can be recycled to a different process inside the former
    // cache TTL. Every lifecycle refresh must revalidate the live command.
    ops.commands[88] = "unrelated successor"
    model.refresh()
    try require(ops.commandLineCount == firstReads + 1,
                "same-PID successor bypassed live command revalidation")
    try require(model.state == .stopped, "recycled PID authenticated from cache")
    ops.commands[88] = "onoats bot --one"

    putPid(ops, directory: directory, pid: 88, epoch: 40, command: "onoats bot --two")
    model.refresh()
    try require(ops.commandLineCount == firstReads + 2,
                "same-PID new-command generation reused a stale cache entry")

    putPid(ops, directory: directory, pid: 88, epoch: 41, command: "onoats bot --two")
    model.refresh()
    try require(ops.commandLineCount == firstReads + 3,
                "same-PID new-epoch generation reused a stale cache entry")

    putPid(ops, directory: directory, pid: 88, epoch: 0, command: "onoats bot --two")
    model.refresh()
    try require(model.state == .stopped, "zero-epoch generation was accepted")
    putPid(ops, directory: directory, pid: 88, epoch: 42, command: "")
    model.refresh()
    try require(model.state == .stopped, "missing-command generation was accepted")
}

@MainActor
private func testModelDeallocation(_ root: URL) throws {
    let ops = FakeSystemOps()
    weak var completed: RecorderModel?
    do {
        var model: RecorderModel? = makeModel(
            ops, suite: "onoats.harness.deallocation-complete",
            directory: DirectoryChoice(root.appendingPathComponent("deallocation-complete")))
        completed = model
        model?.start()
        ops.finish(ops.processes[0], status: 0)
        model = nil
    }
    try require(completed == nil, "completed spawn retained RecorderModel in an exit cycle")

    let failedOps = FakeSystemOps()
    failedOps.failSpawn = true
    weak var failed: RecorderModel?
    do {
        var model: RecorderModel? = makeModel(
            failedOps, suite: "onoats.harness.deallocation-failed",
            directory: DirectoryChoice(root.appendingPathComponent("deallocation-failed")))
        failed = model
        model?.start()
        model = nil
    }
    try require(failed == nil, "failed spawn retained RecorderModel")
}

@MainActor
private func testExternalRoutingAndPidReuse(_ root: URL) throws {
    let directory = root.appendingPathComponent("external")
    let next = root.appendingPathComponent("external-next")
    let choice = DirectoryChoice(directory)
    let ops = FakeSystemOps()
    putPid(ops, directory: directory, pid: 77, epoch: 10)
    let model = makeModel(ops, suite: "onoats.harness.external", directory: choice)
    try require(model.state == .running(ours: false), "external PID was not discovered")
    try require(model.activeDataDir == directory, "external identity directory was not pinned")
    try require(!model.canOpenLogForCurrentSurface,
                "external session exposed an app-owned Open Log action")

    choice.url = next
    model.refresh()
    // The panel still displays generation 77/10. A successor may publish its
    // pid record before the next refresh, but the captured action must remain
    // bound to the displayed generation and let the CLI fail closed.
    putPid(ops, directory: directory, pid: 78, epoch: 11)
    model.stopExternal()
    try require(ops.requests.last?.arguments == [
        "stop", "--data-dir", directory.path,
        "--expected-pid", "77", "--expected-start-epoch", "10.0",
    ],
                "external Stop used next-session directory")
    try require(model.stopRequested, "external Stop did not guard duplicate requests")
    try require(ops.requests.last?.environment?["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin",
                "external Stop helper did not receive the minimal environment")

    putPid(ops, directory: directory, pid: 77, epoch: 11)
    model.refresh()
    try require(!model.stopRequested, "same-PID new epoch inherited stopping guard")
    try require(model.state == .running(ours: false), "PID reuse changed liveness")

    model.flush()
    try require(ops.requests.last?.arguments == [
        "flush", "--data-dir", directory.path,
        "--expected-pid", "77", "--expected-start-epoch", "11.0",
    ],
                "external Flush used next-session directory")

    let planted = RecorderModel.auxiliaryEnvironment(from: [
        "HOME": "/Users/test", "TMPDIR": "/tmp/test", "LANG": "en_US.UTF-8",
        "OPENAI_API_KEY": "secret", "DYLD_INSERT_LIBRARIES": "/tmp/inject.dylib",
        "ONOATS_STT_WS_URI": "ws://user:password@example.invalid",
    ])
    try require(planted["HOME"] == "/Users/test" && planted["TMPDIR"] == "/tmp/test",
                "helper environment dropped required user context")
    try require(planted["OPENAI_API_KEY"] == nil
                    && planted["DYLD_INSERT_LIBRARIES"] == nil
                    && planted["ONOATS_STT_WS_URI"] == nil,
                "helper environment forwarded a secret or injection variable")
}

@MainActor
private func testPrestartDetailBoundaries(_ root: URL) throws {
    let directory = root.appendingPathComponent("prestart")
    let choice = DirectoryChoice(directory)
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: "onoats.harness.prestart", directory: choice)
    model.start()
    try require(model.canOpenLogForCurrentSurface,
                "app-owned starting surface did not expose its run log")
    let supervisor = ops.processes[0]

    try ops.putJSON(
        status(pid: supervisor.pid, epoch: ops.nowValue.timeIntervalSince1970,
               warning: "waiting-for-permission", stamps: true),
        active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail == "waiting-for-permission",
                "equal attempt timestamp was rejected, or a record carrying warning_at/stopped_at did not decode")
    try require(model.state == .starting, "pre-PID detail established liveness")

    try ops.putJSON(
        status(pid: supervisor.pid, epoch: ops.nowValue.timeIntervalSince1970 - 0.001,
               warning: "old"),
        active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail == nil, "older pre-PID status was accepted")
    try require(model.state == .starting, "old detail changed liveness")

    try ops.putJSON(
        status(pid: supervisor.pid + 1, epoch: ops.nowValue.timeIntervalSince1970,
               warning: "wrong pid"),
        active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail == nil, "mismatched supervisor PID was accepted")

    try ops.putJSON(
        status(pid: supervisor.pid, epoch: ops.nowValue.timeIntervalSince1970,
               warning: "waiting-for-permission"),
        active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail != nil, "exit transition setup lost prestart detail")
    ops.finish(supervisor, status: 1)
    try require(model.prestartDetail == nil, "supervisor exit did not clear detail")
    if case .failed = model.state {} else {
        throw HarnessFailure(description: "unexpected supervisor exit did not fail loud")
    }

    let publicationOps = FakeSystemOps()
    let publicationModel = makeModel(
        publicationOps, suite: "onoats.harness.prestart-publication", directory: choice)
    publicationModel.start()
    let publicationSupervisor = publicationOps.processes[0]
    try publicationOps.putJSON(
        status(
            pid: publicationSupervisor.pid,
            epoch: publicationOps.nowValue.timeIntervalSince1970,
            warning: "waiting-for-permission"),
        active(directory, "onoats.status.json"))
    publicationModel.refresh()
    try require(publicationModel.prestartDetail != nil,
                "publication transition setup lost prestart detail")
    putPid(
        publicationOps, directory: directory, pid: publicationSupervisor.pid,
        epoch: publicationOps.nowValue.timeIntervalSince1970)
    try publicationOps.putJSON(
        status(
            pid: publicationSupervisor.pid,
            epoch: publicationOps.nowValue.timeIntervalSince1970),
        active(directory, "onoats.status.json"))
    publicationModel.refresh()
    try require(publicationModel.state == .running(ours: true),
                "authoritative PID was ignored")
    try require(publicationModel.prestartDetail == nil,
                "PID publication did not clear prestart detail")
}

@MainActor
private func testTelemetryNeverControlsLiveness(_ root: URL) throws {
    let directory = root.appendingPathComponent("telemetry")
    let choice = DirectoryChoice(directory)
    let ops = FakeSystemOps()
    try ops.putJSON(telemetry(pid: 81, epoch: 30, now: ops.nowValue.timeIntervalSince1970),
                    active(directory, "onoats.ui.json"))
    let model = makeModel(ops, suite: "onoats.harness.telemetry", directory: choice)
    model.refreshTelemetry()
    try require(model.state == .stopped, "telemetry created recorder liveness")
    try require(!model.telemetryAvailable, "telemetry without live PID was accepted")

    putPid(ops, directory: directory, pid: 81, epoch: 30)
    model.refresh()
    model.refreshTelemetry()
    try require(model.state == .running(ours: false), "live external PID not authoritative")
    try require(model.telemetryAvailable, "same-owner fresh telemetry was rejected")
    try require(model.meActivity?.level == 0.25 && model.themActivity?.level == 0.75,
                "activity did not decode")
    try require(model.aggregateStt == .ready, "STT aggregate did not decode")
    try require(model.transcriptPreview == nil, "preview default was not off")
    try require(model.categoryForDisplay == "seminars", "external category was not decoded")
    try require(ops.boundedReadLimits.last == RecorderModel.telemetryMaxBytes,
                "telemetry polling did not use the bounded reader")

    ops.files[active(directory, "onoats.ui.json").path] = Data(
        repeating: 0x7b, count: RecorderModel.telemetryMaxBytes + 1)
    model.refreshTelemetry()
    try require(!model.telemetryAvailable, "oversized telemetry was accepted")
    try require(ops.boundedReadLimits.last == RecorderModel.telemetryMaxBytes,
                "oversized telemetry bypassed the bounded reader")

    ops.files[active(directory, "onoats.ui.json").path] = nil
    model.refreshTelemetry()
    try require(model.state == .running(ours: false), "missing telemetry changed liveness")
    try require(!model.telemetryAvailable, "missing telemetry did not clear display state")
    try require(model.meActivity == nil && model.aggregateStt == nil,
                "neutral telemetry state was not restored")
    try require(model.categoryUnavailable, "external category did not degrade neutrally")
}

@MainActor
private func testPanelTelemetryPresentationInputs(_ root: URL) throws {
    let directory = root.appendingPathComponent("panel-telemetry")
    let ops = FakeSystemOps()
    let now = ops.nowValue.timeIntervalSince1970
    putPid(ops, directory: directory, pid: 92, epoch: 50)
    try ops.putJSON(status(pid: 92, epoch: 50), active(directory, "onoats.status.json"))
    var snapshot = telemetry(pid: 92, epoch: 50, now: now)
    var audio = snapshot["audio"] as! [String: [String: Any]]
    audio["me"]?["observed_at"] =
        now - UiTelemetryContract.audioObservationExpirySeconds - 0.001
    snapshot["audio"] = audio
    snapshot["stt"] = [
        "me": ["state": "recovering", "detail": "reconnecting"],
        "them": ["state": "ready", "detail": NSNull()],
        "aggregate": "recovering",
    ]
    try ops.putJSON(snapshot, active(directory, "onoats.ui.json"))

    let model = makeModel(
        ops, suite: "onoats.harness.panel-telemetry", directory: DirectoryChoice(directory))
    model.setTranscriptPreviewEnabled(true)
    model.refreshTelemetry()
    try require(model.meActivity == nil, "stale Me observation did not become No signal")
    try require(model.themActivity?.level == 0.75, "fresh Them observation was lost")
    try require(model.aggregateStt == .recovering, "aggregate STT state was lost")
    try require(model.meStt?.detail == "reconnecting", "unhealthy branch detail was lost")
    try require(model.themStt?.state == .ready, "healthy branch detail was corrupted")
    try require(model.transcriptPreview?.source == "them", "preview source was lost")

    ops.files[active(directory, "onoats.ui.json").path] = nil
    model.refreshTelemetry()
    try require(!model.telemetryAvailable, "missing external telemetry stayed available")
    try require(model.audioSource == "socket", "status source disappeared with telemetry")
    try require(model.categoryUnavailable, "missing external category was inferred")
}

@MainActor
private func testOwnedSeminarBadgeSurvivesTelemetryLoss(_ root: URL) throws {
    let directory = root.appendingPathComponent("owned-seminar")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.owned-seminar", directory: DirectoryChoice(directory))
    model.seminarMode = true
    model.start()
    let process = ops.processes[0]
    let epoch = ops.nowValue.timeIntervalSince1970
    putPid(ops, directory: directory, pid: process.pid, epoch: epoch)
    try ops.putJSON(status(pid: process.pid, epoch: epoch),
                    active(directory, "onoats.status.json"))
    model.refresh()
    model.refreshTelemetry()
    try require(model.state == .running(ours: true), "owned recorder was not claimed")
    try require(!model.telemetryAvailable, "test unexpectedly had telemetry")
    try require(model.categoryForDisplay == RecorderModel.seminarCategory,
                "owned Seminar lock depended on telemetry")
}

@MainActor
private func testMissingCliDisablesStart(_ root: URL) throws {
    let ops = FakeSystemOps()
    ops.executable = false
    let model = makeModel(
        ops, suite: "onoats.harness.missing-cli",
        directory: DirectoryChoice(root.appendingPathComponent("missing-cli")))
    try require(!model.cliAvailable, "unresolvable CLI was reported available")
    try require(!model.canStart, "Start availability ignored missing CLI")
    model.start()
    try require(ops.requests.isEmpty, "Start spawned an unresolvable CLI")
    try require(model.state == .stopped, "missing CLI changed recorder state")
}

@MainActor
private func pumpMain(until done: () -> Bool) {
    let deadline = Date().addingTimeInterval(5)
    while !done(), Date() < deadline {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
    }
}

/// Explicit path x runtime state: which `onoats` runs, and whether Start may use it. The
/// spawn runs what the check saw. A stale `~/.local/bin/onoats` counts for nothing.
@MainActor
private func testCommandLineResolutionStateSpace(_ root: URL) throws {
    let home = NSHomeDirectory()
    let stale = URL(fileURLWithPath: home + "/.local/bin/onoats")
    let name = RuntimeDirectoryName(version: "1.9.0", id: "0123abcd")
    let plain = InstalledRuntime(name: name, addons: [])
    let managed = home + "/Library/Application Support/Onoats/runtime/current/venv/bin/onoats"
    let suite = "onoats.harness.cli-resolution"
    let states: [(RuntimeStatus, installed: Bool, starts: Bool)] = [
        (.notInstalled, false, false), (.outdated(plain), true, false),
        (.needsAddon(.whisper, plain), true, false), (.ready(plain), true, true),
    ]
    let choices: [(String?, String?)] = [
        (nil, nil), ("", nil), ("/opt/onoats", "/opt/onoats"), ("~/bin/onoats", home + "/bin/onoats"),
        (" /opt/onoats", " /opt/onoats"),
    ]
    for (runtime, installed, starts) in states {
        for (explicit, expanded) in choices {
            for executable in [true, false] {
                let ops = FakeSystemOps()
                ops.put("stale", stale)
                ops.runtime = runtime
                ops.executable = executable
                let defaults = UserDefaults(suiteName: suite)!
                defaults.removePersistentDomain(forName: suite)
                if let explicit { defaults.set(explicit, forKey: OnoatsCLI.defaultsKey) }
                let directory = root.appendingPathComponent("cli-resolution")
                let model = RecorderModel(
                    systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
                    appVersion: "1.9.0", startPolling: false)
                let cell = "\(runtime), \(explicit ?? "unset"), executable \(executable)"
                let expected = expanded ?? (installed ? managed : nil)
                try require(model.cliPath == expected, "\(cell): ran \(model.cliPath ?? "nothing")")
                try require(ops.runtimeArguments == ["1.9.0", "whisper"], "\(cell): \(ops.runtimeArguments)")
                let allowed = executable && (expanded != nil || starts)
                try require(model.canStart == allowed, "\(cell): canStart is \(model.canStart)")
                model.start()
                try require(
                    ops.requests.map(\.executable) == (allowed ? [URL(fileURLWithPath: expected!)] : []),
                    "\(cell): spawned \(ops.requests.map(\.executable.path))")
            }
        }
    }
    // The next poll takes over a runtime that was installed or a path that was set.
    let ops = FakeSystemOps()
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    let directory = root.appendingPathComponent("cli-resolution")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
        appVersion: "1.9.0", startPolling: false)
    try require(model.cliPath == nil && !model.canStart, "an app without a CLI offered Start")
    ops.runtime = .ready(plain)
    ops.hop = .mainQueue
    model.refreshInBackground()
    pumpMain { model.cliPath == managed }
    try require(model.cliPath == managed && model.canStart, "the poll did not find the new runtime")
    defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
    model.refreshInBackground()
    pumpMain { model.cliPath == "/opt/onoats" }
    try require(model.cli == OnoatsCLI(path: "/opt/onoats", kind: .explicit), "an explicit path did not win")
    cleanupSuite(suite)
}

@MainActor
private func writeSttConfig(_ text: String?) throws {
    let url = ConfigStore.configURL
    try? FileManager.default.removeItem(at: url)
    guard let text else { return }
    try FileManager.default.createDirectory(
        at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    try Data("[stt]\n\(text)\n".utf8).write(to: url)
}

/// Kind of CLI x service x answer to `--version` x answer to `model status`: which commands
/// run, whether Start is offered, and what the panel says.
@MainActor
private func testStartChecksStateSpace(_ root: URL) throws {
    let suite = "onoats.harness.start-checks"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    var late = checkResult("onoats 1.9.0\n")
    late.timedOut = true
    var cut = checkResult("onoats 1.9.0\n")
    cut.standardOutputTruncated = true
    let versions: [(SessionResult, InstalledVersion)] = [
        (checkResult("onoats 1.9.0\n"), .found("1.9.0")), (checkResult("onoats 1.10.0\n"), .found("1.10.0")),
        (checkResult("onoats 1.8.0\n"), .found("1.8.0")), (checkResult("Onoats 1.9.0\n"), .unreadable),
        (checkResult("onoats 1.9.0\nmore\n"), .unreadable), (checkResult(""), .unreadable),
        (checkResult("onoats 1.9.0\n", status: 2), .unreadable), (late, .unreadable), (cut, .unreadable),
    ]
    var slow = checkResult(modelJSON(cached: false))
    slow.timedOut = true
    let missing = modelJSON(cached: false)
    let models: [(SessionResult, WhisperModelStatus)] = [
        (checkResult(modelJSON(cached: true)), .downloaded), (checkResult(missing), .missing),
        (checkResult("no JSON\n"), .unknown), (checkResult(missing, status: 1), .unknown), (slow, .unknown),
        (checkResult(missing.replacingOccurrences(of: "\"schema\": 1", with: "\"schema\": 2")), .unknown),
        (checkResult(missing.replacingOccurrences(of: "whisper", with: "deepgram")), .unknown),
        (checkResult("a line\n" + missing), .unknown), (checkResult(""), .unknown),
    ]
    let runtime = RuntimeStatus.ready(InstalledRuntime(
        name: RuntimeDirectoryName(version: "1.9.0", id: "0123abcd"), addons: [.whisper]))
    for managed in [true, false] {
        for service in ["whisper", "websocket"] {
            try writeSttConfig("service = \"\(service)\"")
            for (versionOutput, version) in versions {
                for (modelOutput, status) in models {
                    let ops = FakeSystemOps()
                    ops.runtime = runtime
                    ops.checkAnswers = { $0 == ["--version"] ? versionOutput : modelOutput }
                    let defaults = UserDefaults(suiteName: suite)!
                    defaults.removePersistentDomain(forName: suite)
                    if !managed { defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey) }
                    let directory = root.appendingPathComponent("start-checks")
                    let model = RecorderModel(
                        systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
                        appVersion: "1.9.0", startPolling: false)
                    let cell = "managed \(managed), \(service), \(version), \(status)"
                    let asksModel = service == "whisper"
                        && (version == .found("1.9.0") || version == .found("1.10.0"))
                    try require(
                        ops.checks == [["--version"]] + (asksModel ? [["model", "status", "--json"]] : []),
                        "\(cell): ran \(ops.checks)")
                    var refusal: StartRefusal?
                    var notices = 0
                    if managed {
                        if version != .found("1.9.0") {
                            refusal = .wrongVersion(version)
                        } else if asksModel, status == .missing {
                            refusal = .modelMissing
                        }
                    } else {
                        if version != .found("1.9.0") { notices += 1 }
                        if asksModel, status == .missing { notices += 1 }
                    }
                    try require(model.startRefusal == refusal, "\(cell): \(String(describing: model.startRefusal))")
                    try require(model.startNotices.count == notices, "\(cell): \(model.startNotices)")
                    try require(model.canStart == (refusal == nil), "\(cell): canStart \(model.canStart)")
                    model.start()
                    try require(ops.requests.count == (refusal == nil ? 1 : 0), "\(cell): spawned")
                    model.refresh()
                    try require(ops.checks.count == (asksModel ? 2 : 1), "\(cell): the poll asked again")
                }
            }
        }
    }
}

/// When a check runs, what counts meanwhile, and which answer is dropped.
@MainActor
private func testStartCheckLifecycle(_ root: URL) throws {
    let suite = "onoats.harness.start-checks"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    try writeSttConfig(nil)
    let ready = InstalledRuntime(
        name: RuntimeDirectoryName(version: "1.9.0", id: "0123abcd"), addons: [.whisper])
    let ops = FakeSystemOps()
    ops.runtime = .ready(ready)
    ops.holdChecks = true
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    let directory = root.appendingPathComponent("start-check-lifecycle")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
        appVersion: "1.9.0", startPolling: false)
    // Before the first version answer a click does nothing, and polls do not ask again.
    model.start()
    model.refresh()
    try require(ops.requests.isEmpty && !model.startDeferred && model.startRefusal == .checking, "a click before the first answer")
    try require(ops.checks == [["--version"]], "\(ops.checks)")
    // A command that Quit stopped is no answer: the next poll asks again.
    ops.answerCheck(0, .failure(SttAppQuitting()))
    try require(model.startRefusal == .checking && ops.heldChecks.isEmpty, "a refused command counted as an answer")
    model.refresh()
    try require(ops.heldChecks.count == 1, "the poll did not ask again")
    // A first model answer that is not here yet does not stop a Start.
    ops.answerCheck()
    try require(model.canStart && ops.heldChecks.map(\.arguments) == [["model", "status", "--json"]], "\(ops.heldChecks.map(\.arguments))")
    ops.answerCheck(0, .success(checkResult(modelJSON(cached: false))))
    try require(model.startRefusal == .modelMissing, "a missing model")
    // Asked again: the old answers count until the new ones are here, and a replaced ask is dropped.
    model.recheckCommandLine()
    model.recheckCommandLine()
    try require(model.startRefusal == .modelMissing && ops.heldChecks.count == 4, "\(ops.heldChecks.map(\.arguments))")
    ops.answerCheck(1, .success(checkResult(modelJSON(cached: true))))
    try require(model.startRefusal == .modelMissing, "a replaced ask answered")
    ops.answerCheck(2, .success(checkResult(modelJSON(cached: true))))
    try require(model.startRefusal == nil && model.checks.modelStatus == .downloaded, "the new answer")
    ops.answerCheck(0, .success(checkResult("broken\n")))
    try require(model.startRefusal == nil, "a replaced version ask answered")
    ops.answerCheck(0, .success(checkResult("broken\n")))
    try require(model.startRefusal == .wrongVersion(.unreadable) && model.checks.modelStatus == nil, "a broken runtime")
    // Another CLI: Start waits for its version; the model is asked for only after that.
    defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
    model.refresh()
    try require(model.startRefusal == .checking && ops.heldChecks.map(\.arguments) == [["--version"]], "another CLI")
    ops.answerCheck()
    try require(model.canStart && ops.heldChecks.count == 1, "the other CLI's version")
    ops.answerCheck()
    // Another model or service: the answer for the old one no longer counts.
    try writeSttConfig("model = \"small\"")
    model.refresh()
    try require(model.canStart && model.checks.modelStatus == nil && ops.heldChecks.count == 1, "another model")
    try writeSttConfig("service = \"websocket\"")
    model.refresh()
    ops.answerCheck()
    try require(model.checks.modelStatus == nil && !model.checks.modelApplies, "a late answer for a service no longer used")
    // Without the add-on the model is not asked for.
    try writeSttConfig(nil)
    defaults.removePersistentDomain(forName: suite)
    ops.runtime = .needsAddon(.whisper, InstalledRuntime(name: ready.name, addons: []))
    model.refresh()
    ops.answerCheck()
    try require(model.startRefusal == .needsAddon(.whisper) && ops.heldChecks.isEmpty, "a missing add-on")
    ops.runtime = .ready(ready)
    model.refresh()
    try require(model.canStart && ops.heldChecks.count == 1, "the add-on was installed")
    ops.runtime = .outdated(ready)
    model.refresh()
    try require(model.startRefusal == .outdated && !model.canStart, "an app update")
}

/// A version check that got no answer runs again by itself, less and less often; a command
/// that finished does not. And an update, which keeps the path, is a new CLI.
@MainActor
private func testStartCheckAsksAgain(_ root: URL) throws {
    let suite = "onoats.harness.start-checks"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    try writeSttConfig("service = \"websocket\"")
    func runtime(_ id: String) -> RuntimeStatus {
        .ready(InstalledRuntime(name: RuntimeDirectoryName(version: "1.9.0", id: id), addons: []))
    }
    let ops = FakeSystemOps()
    ops.runtime = runtime("0123abcd")
    var late = checkResult("")
    late.timedOut = true
    var answer = late
    ops.checkAnswers = { _ in answer }
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    let directory = root.appendingPathComponent("start-check-again")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
        appVersion: "1.9.0", startPolling: false)
    func polls(until count: Int, atMost limit: Int) -> Int {
        var polls = 0
        while ops.checks.count < count, polls < limit {
            model.refresh()
            polls += 1
        }
        return polls
    }
    try require(ops.checks.count == 1 && model.startRefusal == .wrongVersion(.unreadable), "\(ops.checks)")
    try require(model.runtimeSummary == StartRefusal.wrongVersion(.unreadable).message, model.runtimeSummary)
    var waits: [Int] = []
    for count in 2...8 { waits.append(polls(until: count, atMost: 1000)) }
    try require(waits == [10, 20, 40, 80, 160, 300, 300], "\(waits)")
    answer = checkResult("onoats 1.9.0\n")
    try require(polls(until: 9, atMost: 1000) == 300 && model.canStart, "\(String(describing: model.startRefusal))")
    try require(model.runtimeSummary == "Ready", model.runtimeSummary)
    try require(polls(until: 10, atMost: 700) == 700, "a settled answer was asked for again")

    // A broken runtime is an answer; the one that replaces it is asked at once.
    answer = checkResult("broken\n")
    model.recheckCommandLine()
    try require(model.startRefusal == .wrongVersion(.unreadable), "a broken runtime")
    try require(polls(until: 11, atMost: 700) == 700, "a broken runtime was asked again")
    answer = checkResult("onoats 1.9.0\n")
    ops.runtime = runtime("0123abce")
    model.refresh()
    try require(ops.checks.count == 11 && model.canStart, "the answer about the old runtime stayed")

    // To another CLI and back while its check runs: that answer is not about this one.
    ops.holdChecks = true
    defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
    model.refresh()
    ops.runtime = .notInstalled
    try require(ops.heldChecks.count == 1, "the other CLI was not asked")
    ops.runtime = runtime("0123abce")
    defaults.removePersistentDomain(forName: suite)
    model.refresh()
    try require(model.canStart && ops.heldChecks.count == 1, "the first CLI's answer was dropped")
    ops.answerCheck(0, .success(checkResult("broken\n")))
    try require(model.canStart, "the other CLI's late answer counted: \(String(describing: model.startRefusal))")

    // A retry that ends without an answer, by Quit or by a look at another CLI, stays due.
    for way in ["quit", "another CLI"] {
        ops.holdChecks = false
        answer = late
        model.recheckCommandLine()
        try require(model.startRefusal == .wrongVersion(.unreadable), "\(way): \(String(describing: model.startRefusal))")
        ops.holdChecks = true
        let held = ops.heldChecks.count
        var count = 0
        while ops.heldChecks.count == held, count < 1000 { model.refresh(); count += 1 }
        try require(ops.heldChecks.count == held + 1, "\(way): no retry")
        if way == "quit" {
            ops.answerCheck(held, .failure(SttAppQuitting()))
        } else {
            defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
            model.refresh()
            defaults.removePersistentDomain(forName: suite)
        }
        ops.holdChecks = false
        answer = checkResult("onoats 1.9.0\n")
        model.refresh()
        model.refresh()
        try require(model.canStart, "\(way): the retry was lost: \(String(describing: model.startRefusal))")
    }
}

/// A command that Quit ended has no result, also when Quit gave up and the gate is open
/// again. One that its own limit or somebody else ended has.
@MainActor
private func testQuitTakesTheResultOfACommand() throws {
    for (way, quits, limit) in [("quit", true, nil), ("limit", false, 0.2), ("other", false, nil)] as [(String, Bool, TimeInterval?)] {
        let gate = AdmissionGate()
        let generation = gate.openGeneration!
        let spec = SessionSpec(
            executable: URL(fileURLWithPath: "/bin/sleep"), arguments: ["30"], environment: [:],
            workingDirectory: URL(fileURLWithPath: "/"), output: .merged)
        let result = AdmittedCommand.run(
            spec, runner: SessionCommandRunner(), admission: gate, generation: generation, timeout: limit,
            onStart: { command in
                if quits { gate.close(); gate.reopen() }
                if limit == nil { command.cancel() }
            })
        switch result {
        case .failure(let error): try require(quits && error is SttAppQuitting, "\(way): \(error)")
        case .success(let ended): try require(!quits && ended.timedOut == (limit != nil), "\(way): \(ended)")
        }
    }
}

/// A log-out, Command-Q and AppleScript get the Quit of Settings, and macOS its answer.
@MainActor
private func testEveryExitRunsQuit(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    struct Waits: SttCommandRunning {
        let script: String
        func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
            var spec = spec
            (spec.executable, spec.arguments) = (URL(fileURLWithPath: "/bin/sh"), ["-c", script])
            return try SessionCommandRunner().start(spec)
        }
    }
    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    func world() throws -> SetupWorld {
        try SetupWorld(root, "exit", config: "[stt]\nservice = \"websocket\"\n", runtime: .ready(ready))
    }
    var replies: [Bool] = []
    // Nothing runs: at once, and the app is not asked to end a second time.
    let idle = try world()
    try require(idle.model.mayTerminate { replies.append($0) } && replies.isEmpty, "idle: \(replies)")
    try require(idle.ops.applicationTerminations == 0, "idle: ended twice")
    // The exit that Quit itself asked for waits for nothing more.
    try require(idle.model.mayTerminate(quit: { _ in }) { replies.append($0) }, "asked again")

    // macOS refused the exit that Quit asked for: the app goes on, and asks Quit again.
    let refused = try world()
    refused.ops.refusesExit = true
    refused.model.quitApp()
    try require(refused.ops.applicationTerminations == 1 && refused.model.spawnAdmission.openGeneration != nil,
                "refused: commands stay shut")
    refused.model.sttCommandRunner = Waits(script: "while :; do echo LEVEL 0.5 0.5; sleep 0.1; done")
    refused.ops.signalOffMain()
    refused.model.permissions.start()
    pumpMain { refused.model.permissions.phase == .testing }
    try require(!refused.model.mayTerminate { replies.append($0) }, "refused: the next exit skipped Quit")
    pumpMain { !refused.model.permissions.isRunning && SessionRegistry.shared.isEmpty }
    for action in refused.ops.pollActions { action() }
    try require(replies == [true], "refused: \(replies)")
    replies = []

    // Quit waits for a login item that never answers: no after 15 s, and nothing ends later.
    let login = try world()
    var pending: [@MainActor () -> Void] = []
    var dropped = 0
    try require(!login.model.mayTerminate(quit: { pending.append($0) }, giveUp: { dropped += 1 }) { replies.append($0) },
                "login: at once")
    try login.ops.fireNextOneShot()
    try require(replies == [false] && dropped == 1 && login.model.flushNote != nil, "login: \(replies), \(dropped)")
    pending[0]()
    try require(login.ops.applicationTerminations == 0 && !login.model.isQuitting, "login: ended after a no")
    // It answers in time.
    try require(!login.model.mayTerminate(quit: { pending.append($0) }) { replies.append($0) }, "login: again")
    pending[1]()
    try require(replies == [false, true], "login: \(replies)")
    // Settings' Quit has the same limit, and macOS can join its wait.
    let settings = try world()
    settings.model.quitApp(after: { pending.append($0) }, giveUp: { dropped += 1 })
    try settings.ops.fireNextOneShot()
    try require(dropped == 2 && settings.ops.applicationTerminations == 0, "settings: \(dropped)")
    settings.model.quitApp(after: { pending.append($0) }, giveUp: { dropped += 1 })
    try require(!settings.model.mayTerminate(quit: { pending.append($0) }) { replies.append($0) }, "settings: at once")
    try require(pending.count == 4, "settings: a second wait")
    pending[3]()
    try require(replies == [false, true, true] && dropped == 2, "settings: \(replies)")
    replies = []

    // A child runs: later, once, and only when it is gone.
    for before in [false, true] {
        let busy = try world()
        busy.model.sttCommandRunner = Waits(script: "while :; do echo LEVEL 0.5 0.5; sleep 0.1; done")
        busy.ops.signalOffMain()
        busy.model.permissions.start()
        pumpMain { busy.model.permissions.phase == .testing }
        // Quit in Settings was first.
        if before { busy.model.quitApp() }
        try require(!busy.model.mayTerminate { replies.append($0) } && replies.isEmpty, "busy: at once")
        pumpMain { !busy.model.permissions.isRunning && SessionRegistry.shared.isEmpty }
        for action in busy.ops.pollActions { action() }
        try require(replies == [true] && busy.ops.applicationTerminations == 0, "busy, \(before): \(replies)")
        replies = []
    }

    // Quit gives up after 15 s: no, and the next request starts afresh.
    let stuck = try world()
    stuck.model.sttCommandRunner = Waits(script: "trap '' TERM; while :; do echo LEVEL 0.5 0.5; sleep 0.1; done")
    stuck.ops.signalOffMain()
    stuck.model.permissions.start()
    pumpMain { stuck.model.permissions.phase == .testing }
    try require(!stuck.model.mayTerminate { replies.append($0) }, "stuck: at once")
    stuck.ops.nowValue += 16
    for action in stuck.ops.pollActions { action() }
    try require(replies == [false] && !stuck.model.isQuitting, "stuck: \(replies)")
    pumpMain { !stuck.model.permissions.isRunning && SessionRegistry.shared.isEmpty }
    try require(stuck.model.mayTerminate { replies.append($0) } && replies == [false], "afterwards: \(replies)")
}

/// "Deepgram has no key" shows only for a settled `none`.
@MainActor
private func testDeepgramKeyNotice(_ root: URL) throws {
    let suite = "onoats.harness.deepgram-notice"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    final class Script: SttCommandRunning, @unchecked Sendable {
        let output: String
        let status: Int32
        init(_ output: String, _ status: Int32) { (self.output, self.status) = (output, status) }
        final class Done: SttRunningCommand, @unchecked Sendable {
            let result: SessionResult
            init(_ result: SessionResult) { self.result = result }
            func wait() -> SessionResult { result }
            func cancel() {}
        }
        func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
            Done(SessionResult(
                status: status, outputTail: Data(output.utf8), outputTruncated: false,
                wasSignaled: false, timedOut: false))
        }
    }
    defer { unsetenv("DEEPGRAM_API_KEY") }
    for (output, status, missing, inEnvironment) in [
        ("none\n", Int32(0), true, false), ("saved\n", 0, false, false), ("?\n", 0, false, false),
        ("none\n", 1, false, false), ("none\n", 0, false, true),
    ] {
        if inEnvironment { setenv("DEEPGRAM_API_KEY", "k", 1) }
        for service in ["deepgram", "websocket"] {
            try writeSttConfig("service = \"websocket\"")
            let ops = FakeSystemOps()
            let model = makeModel(
                ops, suite: suite, directory: DirectoryChoice(root.appendingPathComponent(suite)))
            model.sttCommandRunner = Script(output, status)
            try writeSttConfig("service = \"\(service)\"")
            model.refresh()
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
            let expected = missing && service == "deepgram"
            pumpMain { model.deepgramKeyMissing == expected }  // on a busy Mac 0.05 s can be too short
            try require(model.deepgramKeyMissing == expected && model.canStart,
                        "\(service), \(output), \(status), \(inEnvironment): \(model.startNotices)")
        }
    }
}

/// The installer inside the model: what refuses an install, what an install refuses, and
/// when a runtime that nothing uses is deleted.
@MainActor
private func testInstallerInTheModel(_ root: URL) throws {
    let suite = "onoats.harness.installer"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    try writeSttConfig("service = \"websocket\"")
    let home = root.appendingPathComponent("installer home")
    let native = URL(fileURLWithPath: ProcessInfo.processInfo.environment["ONOATS_NATIVE_DIR"]!)
    let store = RuntimeStore(
        root: home.appendingPathComponent(RuntimeStore.rootRelative),
        bundle: try makeFakeBundle(in: home, native: native), ops: NativeRuntimeOps(), log: { _ in })
    let directory = root.appendingPathComponent("installer")
    var versions: Set<String> {
        Set(((try? FileManager.default.contentsOfDirectory(atPath: store.root.path)) ?? [])
            .filter { RuntimeDirectoryName($0) != nil })
    }
    func plant(_ name: String) throws {
        try FileManager.default.createDirectory(
            at: store.root.appendingPathComponent(name), withIntermediateDirectories: true)
    }
    func launch(_ prepare: (FakeSystemOps) -> Void = { _ in }) -> (FakeSystemOps, RecorderModel) {
        let ops = FakeSystemOps()
        ops.runtimeStore = store
        prepare(ops)
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        // The fake `uv` finds its control folder through HOME.
        let model = RecorderModel(
            systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
            appVersion: "1.9.0", startPolling: false,
            installerEnvironment: ["HOME": home.path])
        return (ops, model)
    }
    func settle() { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) }

    // A leftover is deleted only once nothing can be using it.
    try plant("1.8.0-0000beef")
    for reason in ["an external recorder", "a process ps cannot name"] {
        let (ops, model) = launch { ops in
            ops.alive.insert(88)
            putPid(ops, directory: directory, pid: 88, epoch: 40)
            if reason == "a process ps cannot name" { ops.unknownCommands.insert(88) }
        }
        settle()
        try require(versions == ["1.8.0-0000beef"], "\(reason): the leftover was deleted")
        try require(model.installer.refusal != nil, "\(reason): an install was offered")
        ops.alive.remove(88)
        removePid(ops, directory: directory, pid: 88)
        ops.unknownCommands = []
        let generation = model.spawnAdmission.openGeneration!
        try require(model.spawnAdmission.beginSpawn(generation), "no admission")
        model.refresh()
        settle()
        try require(versions == ["1.8.0-0000beef"], "\(reason): deleted while a command starts")
        model.spawnAdmission.finishSpawn(generation)
        model.refresh()
        pumpMain { versions.isEmpty }
        try require(versions.isEmpty, "\(reason): the leftover stays for ever")
        try plant("1.8.0-0000beef")
    }

    // A first install, with the recorder states that refuse it.
    let (ops, model) = launch()
    pumpMain { versions.isEmpty }
    try require(model.startRefusal == .notInstalled && model.installer.refusal == nil, "a new Mac")
    let request = RuntimeInstallRequest(kind: .firstInstall, service: "websocket", installed: nil)
    var published = 0
    model.installer.begin(request) { if case .published = $0 { published += 1 } }
    pumpMain { model.installer.state == .needsConsent(request) }
    model.installer.consent()
    try require(model.startRefusal == .installing && !model.canStart, "Start during an install")
    try requirePreparedUpdateBlocked(model, ops, "runtime installation")
    pumpMain { !model.installer.isInstalling }
    try require(published == 1 && model.runtimeStatus.installed?.name.version == "1.9.0",
                "\(String(describing: model.installer.state)), \(model.runtimeStatus)")
    try require(model.canStart && ops.checks.contains(["--version"]), "Start after the install")
    let first = versions

    // A reinstall while Start is on: refused during it, and the answer about the old
    // runtime, which has the same path, is asked for again.
    let asked = ops.checks.count
    let again = RuntimeInstallRequest(
        kind: .reinstall, service: "websocket", installed: model.runtimeStatus.installed)
    model.installer.begin(again)
    pumpMain { model.installer.state == .needsConsent(again) }
    try require(model.canStart, "the question alone refused Start")
    model.installer.consent()
    model.start()
    try require(ops.requests.isEmpty && !model.startDeferred, "a click during an install")
    pumpMain { !model.installer.isInstalling }
    try require(versions.count == 1 && versions != first, "\(versions)")
    try require(ops.checks.count > asked && model.canStart, "the new runtime was not checked")

    // With our own recorder, in each of its states, there is no install.
    model.start()
    try require(model.installer.refusal != nil, "an install while starting")
    model.installer.begin(again)
    settle()
    try require(model.installer.state == .ready, "\(String(describing: model.installer.state))")
    ops.finish(ops.processes.last!, status: 1)
    pumpMain { model.installer.refusal == nil }
    try require(model.installer.refusal == nil, "a failed recording refused an install: \(model.state)")
}

/// The setup flow, with the fake `uv` and the fake `onoats` it installs.
@MainActor
private final class SetupWorld {
    let ops = FakeSystemOps()
    let model: RecorderModel
    let setup: SetupModel
    let home: URL
    let store: RuntimeStore
    private(set) var shown: () -> Int = { 0 }

    /// `runtime` is what the disk says; nil means the real store, which starts empty.
    init(
        _ root: URL, _ name: String, config: String? = nil, runtime: RuntimeStatus? = nil,
        environment: [String: String] = [:], languages: [String] = ["de-DE"], explicit: Bool = false,
        toolbar: ToolbarListResult = .unavailable(.notRunning)
    ) throws {
        final class Count { var value = 0 }
        let count = Count()
        let suite = "onoats.harness.setup"
        home = root.appendingPathComponent("setup \(name)")
        try? FileManager.default.removeItem(at: home)
        let native = URL(fileURLWithPath: ProcessInfo.processInfo.environment["ONOATS_NATIVE_DIR"]!)
        store = RuntimeStore(
            root: home.appendingPathComponent(RuntimeStore.rootRelative),
            bundle: try makeFakeBundle(in: home, native: native), ops: NativeRuntimeOps(), log: { _ in })
        try? FileManager.default.removeItem(at: ConfigStore.configURL)
        if let config {
            try FileManager.default.createDirectory(
                at: ConfigStore.configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data(config.utf8).write(to: ConfigStore.configURL)
        }
        if let runtime { ops.runtime = runtime } else { ops.runtimeStore = store }
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        if explicit { defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey) }
        let directory = home.appendingPathComponent("data")
        model = RecorderModel(
            systemOps: ops, userDefaults: defaults, resolveDataDir: { directory }, appVersion: "1.9.0",
            startPolling: false, installerEnvironment: ["HOME": home.path])
        setup = SetupModel(
            model: model, environment: environment, home: home, preferredLanguages: languages,
            fetchToolbar: { toolbar }, present: { count.value += 1 })
        shown = { count.value }
    }

    /// The model looks for its CLI in the home folder, which is a temporary one here. The
    /// caller removes the link.
    func linkHome() throws -> URL {
        let support = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/Application Support")
        try require(NSHomeDirectory().contains("/onoats-recorder-model."), "not the harness's home: \(NSHomeDirectory())")
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        let link = support.appendingPathComponent("Onoats")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: store.root.deletingLastPathComponent())
        return link
    }

    /// What the installed `onoats` does, by its first argument and the next one.
    func command(_ script: String) throws {
        try Data(("control=\"$(dirname \"${BASH_SOURCE[0]}\")\"\n" + script).utf8)
            .write(to: home.appendingPathComponent("control/version.sh"))
    }
    func step(_ name: String, _ script: String?) throws {
        let url = home.appendingPathComponent("control/\(name).sh")
        if let script { try Data(script.utf8).write(to: url) } else { try FileManager.default.removeItem(at: url) }
    }
    var config: String { (try? String(contentsOf: ConfigStore.configURL, encoding: .utf8)) ?? "" }
    var isAsking: Bool {
        if case .needsConsent = model.installer.state { return true }
        return false
    }
    func next(to page: SetupModel.Page) throws {
        setup.next()
        pumpMain { setup.page == page && (page != .runtime || isAsking) }
        try require(setup.page == page, "\(setup.page) and not \(page): \(String(describing: model.installer.state))")
    }
    func settle() { RunLoop.main.run(until: Date().addingTimeInterval(0.1)) }
}

/// Set keys x environment: which questions a first install asks. A key that is set, also
/// with an empty value, is neither asked for nor written.
@MainActor
private func testSetupQuestionsStateSpace(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    for service in [nil, "whisper", "websocket", "deepgram"] as [String?] {
        for bits in 0..<16 {
            let (language, labels, folder, endpoint) = (bits & 1 != 0, bits & 2 != 0, bits & 4 != 0, bits & 8 != 0)
            for fromEnvironment in [nil, "deepgram"] as [String?] {
                let text = (folder ? "[storage]\ndata_dir = \"/x\"\n" : "") + "[stt]\n"
                    + (service.map { "service = \"\($0)\"\n" } ?? "") + (language ? "language = \"fr\"\n" : "")
                    + (labels ? "diarization = false\n" : "") + (endpoint ? "ws_uri = \"\"\n" : "")
                let world = try SetupWorld(
                    root, "questions", config: text,
                    environment: fromEnvironment.map { ["STT_SERVICE": $0] } ?? [:])
                let setup = world.setup
                let label = "\(service ?? "-") \(bits) \(fromEnvironment ?? "-")"
                let effective = fromEnvironment ?? service ?? "whisper"
                var parts: SttChoiceParts = [.key]
                if service == nil, fromEnvironment == nil { parts.insert(.service) }
                if !endpoint { parts.insert(.endpoint) }
                if !language { parts.insert(.language) }
                if !labels { parts.insert(.labels) }
                try require(world.shown() == 1 && setup.page == .start && setup.parts == parts,
                            "\(label): \(setup.parts)")
                try require(setup.service == effective, "\(label): \(setup.service)")
                let speech = parts.contains(.service) || !language || !labels || effective == "deepgram"
                    || (effective == "websocket" && !endpoint)
                var pages: [SetupModel.Page] = []
                repeat {
                    let before = setup.page
                    setup.next()
                    pumpMain { setup.page != before }
                    pages.append(setup.page)
                } while pages.last != .runtime && pages.count < 4
                try require(pages == (folder ? [] : [.storage]) + (speech ? [.speech] : []) + [.runtime],
                            "\(label): \(pages)")
                guard case .needsConsent(let request) = world.model.installer.state else {
                    throw HarnessFailure(description: "\(label): no question")
                }
                let written = Set(request.config.flatMap(\.edits).map { "\($0.section).\($0.key)" })
                let expected = Set(
                    (folder ? [] : ["storage.data_dir"]) + (parts.contains(.service) ? ["stt.service"] : [])
                        + (language ? [] : ["stt.language"]))
                try require(written == expected && request.service == effective, "\(label): \(written)")
                try require(!request.config.contains(where: \.replacesExisting), "\(label): replaces a value")
                try require(world.config == text, "\(label): config.toml changed before the install")
                let consent = setup.consent.joined(separator: "\n")
                for host in RuntimeInstaller.consentHosts {
                    try require(consent.contains(host), "\(label): \(host) is not named")
                }
                try require(consent.contains("api.deepgram.com") == (effective == "deepgram"), "\(label): \(consent)")
                try require(consent.contains("huggingface.co") == (effective == "whisper"), "\(label): \(consent)")
            }
        }
    }
}

/// What the disk says x kind of CLI: when the window opens by itself, and what it offers.
@MainActor
private func testSetupOpening(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    let old = InstalledRuntime(name: RuntimeDirectoryName("1.8.0-0000beef")!, addons: [])
    let table: [(String, RuntimeStatus, Bool, RuntimeInstallRequest.Kind?, String?)] = [
        ("none", .notInstalled, false, .firstInstall, "Set Up Onoats"),
        ("old", .outdated(old), false, .update, "Update the Runtime"),
        ("add-on", .needsAddon(.whisper, ready), false, .addon, "Install Whisper"),
        ("ready", .ready(ready), false, nil, nil),
        ("explicit", .notInstalled, true, nil, nil),
    ]
    for (name, status, explicit, kind, title) in table {
        let world = try SetupWorld(
            root, "opening", config: "[stt]\nservice = \"websocket\"\n", runtime: status, explicit: explicit)
        try require(world.model.neededInstall == kind, "\(name): \(String(describing: world.model.startRefusal))")
        try require(world.shown() == (kind == .firstInstall ? 1 : 0), "\(name): opened \(world.shown()) times")
        try require(SetupAction(world.setup)?.title == title, "\(name): \(String(describing: SetupAction(world.setup)))")
        world.setup.open()
        world.settle()
        switch kind {
        case .firstInstall:
            try require(world.setup.page == .start, "\(name): \(world.setup.page)")
            // "Not Now" stays in front of the check of the Mac and of every question.
            world.setup.cancel()
            world.setup.windowClosed()
            try require(world.setup.page == .start && SetupAction(world.setup)?.title == title,
                        "\(name): Not Now leads to \(world.setup.page)")
            world.setup.open()
            // A second click while the Mac is still being checked is not lost.
            world.setup.next()
            try world.next(to: .storage)
        case nil: try require(world.setup.page == .done, "\(name): \(world.setup.page)")
        default:
            try require(world.setup.page == .runtime && world.isAsking && world.setup.kind == kind, "\(name): \(world.setup.page)")
            // Back, and then Settings makes the install unnecessary.
            world.setup.cancel()
            try require(world.setup.page == .start && !world.isAsking, "\(name): Back")
            world.ops.runtime = .ready(ready)
            world.model.refresh()
            world.setup.next()
            world.settle()
            try require(world.setup.page == .done && !world.isAsking, "\(name): an install nothing needs")
        }
    }
}

/// Fresh app models share the same recorder state after a replacement or when a second
/// copy opens. Setup derives its request from that state on disk.
@MainActor
private func testRecorderSetupAfterReplacement(_ root: URL) throws {
    let suite = "onoats.harness.replacement-setup"
    defer { cleanupSuite(suite) }
    defer { try? writeSttConfig(nil) }
    try writeSttConfig("service = \"websocket\"")
    let home = root.appendingPathComponent("replacement setup")
    let native = URL(fileURLWithPath: ProcessInfo.processInfo.environment["ONOATS_NATIVE_DIR"]!)
    let store = RuntimeStore(
        root: home.appendingPathComponent(RuntimeStore.rootRelative),
        bundle: try makeFakeBundle(in: home, native: native), ops: NativeRuntimeOps(), log: { _ in })
    try store.ops.makeDirectory(store.root)
    let old = try store.makeVersionDirectory(version: "1.8.0")
    let oldCLI = RuntimeStore.cli(in: store.directory(old))
    try store.ops.makeDirectory(oldCLI.deletingLastPathComponent())
    try store.ops.writeNewFile(Data("#!/bin/sh\necho onoats 1.8.0\n".utf8), to: oldCLI, mode: 0o755)
    try store.select(store.complete(old, addons: []))

    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    let directory = home.appendingPathComponent("data")
    func launch(_ version: String) -> (FakeSystemOps, RecorderModel, SetupModel) {
        let ops = FakeSystemOps()
        ops.runtimeStore = store
        ops.runtimeRunner = .serial(label: "onoats.harness.replacement-setup")
        ops.checkAnswers = { arguments in
            let installed = store.status(appVersion: version, service: "websocket").installed?.name.version ?? ""
            return checkResult(arguments == ["--version"] ? "onoats \(installed)\n" : modelJSON(cached: true))
        }
        let model = RecorderModel(
            systemOps: ops, userDefaults: defaults, resolveDataDir: { directory }, appVersion: version,
            startPolling: false, installerEnvironment: ["HOME": home.path])
        return (ops, model, SetupModel(model: model, home: home, present: {}))
    }
    let calls = home.appendingPathComponent("control/calls")
    func helperCalls() throws -> [String] {
        try FileManager.default.contentsOfDirectory(atPath: calls.path).filter { $0.hasSuffix(".argv") }.sorted()
    }
    let (_, baseline, _) = launch("1.8.0")
    try require(baseline.canStart, "the old app did not accept its recorder")
    let (ops, model, setup) = launch("1.9.0")
    let (secondOps, second, secondSetup) = launch("1.9.0")
    let update = RuntimeInstallRequest(kind: .update, service: "websocket", installed: baseline.runtimeStatus.installed)
    for (candidateOps, candidate, candidateSetup) in [(ops, model, setup), (secondOps, second, secondSetup)] {
        try require(candidate.startRefusal == .outdated && !candidate.canStart
                    && SetupAction(candidateSetup)?.title == "Update the Runtime", "outdated recorder offered Start")
        candidate.start()
        try require(candidateOps.requests.isEmpty, "Start spawned the old recorder")
        candidateSetup.open()
        pumpMain { candidate.installer.state == .needsConsent(update) }
        try require(candidateSetup.page == .runtime && candidate.installer.state == .needsConsent(update),
                    "the recorder update did not ask for consent")
    }
    setup.windowClosed()
    model.refresh()
    setup.open()
    let callsBeforeConsent = try helperCalls()
    try require(model.installer.state == .needsConsent(update) && callsBeforeConsent.isEmpty,
                "launch, Start or reopening setup ran an installer command")

    let packages = home.appendingPathComponent("control/packages.sh")
    try Data("echo fixture unavailable >&2; exit 1\n".utf8).write(to: packages)
    model.installer.consent()
    try require(model.installer.state == .installing(.preparing) && model.startRefusal == .installing
                && SetupAction(setup)?.title == "Show Progress", "consent did not show progress")
    pumpMain { !model.installer.isInstalling }
    try require(model.installer.state == .failed("fixture unavailable") && setup.page == .runtime
                && model.startRefusal == .outdated && model.runtimeStatus.installed?.name == old,
                "failure did not leave the old recorder and Retry available")
    let failedCalls = try helperCalls()
    try FileManager.default.removeItem(at: packages)
    model.refresh()
    model.start()
    let callsBeforeRetry = try helperCalls()
    try require(!model.installer.isInstalling && ops.requests.isEmpty && callsBeforeRetry == failedCalls,
                "rechecking after failure retried or started the recorder")
    model.installer.retry()
    pumpMain { setup.page == .done && model.canStart }
    try require(model.installer.state == .ready && setup.page == .done && model.canStart
                && model.runtimeStatus.installed?.name.version == "1.9.0", "Retry did not publish a usable recorder")

    let installedCalls = try helperCalls()
    second.refresh()
    secondSetup.open()
    try require(second.canStart && secondSetup.page == .done && second.installer.state == .ready,
                "the second copy kept asking after the recorder it shares was updated")
    let (_, current, currentSetup) = launch("1.9.0")
    try require(current.canStart && SetupAction(currentSetup) == nil,
                "a fresh launch with the same release version asked again")

    defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
    let (explicitOps, explicit, explicitSetup) = launch("1.10.0")
    try require(explicit.canStart && explicit.runtimeStatus.installed?.name.version == "1.9.0"
                && SetupAction(explicitSetup) == nil, "the outdated managed recorder took precedence over cliPath")
    explicit.start()
    let callsAfterExplicitStart = try helperCalls()
    try require(explicitOps.requests.map(\.executable.path) == ["/opt/onoats"] && callsAfterExplicitStart == installedCalls,
                "Start did not use cliPath without installing")
}

/// What follows from the runtime alone: the size an update names, the words in Diagnostics,
/// and a path that the user chose, whether or not anything is there.
@MainActor
private func testRuntimeStateInTheApp(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    for (addons, size) in [([], "0.6 GB"), ([.whisper], "1.4 GB")] as [([RuntimeAddon], String)] {
        let old = InstalledRuntime(name: RuntimeDirectoryName("1.8.0-0000beef")!, addons: addons)
        let world = try SetupWorld(root, "size", config: "[stt]\nservice = \"websocket\"\n", runtime: .outdated(old))
        world.setup.open()
        pumpMain { world.isAsking }
        try require(world.setup.consent[0].contains("about \(size),"), "\(addons): \(world.setup.consent[0])")
    }

    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    for (status, words) in [
        (.notInstalled, "Not installed"), (.outdated(ready), "Made for another version of the app"),
        (.needsAddon(.whisper, ready), "Whisper is not installed"), (.ready(ready), "Ready"),
    ] as [(RuntimeStatus, String)] {
        let world = try SetupWorld(root, "words", runtime: status)
        try require(world.model.installer.state?.summary == words, "\(status): \(String(describing: world.model.installer.state))")
    }
    try require(RuntimeInstallerState.unsupported("x").summary == "This Mac is not supported", "unsupported")

    for executable in [true, false] {
        let world = try SetupWorld(root, "explicit", config: "[stt]\nservice = \"websocket\"\n", runtime: .notInstalled, explicit: true)
        world.ops.executable = executable
        world.model.refresh()
        world.setup.open()
        world.settle()
        // The panel says "Recorder unavailable" when nothing else refuses Start.
        try require(world.model.cliAvailable == executable && world.model.startRefusal == nil
                    && world.model.canStart == executable, "executable \(executable): \(String(describing: world.model.startRefusal))")
        try require(world.setup.page == .done && !world.isAsking, "executable \(executable): \(world.setup.page)")
        let shown = world.shown()
        world.model.sttChoices.pickService("whisper")
        try require(ConfigStore.readValue(section: "stt", key: "service") == "whisper"
                    && world.model.sttChoices.serviceState == .saved && world.shown() == shown,
                    "executable \(executable): the pick waits: \(world.model.sttChoices.serviceState)")
        world.model.refresh()
        try require(world.model.neededInstall == nil, "executable \(executable): an add-on for the user's own CLI")
    }
}

/// While a first install runs: a poll that read the disk before it, and a folder picked in
/// Settings. And a typed key goes nowhere when the install is cancelled.
@MainActor
private func testSetupRaces(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    for key in ["", "dg-secret-9"] {
        let world = try SetupWorld(root, "races", config: "# mine\n")
        let (setup, model) = (world.setup, world.model)
        let link = try world.linkHome()
        defer { try? FileManager.default.removeItem(at: link) }
        let control = world.home.appendingPathComponent("control")
        try world.command("""
            echo "$@" >> "$control/commands"
            case "$1" in deepgram-key) cat > /dev/null; echo saved ;; *) echo "onoats 1.9.0" ;; esac
            """)
        try world.step("packages", "touch \"$control/waiting\"; while [ ! -f \"$control/go\" ]; do sleep 0.02; done")
        try world.next(to: .storage)
        try world.next(to: .speech)
        setup.choices!.pickService("deepgram")
        setup.choices!.keyField = key
        try world.next(to: .runtime)
        try require(setup.consent[0].contains("about 0.6 GB,"), "\(setup.consent[0])")
        model.installer.consent()
        let waiting = control.appendingPathComponent("waiting").path
        pumpMain { FileManager.default.fileExists(atPath: waiting) }
        func commands() -> String {
            (try? String(contentsOf: control.appendingPathComponent("commands"), encoding: .utf8)) ?? ""
        }
        if !key.isEmpty {
            model.installer.cancel()
            pumpMain { !model.installer.isInstalling }
            world.settle()
            try require(world.config == "# mine\n" && commands().isEmpty && setup.page == .speech,
                        "Cancel: \(setup.page) \(commands()) \(world.config)")
            continue
        }
        let stale = GatedRefreshReader(pidText: nil)
        world.ops.readOffMain(stale.reader, on: .concurrent)
        model.refreshInBackground()
        try require(waitUntil(5) { stale.entered }, "the poll never started")
        try ConfigStore.writeValue(section: "storage", key: "data_dir", value: "/picked")
        try Data().write(to: control.appendingPathComponent("go"))
        pumpMain { setup.page == .finish }
        guard case .ready = model.runtimeStatus else { throw HarnessFailure(description: "\(model.runtimeStatus)") }
        stale.gate.signal()
        try require(waitUntil(5) { stale.done }, "the poll never finished")
        world.settle()
        guard case .ready = model.runtimeStatus else {
            throw HarnessFailure(description: "a poll from before the install was applied: \(model.runtimeStatus)")
        }
        try require(ConfigStore.readValue(section: "storage", key: "data_dir") == "/picked"
                    && ConfigStore.readValue(section: "stt", key: "service") == "deepgram", world.config)
        // No key was typed, so one that is saved already stays.
        try require(setup.finishing == [.key] && !commands().contains("deepgram-key set"), commands())
    }
}

/// What a user typed or had set before, on the ways through the setup that lost it.
@MainActor
private func testSetupAnswersThatMustNotBeLost(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    let all = "[storage]\ndata_dir = \"/x\"\n[stt]\nlanguage = \"en\"\n"

    // A toolbar with no models shows the address fields, so what is typed there counts.
    let ready = ToolbarModel(id: "a", state: "ready", host: "127.0.0.1", port: 10065, apiStartAvailable: false)
    for (list, saves) in [
        (ToolbarListResult.unavailable(.notRunning), true), (.models([]), true), (.models([ready]), false),
    ] {
        let world = try SetupWorld(
            root, "address", config: all + "service = \"websocket\"\ndiarization = false\n", toolbar: list)
        try world.next(to: .speech)
        let choices = world.setup.choices!
        choices.refreshToolbar()
        pumpMain { choices.toolbar != .loading }
        (choices.manualHost, choices.manualPort) = ("127.0.0.1", "9000")
        try world.next(to: .runtime)
        guard case .needsConsent(let request) = world.model.installer.state else { throw HarnessFailure(description: "no question") }
        let keys = Set(request.config.flatMap(\.edits).map(\.key))
        try require(keys.isSuperset(of: ["ws_host", "ws_port"]) == saves, "\(list): \(keys)")
    }

    // Leaving the permissions step, which Settings opens on any Mac.
    let runtime = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    for (status, page) in [
        (.ready(runtime), .done), (.notInstalled, .start), (.outdated(runtime), .runtime),
    ] as [(RuntimeStatus, SetupModel.Page)] {
        let world = try SetupWorld(root, "leaving", config: "[stt]\nservice = \"websocket\"\n", runtime: status)
        world.setup.openPermissions()
        try world.next(to: page)
        world.setup.cancel()
    }

    // Skip while the test runs: its capturer still ends then, and hides no install.
    struct Listens: SttCommandRunning {
        func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
            var spec = spec
            spec.executable = URL(fileURLWithPath: "/bin/sh")
            spec.arguments = ["-c", "while :; do echo LEVEL 0.5 0.5; sleep 0.1; done"]
            return try SessionCommandRunner().start(spec)
        }
    }
    for (status, page) in [(.ready(runtime), .done), (.notInstalled, .start)] as [(RuntimeStatus, SetupModel.Page)] {
        let world = try SetupWorld(root, "skipping", config: "[stt]\nservice = \"websocket\"\n", runtime: status)
        world.model.sttCommandRunner = Listens()
        world.setup.openPermissions()
        world.model.permissions.start()
        pumpMain { world.model.permissions.phase == .testing }
        world.setup.open()
        try require(world.setup.page == .permissions, "Show the Test: \(world.setup.page)")
        world.setup.next()
        try require(world.model.permissions.isRunning && world.setup.page == page, "\(status): \(world.setup.page)")
        if page == .start {
            world.setup.next()
            try require(world.setup.page != .done, "Continue during the end of the test")
        }
        pumpMain { !world.model.permissions.isRunning }
    }

    // A settings file that cannot be read stops the setup before any question.
    do {
        let world = try SetupWorld(root, "unreadable", config: "[stt]\nlanguage = \"de\"\n")
        try Data([0xFF, 0xFE, 0x00]).write(to: ConfigStore.configURL)
        world.setup.next()
        world.settle()
        try require(world.setup.page == .start && world.setup.configProblem != nil, "\(world.setup.page)")
        try writeSttConfig("service = \"websocket\"")
        try world.next(to: .storage)
        try require(world.setup.configProblem == nil && !world.setup.parts.contains(.service), "the repaired file was not read")
    }

    // Nor does one that can be read and not changed: every form that `writeValues` refuses.
    for text in ["stt = { service = \"deepgram\" }\n", "storage = { data_dir = \"/x\" }\n[stt]\nservice = \"websocket\"\n"] {
        let world = try SetupWorld(root, "inline", config: text)
        world.setup.next()
        world.settle()
        try require(world.setup.page == .start && world.setup.configProblem?.contains("one line") == true,
                    "\(text): \(world.setup.page), \(String(describing: world.setup.configProblem))")
    }

    // A linked file in a folder that cannot be changed (a dotfile manager): refused before the
    // questions if setup has something to write, and fine if every key is there.
    for complete in [false, true] {
        let world = try SetupWorld(root, "readonly")
        let store = world.home.appendingPathComponent("store")
        let file = store.appendingPathComponent("config.toml")
        try FileManager.default.createDirectory(at: store, withIntermediateDirectories: true)
        try Data(("[stt]\nservice = \"websocket\"\nlanguage = \"en\"\n"
            + (complete ? "[storage]\ndata_dir = \"/x\"\n" : "")).utf8).write(to: file)
        try FileManager.default.createDirectory(
            at: ConfigStore.configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? FileManager.default.removeItem(at: ConfigStore.configURL)
        try FileManager.default.createSymbolicLink(at: ConfigStore.configURL, withDestinationURL: file)
        chmod(store.path, 0o555)
        defer {
            chmod(store.path, 0o755)
            try? FileManager.default.removeItem(at: ConfigStore.configURL)
        }
        world.setup.open()
        world.setup.next()
        world.settle()
        try require((world.setup.page == .start) == !complete
                    && (world.setup.configProblem?.contains("read-only") == true) == !complete,
                    "complete \(complete): \(world.setup.page), \(String(describing: world.setup.configProblem))")
        // Nor may the last question lead to an install that cannot save its answer.
        guard complete else { continue }
        try world.next(to: .speech)
        world.setup.next()
        world.settle()
        try require(world.isAsking && world.setup.configProblem == nil, "nothing to save: \(world.setup.page)")
        world.setup.cancel()
        world.setup.choices!.setSpeakerLabels(true)
        world.setup.next()
        world.settle()
        try require(world.setup.page == .speech && world.setup.configProblem?.contains("read-only") == true,
                    "labels: \(world.setup.page)")
        world.setup.choices!.setSpeakerLabels(false)
        world.setup.choices!.pickService("websocket")
        world.setup.choices!.manualHost = "localhost"
        world.setup.choices!.manualPort = "8766"
        world.setup.next()
        world.settle()
        try require(world.setup.page == .speech && world.setup.configProblem?.contains("read-only") == true,
                    "address: \(world.setup.page)")
    }

    // A pick in Settings changes `[stt]` only, so another section does not stop it.
    do {
        let bare = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
        let world = try SetupWorld(
            root, "inline", config: "storage = { data_dir = \"/x\" }\n[stt]\nservice = \"websocket\"\n",
            runtime: .ready(bare))
        world.model.sttChoices.pickService("whisper")
        world.settle()
        try require(world.setup.configProblem == nil && world.isAsking, "the add-on: \(world.setup.page)")
    }

    // A question that nothing needs any more is not what the window opens with.
    for permissions in [false, true] {
        let world = try SetupWorld(
            root, "stale", config: "[stt]\nservice = \"whisper\"\n", runtime: .needsAddon(.whisper, runtime))
        world.setup.open()
        pumpMain { world.isAsking }
        world.setup.windowClosed()
        try require(world.isAsking, "closing the window answered the panel's question")
        world.setup.open()
        try require(world.isAsking && world.setup.page == .runtime, "still needed")
        try writeSttConfig("service = \"websocket\"")
        world.ops.runtime = .ready(runtime)
        world.model.refresh()
        if permissions { world.setup.openPermissions() } else { world.setup.open() }
        try require(!world.isAsking && world.setup.page == (permissions ? .permissions : .done), "\(world.setup.page)")
    }

    // What the environment decides is not asked.
    for (environment, part) in [
        (["STT_LANGUAGE": "de"], .language), (["STT_WS_LANGUAGE": "de"], .language),
        (["ONOATS_DIARIZATION": "1"], .labels), (["ONOATS_DIARIZATION": "0"], .labels),
    ] as [([String: String], SttChoiceParts)] {
        let world = try SetupWorld(root, "environment", environment: environment)
        try require(!world.setup.parts.contains(part), "\(environment)")
        try require(world.setup.usesLabels == (environment["ONOATS_DIARIZATION"] == "1"), "\(environment): labels")
    }

    // Speaker labels that are on already need their model too.
    let world = try SetupWorld(root, "labels", config: all + "service = \"deepgram\"\ndiarization = true\n")
    let link = try world.linkHome()
    defer { try? FileManager.default.removeItem(at: link) }
    try world.command("""
        echo "$@" >> "$control/commands"
        case "$1 $2" in
          "deepgram-key status") echo none ;;
          "diarizer status") if [ -f "$control/model" ]; then c=true; else c=false; fi
            echo "{\\"schema\\":1,\\"repo_id\\":\\"r\\",\\"cached\\":$c,\\"extra_installed\\":true}" ;;
          "diarizer download") [ ! -f "$control/fails.sh" ] || exit 1; touch "$control/model" ;;
          *) echo "onoats 1.9.0" ;;
        esac
        """)
    try world.next(to: .speech)
    try world.next(to: .runtime)
    try require(world.setup.consent.joined().contains("199 MB"), "\(world.setup.consent)")
    world.model.installer.consent()
    pumpMain { world.setup.page == .finish }
    try require(world.setup.finishing.contains(.labels), "\(world.setup.finishing)")
    // It ended behind a window that `present` never opened here; opening it is enough.
    world.setup.windowClosed()
    // Text in the key field is saved by Continue, which stays to show the answer.
    let live = world.model.sttChoices
    pumpMain { !live.keyState.isBusy }
    live.keyField = "typed-late"
    world.setup.next()
    try require(world.setup.page == .finish && live.keyField.isEmpty && live.keyState.isBusy, "\(world.setup.page), \(live.keyState)")
    pumpMain { !live.keyState.isBusy }
    pumpMain { world.model.sttChoices.labelsState == .saved }
    let commands = (try? String(contentsOf: world.home.appendingPathComponent("control/commands"), encoding: .utf8)) ?? ""
    try require(world.model.sttChoices.labelsState == .saved && commands.contains("diarizer download"),
                "\(world.model.sttChoices.labelsState): \(commands)")
    try require(commands.contains("deepgram-key set"), commands)

    // The setting is on: a download that failed must not say that it is off.
    try FileManager.default.removeItem(at: world.home.appendingPathComponent("control/model"))
    try world.step("fails", "")
    live.setSpeakerLabels(true)
    pumpMain { !live.labelsState.isBusy }
    guard case .failed(let reason) = live.labelsState, live.speakerLabels, reason.hasSuffix(SttChoicesModel.labelsStillOn)
    else { throw HarnessFailure(description: "a failed download: \(live.labelsState)") }
}

/// An install that ends behind a closed window leaves a way to its last steps.
@MainActor
private func testUnseenStepsAreOffered(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    for closes in [false, true] {
        let world = try SetupWorld(root, "unseen", config: "[storage]\ndata_dir = \"/x\"\n[stt]\nservice = \"websocket\"\nlanguage = \"en\"\ndiarization = false\nws_port = \"1\"\n")
        let link = try world.linkHome()
        defer { try? FileManager.default.removeItem(at: link) }
        try world.next(to: .runtime)
        world.model.installer.consent()
        if closes { world.setup.windowClosed() }
        pumpMain { world.setup.page == .permissions && world.model.startRefusal == nil }
        let title = SetupAction(world.setup)?.title
        try require(title == (closes ? "Continue Setup" : nil), "closes \(closes): \(String(describing: title))")
        world.setup.open()
        try require(world.setup.page == .permissions && SetupAction(world.setup) == nil, "closes \(closes): seen")
    }
}

/// Between the settings and `current`, no child runs, but the install is not over.
@MainActor
private func testQuitWaitsForAPublishingInstall(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    let world = try SetupWorld(root, "quit", config: "[storage]\ndata_dir = \"/x\"\n[stt]\nservice = \"websocket\"\nlanguage = \"en\"\ndiarization = false\nws_port = \"1\"\n")
    let model = world.model
    try world.next(to: .runtime)
    var quit = false
    let phases = model.installer.objectWillChange.sink { _ in
        DispatchQueue.main.async {
            MainActor.assumeIsolated {
                guard model.installer.isPublishing, !quit else { return }
                quit = true
                model.quitApp()
            }
        }
    }
    defer { phases.cancel() }
    model.installer.consent()
    var early = false
    pumpMain {
        if world.ops.applicationTerminations > 0, model.installer.isPublishing { early = true }
        return !model.installer.isInstalling
    }
    try require(quit && !early, "Quit during the publish: asked \(quit), ended early \(early)")
    guard case .ready = world.store.status(appVersion: "1.9.0", service: "websocket") else {
        throw HarnessFailure(description: "Quit left \(world.store.status(appVersion: "1.9.0", service: "websocket"))")
    }
}

/// The Whisper download, from "not downloaded" to a Start that is allowed, or not.
@MainActor
private func testModelDownloadAllowsStart(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    struct Ends: SttCommandRunning {
        let status: Int32
        final class Done: SttRunningCommand, @unchecked Sendable {
            let status: Int32
            init(_ status: Int32) { self.status = status }
            func wait() -> SessionResult { checkResult("", status: status) }
            func cancel() {}
        }
        func start(_ spec: SessionSpec) throws -> any SttRunningCommand { Done(status) }
    }
    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [.whisper])
    for status in [Int32(0), 1] {
        let world = try SetupWorld(root, "download", config: "[stt]\nservice = \"whisper\"\n", runtime: .ready(ready))
        let (ops, model) = (world.ops, world.model)
        var cached = false
        ops.checkAnswers = { checkResult($0 == ["--version"] ? "onoats 1.9.0\n" : modelJSON(cached: cached)) }
        model.recheckCommandLine()
        try require(model.startRefusal == .modelMissing, "\(String(describing: model.startRefusal))")
        let background = ManualSerialRunner()
        ops.readOffMain(ops.backgroundReader, on: background.background)
        model.sttCommandRunner = Ends(status: status)
        model.modelDownload.start()
        try require(background.count == 1, "the model download did not queue one command")
        try requirePreparedUpdateBlocked(model, ops, "model download")
        try require(model.modelDownload.state.isBusy, "guarded Quit cancelled the download")
        cached = status == 0
        background.runNext()
        pumpMain { !model.modelDownload.state.isBusy }
        world.settle()
        try require(model.canStart == (status == 0), "exit \(status): \(String(describing: model.startRefusal))")
    }
}

/// A first install with Deepgram and speaker labels, from the first page to the last.
@MainActor
private func testSetupFirstInstall(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    let world = try SetupWorld(root, "first", config: "# mine\n")
    let (setup, model) = (world.setup, world.model)
    let link = try world.linkHome()
    defer { try? FileManager.default.removeItem(at: link) }
    try world.command("""
        case "$1 $2" in
          "deepgram-key set") cat > "$control/key"; echo "$@" > "$control/key.argv"
            ls "$(dirname "$0")/../../.complete" > "$control/key.complete"
            exit "$(cat "$control/key.exit")" ;;
          "deepgram-key status") echo none ;;
          "diarizer status") if [ -f "$control/model" ]; then c=true; else c=false; fi
            echo "{\\"schema\\":1,\\"repo_id\\":\\"r\\",\\"cached\\":$c,\\"extra_installed\\":true}" ;;
          "diarizer download") touch "$control/model" ;;
          *) echo "onoats 1.9.0" ;;
        esac
        """)
    let control = world.home.appendingPathComponent("control")
    try Data("4".utf8).write(to: control.appendingPathComponent("key.exit"))

    try world.next(to: .storage)
    try require(setup.folder == world.home.appendingPathComponent("onoats-transcripts", isDirectory: true),
                "\(setup.folder)")
    setup.folder = world.home.appendingPathComponent("my \"notes\"")
    try world.next(to: .speech)
    let choices = setup.choices!
    // The Mac's language follows the service until the user picks one.
    try require(choices.service == "whisper" && choices.language == "de", "\(choices.language)")
    choices.pickService("deepgram")
    choices.pickLanguage("fr")
    choices.pickService("websocket")
    choices.pickService("deepgram")
    try require(choices.language == "fr", "the picked language was replaced: \(choices.language)")
    choices.setSpeakerLabels(true)
    choices.keyField = "dg-secret-123"
    // Close, open, go back and forth: the answers stay, and nothing is written.
    setup.windowClosed()
    setup.open()
    setup.back()
    setup.back()
    setup.windowClosed()
    setup.open()
    try require(setup.page == .start && setup.choices === choices, "reopening lost the answers")
    try world.next(to: .storage)
    try world.next(to: .speech)
    try world.next(to: .runtime)
    try require(choices.keyField.isEmpty && setup.usesLabels, "the key stayed in its field")
    // Back: the page reads its state again when it shows, and there is no `onoats` to ask.
    setup.cancel()
    choices.refresh()
    try require(setup.page == .speech && choices.keyState == .held && choices.keySaved == true,
                "the entered key does not show: \(String(describing: choices.keySaved))")
    try world.next(to: .runtime)
    try require(setup.consent.joined().contains("199 MB") && setup.consent.joined().contains("api.deepgram.com"),
                "\(setup.consent)")
    setup.windowClosed()
    try require(world.isAsking, "closing the window answered a first install")
    try require(world.config == "# mine\n" && !FileManager.default.fileExists(atPath: world.store.root.path),
                "written before the consent")

    // A failed install writes no choice; Retry goes on from there.
    try world.step("packages", "echo no network >&2; exit 1")
    model.installer.consent()
    pumpMain { !model.installer.isInstalling }
    guard case .failed = model.installer.state else {
        throw HarnessFailure(description: "\(String(describing: model.installer.state))")
    }
    try require(setup.page == .runtime && world.config == "# mine\n", "a failed install")
    try require(!FileManager.default.fileExists(atPath: control.appendingPathComponent("key.argv").path),
                "a failed install handed the key over")
    try world.step("packages", nil)
    model.installer.retry()
    pumpMain { setup.page == .finish }
    try require(setup.page == .finish && setup.finishing == [.key, .labels] && !setup.offersModel,
                "\(setup.page) \(setup.finishing)")
    let folder = ConfigStore.readValue(section: "storage", key: "data_dir")
    try require(folder == world.home.appendingPathComponent("my \"notes\"").path, "\(String(describing: folder))")
    try require(ConfigStore.readValue(section: "stt", key: "service") == "deepgram"
                && ConfigStore.readValue(section: "stt", key: "language") == "fr", world.config)

    // The key goes over standard input only; one that could not be checked is asked about.
    let live = model.sttChoices
    pumpMain { !live.keyState.isBusy && !live.labelsState.isBusy }
    guard case .notChecked = live.keyState else { throw HarnessFailure(description: "\(live.keyState)") }
    func read(_ name: String) -> String {
        (try? String(contentsOf: control.appendingPathComponent(name), encoding: .utf8)) ?? ""
    }
    try require(read("key").contains("dg-secret-123") && !read("key.argv").contains("dg-secret"), read("key.argv"))
    try require(!world.config.contains("dg-secret"), "the key is in config.toml")
    try require(read("key.complete").contains("/current/"), "the key went out before the install was published")
    // Refused: the field is back, and the runtime stays ready.
    try Data("3".utf8).write(to: control.appendingPathComponent("key.exit"))
    live.checkKeyAgain()
    pumpMain { !live.keyState.isBusy }
    guard case .rejected = live.keyState, case .ready = model.runtimeStatus else {
        throw HarnessFailure(description: "\(live.keyState) \(model.runtimeStatus)")
    }
    try Data("4".utf8).write(to: control.appendingPathComponent("key.exit"))
    live.keyField = "dg-secret-124"
    live.saveKey()
    pumpMain { !live.keyState.isBusy }
    try Data("0".utf8).write(to: control.appendingPathComponent("key.exit"))
    live.checkKeyAgain()
    pumpMain { !live.keyState.isBusy }
    try require(live.keyState == .saved && !read("key.argv").contains("skip"), "\(live.keyState)")
    try require(live.labelsState == .saved
                && ConfigStore.readValue(section: "stt", key: "diarization") == "true", "\(live.labelsState)")
    setup.next()
    try require(setup.page == .permissions, "\(setup.page)")
    setup.next()
    try require(setup.page == .done && !model.permissions.isRunning, "\(setup.page)")
}

/// Settings picks Whisper on a runtime without it: what each way out leaves behind.
@MainActor
private func testSettingsPickInstallsTheAddon(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    let world = try SetupWorld(root, "add-on", config: "[storage]\ndata_dir = \"/x\"\n[stt]\nservice = \"websocket\"\nlanguage = \"en\"\ndiarization = false\nws_port = \"1\"\n")
    let (setup, model) = (world.setup, world.model)
    try world.next(to: .runtime)
    model.installer.consent()
    pumpMain { setup.page == .permissions }
    try require(model.runtimeStatus.installed?.addons == [], "\(model.runtimeStatus)")
    let live = model.sttChoices
    func service() -> String? { ConfigStore.readValue(section: "stt", key: "service") }
    func pick() { live.pickService("whisper") }

    // Closed while the Mac is still being checked: the late answer moves nothing.
    pick()
    try require(live.serviceState == .saving && setup.kind == .addon, "\(live.serviceState)")
    setup.windowClosed()
    world.settle()
    try require(live.serviceState == .idle && setup.page == .start && !world.isAsking,
                "\(live.serviceState) \(setup.page)")

    // Closed at the question. This pick comes while the check of a closed one still runs.
    pick()
    setup.windowClosed()
    pick()
    pumpMain { world.isAsking }
    try require(world.isAsking, "a pick during the check is lost: \(live.serviceState) \(setup.page)")
    try require(setup.consent.joined().contains("Whisper, about 1.6 GB"), "\(setup.consent)")
    live.pickService("deepgram")
    try require(service() == "deepgram" && !world.isAsking && setup.page == .done, "another service answers the question with no")
    live.pickService("websocket")
    setup.windowClosed()
    try require(live.serviceState == .saved && !world.isAsking && service() == "websocket", "\(live.serviceState)")

    // Back and Continue still mean Whisper; a failure is said, and Retry saves the pick.
    pick()
    pumpMain { world.isAsking }
    setup.cancel()
    try require(live.serviceState == .idle && setup.page == .start, "Back")
    try world.next(to: .runtime)
    guard case .needsConsent(let request) = model.installer.state, request.addons == [.whisper] else {
        throw HarnessFailure(description: "\(String(describing: model.installer.state))")
    }
    try world.step("packages", "exit 1")
    model.installer.consent()
    pumpMain { !model.installer.isInstalling }
    guard case .failed = live.serviceState else { throw HarnessFailure(description: "\(live.serviceState)") }
    live.refresh()
    try require(live.serviceState == .idle, "Settings opened again shows an old refusal")
    try require(service() == "websocket" && live.service == "websocket", "a failed add-on changed the service")
    try world.step("packages", nil)
    model.installer.retry()
    pumpMain { setup.page == .finish }
    try require(service() == "whisper" && live.service == "whisper" && live.serviceState == .saved,
                "\(String(describing: service())) \(live.serviceState)")
    try require(setup.offersModel && model.runtimeStatus.installed?.addons == [.whisper], "\(model.runtimeStatus)")
    try require(ConfigStore.readValue(section: "stt", key: "ws_port") == "1", world.config)
    setup.next()

    // The add-on is there now, so a later pick is written at once.
    try testSettingsPickReplacesALeftover(root)
    let shown = world.shown()
    live.pickService("websocket")
    pick()
    try require(service() == "whisper" && world.shown() == shown, "an install that nothing needs")
}

/// A pick while the question or the failure of another one is still there, with the window
/// open or closed, and every pick while an install runs.
@MainActor
private func testSettingsPickReplacesALeftover(_ root: URL) throws {
    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    let config = "[storage]\ndata_dir = \"/x\"\n[stt]\nservice = \"websocket\"\nlanguage = \"en\"\ndiarization = false\nws_port = \"1\"\n"
    for closes in [false, true] {
        let world = try SetupWorld(root, "leftover", config: config)
        let (setup, installer, live) = (world.setup, world.model.installer, world.model.sttChoices)
        try world.next(to: .runtime)
        installer.consent()
        pumpMain { setup.page == .permissions }
        setup.next()
        try world.step("packages", "exit 1")
        live.pickService("whisper")
        pumpMain { world.isAsking }
        // Again at the question: the first pick's end must not take the second's place.
        live.pickService("whisper")
        try require(live.serviceState == .saving, "closes \(closes), again: \(live.serviceState)")
        pumpMain { world.isAsking }
        installer.consent()
        // Whatever is picked now would be overwritten at the end.
        for service in ["deepgram", "whisper"] {
            live.pickService(service)
            try require(live.serviceState == .failed(StartRefusal.installing.message)
                        && ConfigStore.readValue(section: "stt", key: "service") == "websocket",
                        "closes \(closes), \(service): \(live.serviceState)")
        }
        pumpMain { !installer.isInstalling }
        guard case .failed = installer.state else { throw HarnessFailure(description: "\(String(describing: installer.state))") }
        if closes { setup.windowClosed() }
        try world.step("packages", nil)
        live.pickService("whisper")
        pumpMain { world.isAsking }
        try require(world.isAsking && live.serviceState == .saving, "closes \(closes), after a failure: \(live.serviceState)")
        installer.consent()
        pumpMain { setup.page == .finish }
        try require(live.serviceState == .saved && ConfigStore.readValue(section: "stt", key: "service") == "whisper",
                    "closes \(closes): \(live.serviceState)")
    }
    // Another service takes the place of a question or a failure: Retry must not bring
    // the first one back.
    for (failed, closes) in [(true, false), (true, true), (false, false)] {
        let world = try SetupWorld(root, "leftover", config: config)
        let (setup, installer, live) = (world.setup, world.model.installer, world.model.sttChoices)
        try world.next(to: .runtime)
        installer.consent()
        pumpMain { setup.page == .permissions }
        setup.next()
        try world.step("packages", "exit 1")
        live.pickService("whisper")
        pumpMain { world.isAsking }
        if failed {
            installer.consent()
            pumpMain { !installer.isInstalling }
        }
        if closes { setup.windowClosed() }
        try world.step("packages", nil)
        live.pickService("deepgram")
        try require(live.serviceState == .saved && setup.page == .done, "failed \(failed): \(live.serviceState), \(setup.page)")
        installer.retry()
        installer.consent()
        setup.next()
        world.settle()
        try require(!installer.isInstalling && ConfigStore.readValue(section: "stt", key: "service") == "deepgram",
                    "failed \(failed), closes \(closes): the first pick came back")
    }
    // A first install is not replaced, also when another copy of the app has installed the
    // runtime meanwhile; its window comes to the front.
    let world = try SetupWorld(root, "leftover", config: "[stt]\nservice = \"websocket\"\n", runtime: .notInstalled)
    try world.next(to: .storage)
    world.ops.runtime = .ready(ready)
    world.model.refresh()
    let shown = world.shown()
    world.model.sttChoices.pickService("whisper")
    guard case .failed = world.model.sttChoices.serviceState else {
        throw HarnessFailure(description: "a first install was replaced: \(world.model.sttChoices.serviceState)")
    }
    try require(world.shown() == shown + 1 && world.setup.page == .storage, "\(world.setup.page)")
}

/// `LEVEL` lines and other text.
private func testLevelReadings() throws {
    for (line, mic, system) in [
        ("LEVEL 0.0000 1.0000", .level(0), .level(1)), ("LEVEL refused 0.2500", .refused, .level(0.25)),
        ("LEVEL 0.2500 failed", .level(0.25), .failed), ("LEVEL failed failed", .failed, .failed),
        ("LEVEL refused failed", .refused, .failed),
    ] as [(String, LevelReading.Side, LevelReading.Side)] {
        let reading = LevelReading(line)
        try require(reading?.mic == mic && reading?.system == system, "\(line): \(String(describing: reading))")
    }
    for line in [
        "", "LEVEL", "LEVEL 0.1", "LEVEL 0.1 ", "LEVEL  0.1 0.1", "LEVEL 0.1 0.1 0.1", " LEVEL 0.1 0.1", "level 0.1 0.1",
        "LEVEL 1.0001 0.1", "LEVEL -0.1 0.1", "LEVEL nan 0.1", "LEVEL inf 0.1", "LEVEL 1e-1 0.1", "LEVEL 0x0 0.1",
        "LEVEL 0,1 0.1", "LEVEL . 0.1", "LEVEL 0.1 refused", "LEVEL Refused 0.1", "LEVEL ٠ 0.1", "LEVEL 0.1 0.1\r",
    ] {
        try require(LevelReading(line) == nil, "\(line.debugDescription) was read")
    }
}

/// A capturer that a test feeds by hand.
private final class FakeCapturer: SttCommandRunning, SttRunningCommand, @unchecked Sendable {
    private let ended = DispatchSemaphore(value: 0)
    private let lock = NSLock()
    private var cancels = 0
    private var handler: (@Sendable (String) -> Void)?
    let fails: Bool
    /// The capturer ends when it is told to, as the real one does.
    let obeys: Bool
    init(fails: Bool = false, obeys: Bool = true) { (self.fails, self.obeys) = (fails, obeys) }

    var spec: SessionSpec?
    var isStarted: Bool { lock.withLock { handler != nil } }
    var cancelCount: Int { lock.withLock { cancels } }
    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        if fails { throw SessionSpawnError.failed("spawn", 2) }
        guard case .lines(let handler) = spec.output else { throw HarnessFailure(description: "no lines") }
        lock.withLock { (self.spec, self.handler) = (spec, handler) }
        return self
    }
    func say(_ line: String) { lock.withLock { handler }?(line) }
    func exit() { ended.signal() }
    func wait() -> SessionResult {
        ended.wait()
        return checkResult("")
    }
    func cancel() {
        lock.withLock { cancels += 1 }
        if obeys { exit() }
    }
}

/// How a run ends x when: what the step shows, and that the capturer is told to end.
@MainActor
private func testPermissionsStepStateSpace() throws {
    final class Handle: PollHandle {
        var isCancelled = false
        func cancel() { isCancelled = true }
    }
    @MainActor final class World {
        var free: Bool? = true
        var installing = false
        var sounds = 0
        var timers: [(TimeInterval, @MainActor () -> Void, Handle)] = []
        var capturer = FakeCapturer()
        let gate = AdmissionGate()
        lazy var model = PermissionsModel(
            host: .init(
                isRecorderFree: { self.free }, isInstalling: { self.installing }, capturerPath: { "/capturer" },
                schedule: { interval, action in
                    let handle = Handle()
                    self.timers.append((interval, action, handle))
                    return handle
                },
                playSound: { self.sounds += 1 }),
            admission: gate, runner: { self.capturer })
        func begin() throws {
            model.start()
            pumpMain { self.capturer.isStarted }
            try require(model.isRunning && model.phase == .waiting, "\(model.phase)")
        }
        func say(_ line: String, _ count: Int = 1) {
            for _ in 0..<count { capturer.say(line) }
            RunLoop.main.run(until: Date().addingTimeInterval(0.02))
        }
        func end() throws {
            pumpMain { !self.model.isRunning }
            try require(!model.isRunning, "still running")
        }
    }

    // What refuses it.
    for (free, installing, allowed) in [(true, false, true), (true, true, false), (false, false, false), (nil, false, false)] as [(Bool?, Bool, Bool)] {
        let world = World()
        (world.free, world.installing) = (free, installing)
        try require((world.model.refusal == nil) == allowed, "\(String(describing: free)) \(installing)")
        world.model.start()
        try require(world.model.isRunning == allowed, "\(String(describing: free)) \(installing): started")
        if allowed {
            pumpMain { world.capturer.isStarted }
            world.model.stop()
            try world.end()
        }
    }

    // Both sides of each constant.
    let count = PermissionsModel.heardReadings
    for (line, readings, verdict) in [
        ("LEVEL 0.0030 0.0030", count + 5, .silent), ("LEVEL 0.0031 0.0031", count - 1, .silent),
        ("LEVEL 0.0031 0.0031", count, .heard),
    ] as [(String, Int, PermissionsModel.Side.Verdict)] {
        let world = World()
        try world.begin()
        try require(world.timers.isEmpty && world.sounds == 0, "timed before the first reading")
        world.say("noise")
        try require(world.model.phase == .waiting, "text counted as a reading")
        world.say(line, readings)
        try require(world.model.phase == .testing && world.sounds == 1 && world.timers.count == 1, "\(world.model.phase)")
        try require(world.capturer.spec?.arguments == ["--levels"], "\(String(describing: world.capturer.spec))")
        try require(Set(world.capturer.spec!.environment.keys) == ["HOME", "PATH", "LANG"], "the environment")
        world.timers[0].1()
        try world.end()
        try require(world.model.phase == .done && world.model.mic.verdict == verdict
                    && world.model.system.verdict == verdict && world.capturer.cancelCount == 1, "\(line) x \(readings)")
        try require(world.model.passed == (verdict == .heard) && world.model.misses == (verdict == .heard ? 0 : 1), "\(world.model.misses)")
    }

    // One side with a problem leaves the other alone. A second miss is counted, a pass ends the row.
    let world = World()
    for (line, mic, system, misses) in [
        ("LEVEL refused 0.5", .refused, .heard, 1), ("LEVEL 0.5 failed", .heard, .failed, 2), ("LEVEL 0.5 0.5", .heard, .heard, 0),
    ] as [(String, PermissionsModel.Side.Verdict, PermissionsModel.Side.Verdict, Int)] {
        world.capturer = FakeCapturer()
        try world.begin()
        world.say(line, count)
        world.timers.last!.1()
        try world.end()
        try require(world.model.mic.verdict == mic && world.model.system.verdict == system
                    && world.model.misses == misses, "\(line): \(world.model.mic) \(world.model.system)")
    }

    // Every other end, before and after the first reading.
    enum End: CaseIterable { case exits, stop, recorder, poll }
    for end in End.allCases {
        for hasReading in [false, true] {
            let label = "\(end), \(hasReading ? "with" : "without") a reading"
            let world = World()
            world.capturer = FakeCapturer(obeys: false)
            try world.begin()
            if hasReading { world.say("LEVEL 0.5 0.5", count) }
            switch end {
            case .exits: break
            case .stop: world.model.stop()
            case .recorder:
                world.free = false
                world.say("LEVEL 0.5 0.5")
            case .poll:
                // The app's poll sees the recorder, also while there are no readings.
                world.model.noteRecorder()
                world.free = nil
                world.model.noteRecorder()
                try require(world.capturer.cancelCount == 0, "\(label): ended for no recorder")
                world.free = false
                world.model.noteRecorder()
            }
            if end != .exits {
                try require(world.capturer.cancelCount == 1 && world.model.phase == .ask, "\(label): \(world.model.phase)")
                // It has not ended yet: Start stays refused, and late lines count for nothing.
                try require(world.model.isRunning, "\(label): over before the capturer ended")
                world.model.stop()
                world.model.start()
                world.say("LEVEL 0.5 0.5")
                try require(world.model.phase == .ask && world.capturer.cancelCount == 1, "\(label): \(world.model.phase)")
            }
            world.capturer.exit()
            try world.end()
            switch (end, hasReading) {
            case (.exits, true): try require(world.model.phase == .done, "\(label): \(world.model.phase)")
            case (.exits, false):
                guard case .failed = world.model.phase else { throw HarnessFailure(description: "\(label): \(world.model.phase)") }
            default: try require(world.model.phase == .ask && world.model.misses == 0, "\(label): \(world.model.phase)")
            }
            try require(world.timers.allSatisfy { $0.2.isCancelled }, "\(label): a timer is left")
            // A timer that fires anyway belongs to no later run.
            let old = world.timers
            world.free = true
            world.capturer = FakeCapturer()
            try world.begin()
            for timer in old { timer.1() }
            try require(world.capturer.cancelCount == 0, "\(label): an old timer ended the next run")
            world.model.stop()
            try world.end()
        }
    }

    // It cannot start.
    let broken = World()
    broken.capturer = FakeCapturer(fails: true)
    broken.model.start()
    try broken.end()
    guard case .failed = broken.model.phase else { throw HarnessFailure(description: "\(broken.model.phase)") }
    let quitting = World()
    quitting.gate.close()
    quitting.model.start()
    try require(quitting.model.phase == .failed("The app is quitting.") && !quitting.model.isRunning, "\(quitting.model.phase)")
}

/// The step in the app, with a real child that has a helper: Start is refused while it
/// runs, and a closed window, Skip and Quit each end the whole group.
@MainActor
private func testPermissionsInTheApp(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    struct Shell: SttCommandRunning {
        let pids: URL
        var script = "sleep 60 & echo $$ $! > \"$0\"; while :; do echo LEVEL 0.5 0.5; sleep 0.1; done"
        func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
            var spec = spec
            spec.executable = URL(fileURLWithPath: "/bin/sh")
            spec.arguments = ["-c", script, pids.path]
            return try SessionCommandRunner().start(spec)
        }
    }
    let ready = InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [])
    for end in ["closed", "skip", "quit"] {
        let world = try SetupWorld(root, "permissions", config: "[stt]\nservice = \"websocket\"\n", runtime: .ready(ready))
        let (model, setup) = (world.model, world.setup)
        let pids = world.home.appendingPathComponent("pids")
        model.sttCommandRunner = Shell(pids: pids)
        try require(model.canStart, "\(end): \(String(describing: model.startRefusal))")
        setup.openPermissions()
        try require(setup.page == .permissions && world.shown() == 1, "\(end): \(setup.page)")
        model.permissions.start()
        pumpMain { model.permissions.phase == .testing }
        try require(model.permissions.phase == .testing, "\(end): \(model.permissions.phase)")
        try require(model.startRefusal == .testing && !model.canStart, "\(end): Start is offered")
        model.start()
        try require(world.ops.requests.isEmpty && !model.startDeferred, "\(end): a click during the test")
        let group = try String(contentsOf: pids, encoding: .utf8).split(whereSeparator: \.isWhitespace).map { pid_t($0)! }
        try require(group.count == 2 && group.allSatisfy { kill($0, 0) == 0 }, "\(end): \(group)")
        if end == "quit" {
            try requirePreparedUpdateBlocked(model, world.ops, "permissions test")
            try require(model.permissions.isRunning && group.allSatisfy { kill($0, 0) == 0 },
                        "guarded Quit stopped the permissions test")
        }
        switch end {
        case "closed": setup.windowClosed()
        case "skip": setup.next()
        default: model.quitApp()
        }
        pumpMain { !model.permissions.isRunning && group.allSatisfy { kill($0, 0) != 0 } }
        try require(group.allSatisfy { kill($0, 0) != 0 } && SessionRegistry.shared.isEmpty, "\(end): a process is left")
        if end != "quit" {
            try require(model.canStart, "\(end): \(String(describing: model.startRefusal))")
            try require(setup.page == (end == "skip" ? .done : .permissions), "\(end): \(setup.page)")
            // A test that passed can be run again from Settings, whatever the window shows.
            model.sttCommandRunner = Shell(pids: pids, script: "for i in 1 2 3 4; do echo LEVEL 0.5 0.5; done")
            for closes in [true, false] {
                setup.openPermissions()
                try require(model.permissions.phase == .ask, "\(end), from Settings: \(model.permissions.phase)")
                model.permissions.start()
                pumpMain { !model.permissions.isRunning }
                try require(model.permissions.passed, "\(end): \(model.permissions.phase)")
                if closes { setup.next() }
            }
            setup.open()
            try require(setup.page == .permissions && model.permissions.passed, "\(end): the result went away by itself")
            if end == "skip" { setup.next() }
            setup.open()
            try require(setup.page == (end == "skip" ? .done : .permissions), "\(end), opened again: \(setup.page)")
            // A microphone that starts late is no failure once it is heard.
            if end == "skip" {
                model.sttCommandRunner = Shell(pids: pids, script: "echo LEVEL failed 0.5; for i in 1 2 3; do echo LEVEL 0.5 0.5; done")
                setup.openPermissions()
                model.permissions.start()
                pumpMain { !model.permissions.isRunning }
                try require(model.permissions.passed, "a late microphone: \(model.permissions.mic)")
                setup.next()
            }
            // A new need goes before a step that waits for nothing.
            world.ops.runtime = .needsAddon(.whisper, ready)
            model.refresh()
            setup.open()
            try require(setup.kind == .addon && setup.page != .permissions, "\(end): \(setup.page)")
        }
    }
}

/// The small panel beside System Settings must not outlive the setup window: its "Test
/// again" would listen with no window to show it.
@MainActor
private func testPermissionGuideClosesWithTheWindow() throws {
    let window = SetupWindow()
    var opened: [String] = []
    window.guide.openPage = { opened.append($0.absoluteString) }
    window.guide.show(.systemAudio) {}
    try require(window.guide.isShown && opened == [PermissionsModel.systemAudioPage], "\(opened)")
    window.windowWillClose(Notification(name: NSWindow.willCloseNotification))
    try require(!window.guide.isShown, "the guide stayed open")
}

/// AppKit throws when a window is resized inside a layout pass, now and then only, so
/// this looks for such a resize and not for the crash. Both windows still take their
/// content's size, and the title bar stays where it is.
@MainActor
private func testWindowsAreNotResizedInsideLayout(_ root: URL) throws {
    defer { cleanupSuite("onoats.harness.setup") }
    defer { try? writeSttConfig(nil) }
    var resizes = 0
    var inLayout: [String] = []
    let observer = NotificationCenter.default.addObserver(
        forName: NSWindow.didResizeNotification, object: nil, queue: nil) { note in
        resizes += 1
        let stack = Thread.callStackSymbols
        if stack.contains(where: { $0.contains("FromConstraints") || $0.contains("layoutIfNeeded") }) {
            inLayout.append((note.object as? NSWindow)?.title ?? "?")
        }
    }
    defer { NotificationCenter.default.removeObserver(observer) }
    func window(_ title: String) throws -> NSWindow {
        guard let window = NSApplication.shared.windows.first(where: { $0.title == title && $0.isVisible }) else {
            throw HarnessFailure(description: "no window \(title)")
        }
        window.alphaValue = 0
        return window
    }
    func settle() { RunLoop.main.run(until: Date().addingTimeInterval(0.15)) }

    let world = try SetupWorld(root, "window")
    world.model.refresh()
    let shown = SetupWindow()
    shown.guide.openPage = { _ in }
    shown.show(world.setup)
    let setup = try window("Onoats Setup")
    defer { shown.close() }
    settle()
    let top = setup.frame.maxY
    var heights: Set<CGFloat> = []
    for page in [SetupModel.Page.start, .storage, .speech] {
        if page != .start { try world.next(to: page) }
        settle()
        let content = setup.contentRect(forFrameRect: setup.frame).size
        try require(content.width == 460 && content.height > 100, "\(page): \(content)")
        try require(setup.frame.maxY == top, "\(page): the title bar moved")
        heights.insert(content.height)
    }
    // A choice that adds rows to the page on screen.
    for service in ["deepgram", "whisper", "websocket"] {
        world.setup.choices?.pickService(service)
        settle()
        heights.insert(setup.contentRect(forFrameRect: setup.frame).height)
    }
    try require(heights.count >= 4, "the window does not follow its content: \(heights)")
    for side in [PermissionGuide.Side.microphone, .systemAudio] {
        shown.guide.show(side) {}
        let guide = try window("Onoats")
        settle()
        let content = guide.contentRect(forFrameRect: guide.frame).size
        try require(content.width == 300 && content.height > 60, "\(side): \(content)")
    }
    try require(resizes > 0, "no resize was seen")
    try require(inLayout.isEmpty, "resized inside layout: \(inLayout)")
}

/// The suggested folder: the CLI's own only when it holds sessions.
@MainActor
private func testSuggestedFolder(_ root: URL) throws {
    let home = root.appendingPathComponent("folders")
    let old = home.appendingPathComponent(".local/share/onoats", isDirectory: true)
    let new = home.appendingPathComponent("onoats-transcripts", isDirectory: true)
    try require(SetupModel.suggestedFolder(home: home).path == new.path, "a new Mac")
    let pending = old.appendingPathComponent("sessions/pending")
    try FileManager.default.createDirectory(at: pending, withIntermediateDirectories: true)
    try require(SetupModel.suggestedFolder(home: home).path == new.path, "empty folders")
    try Data().write(to: pending.appendingPathComponent("a.jsonl"))
    try require(SetupModel.suggestedFolder(home: home).path == old.path, "a session")
}

/// With no CLI the app cannot run `stop` or `flush` for a recorder it did not start.
@MainActor
private func testExternalControlsWithoutACommandLine(_ root: URL) throws {
    let directory = root.appendingPathComponent("external-no-cli")
    let ops = FakeSystemOps()
    ops.alive.insert(88)
    ops.commands[88] = "onoats bot"
    ops.put("88\nonoats-bot\nonoats bot\n40\n", directory.appendingPathComponent(".active/onoats.pid"))
    let suite = "onoats.harness.cli-resolution"
    let defaults = UserDefaults(suiteName: suite)!
    defaults.removePersistentDomain(forName: suite)
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults, resolveDataDir: { directory }, startPolling: false)
    try require(model.state == .running(ours: false), "the external recorder is not shown: \(model.state)")
    model.flush()
    try require(ops.requests.isEmpty && model.flushNote?.contains("not installed") == true, "flush without a CLI")
    model.stopExternal()
    try require(
        ops.requests.isEmpty && !model.stopRequested && model.flushNote?.contains("not installed") == true,
        "stop without a CLI")
    cleanupSuite(suite)
}

@MainActor
private func testPerRunLogsPruningAndOwnedRouting(_ root: URL) throws {
    let directory = root.appendingPathComponent("logs-data")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.logs", directory: DirectoryChoice(directory))
    let logs = root.standardizedFileURL.appendingPathComponent(
        "Library/Logs/Onoats", isDirectory: true)
    let unrelated = logs.appendingPathComponent("keep-me.txt")
    ops.put("unrelated", unrelated)
    let unsafe = logs.appendingPathComponent("onoats-bot-9999999999999.log")
    ops.put("unsafe", unsafe)
    ops.nonRegularFiles.insert(unsafe.path)
    var runLogs: [URL] = []

    for index in 0..<11 {
        ops.nowValue = Date(timeIntervalSince1970: 1_700_000_000 + Double(index))
        model.start()
        guard let log = ops.requests.last?.appendOutputTo else {
            throw HarnessFailure(description: "owned Start did not capture a run log")
        }
        runLogs.append(log)
        try require(log.lastPathComponent == "onoats-bot-\(1_700_000_000_000 + index * 1000).log",
                    "run log name is not the Start-attempt epoch milliseconds")
        let recorder = ops.processes.last!
        putPid(
            ops, directory: directory, pid: recorder.pid,
            epoch: ops.nowValue.timeIntervalSince1970)
        model.refresh()
        model.flush()
        try require(ops.requests.last?.appendOutputTo == log,
                    "owned Flush did not append to the active run log")
        let flush = ops.processes[ops.processes.count - 1]
        ops.finish(recorder, status: 0)
        ops.finish(flush, status: 0)
    }

    try require(!ops.fileExists(at: runLogs[0]), "11th run did not prune the oldest log")
    try require(runLogs.dropFirst().allSatisfy { ops.fileExists(at: $0) },
                "pruning removed one of the newest ten run logs")
    try require(ops.fileExists(at: unrelated), "pruning deleted an unrelated file")
    try require(ops.fileExists(at: unsafe), "pruning deleted a non-regular matching entry")
    try require(ops.deleted == [runLogs[0]], "pruning touched more than the oldest run log")

    // External commands are never appended to an app-owned run log.
    let externalOps = FakeSystemOps()
    putPid(externalOps, directory: directory, pid: 77, epoch: 10)
    let external = makeModel(
        externalOps, suite: "onoats.harness.logs-external",
        directory: DirectoryChoice(directory))
    external.flush()
    try require(externalOps.requests.last?.appendOutputTo == nil,
                "external Flush was written to an app-owned run log")
    external.stopExternal()
    try require(externalOps.requests.last?.appendOutputTo == nil,
                "external Stop was written to an app-owned run log")
}

@MainActor
private func testRunLogOwnerOutlivesOverlappingFlush(_ root: URL) throws {
    let directory = root.appendingPathComponent("owner-lifetime-data")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.owner-lifetime",
        directory: DirectoryChoice(directory))
    model.start()
    let recorder = ops.processes[0]
    putPid(
        ops, directory: directory, pid: recorder.pid,
        epoch: ops.nowValue.timeIntervalSince1970)
    model.refresh()
    model.flush()
    let flush = ops.processes[1]
    guard let recorderSink = ops.requests[0].outputSink,
          let flushSink = ops.requests[1].outputSink else {
        throw HarnessFailure(description: "owned writer request lost its sink")
    }
    try require(recorderSink === flushSink,
                "owned recorder and Flush did not share one retained sink")

    ops.finish(recorder, status: 0)
    try require(!model.canStart, "Start enabled while old Flush retains the sink")
    model.start()
    try require(ops.requests.count == 2,
                "a new run started while the prior Flush still owned a log duplicate")
    ops.finish(flush, status: 0)
    try require(model.canStart, "Start stayed disabled after auxiliary cleanup")
    model.start()
    try require(ops.requests.count == 3,
                "run-log owner was not released after the final child exited")
}

@MainActor
private func testActiveRunLogSurvivesClockRollback(_ root: URL) throws {
    let directory = root.appendingPathComponent("clock-rollback-data")
    let ops = FakeSystemOps()
    let logs = root.standardizedFileURL.appendingPathComponent(
        "Library/Logs/Onoats", isDirectory: true)
    for index in 0..<10 {
        ops.put("future", logs.appendingPathComponent("onoats-bot-\(9_000 + index).log"))
    }
    ops.nowValue = Date(timeIntervalSince1970: 1)
    let model = makeModel(
        ops, suite: "onoats.harness.clock-rollback", directory: DirectoryChoice(directory))
    model.start()
    let active = ops.requests[0].appendOutputTo!
    try require(ops.fileExists(at: active),
                "wall-clock rollback allowed pruning to unlink the active run log")
    try require(ops.deleted.count == 1 && ops.deleted[0] != active,
                "active-log retention did not prune exactly one historical log")
}

@MainActor
private func testReservationFailureClearsPriorRunAuthority(_ root: URL) throws {
    let directory = root.appendingPathComponent("reservation-failure-data")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.reservation-failure",
        directory: DirectoryChoice(directory))
    model.start()
    let oldLog = ops.requests[0].appendOutputTo!
    ops.finish(ops.processes[0], status: 0)
    ops.failReservation = true
    model.start()
    try require(model.mostRecentRunLogURL == nil,
                "failed reservation retained the prior run as current authority")
    model.openLog()
    try require(ops.opened.last == oldLog.deletingLastPathComponent(),
                "failed reservation opened the previous run instead of the log folder")
}

@MainActor
private func testNativeCommandLineProbeIsBounded(_ root: URL) throws {
    // Round 7: the `ps` identity probe runs on every lifecycle refresh on the
    // main actor; a stalled child must not freeze the menu bar. Round 8: it is
    // also killed and reported `.unknown` (never read as "dead").
    let ops = NativeSystemOps()
    if case .command(let live) = ops.commandLine(getpid()) {
        try require(!live.isEmpty, "bounded probe returned an empty command line")
    } else {
        throw HarnessFailure(
            description: "bounded probe lost the live command line of a real process")
    }
    try require(ops.commandLine(Int32.max - 1) == .absent,
                "ps proved a missing process but the probe did not say absent")
    let directory = root.appendingPathComponent("command-line-probe")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    let pidFile = directory.appendingPathComponent("stalled.pid")
    let stalled = directory.appendingPathComponent("stalled-ps")
    // Ignore SIGTERM so the probe must escalate to SIGKILL.
    try Data(
        "#!/bin/sh\ntrap '' TERM\necho $$ > '\(pidFile.path)'\nwhile :; do /bin/sleep 1; done\n"
            .utf8
    ).write(to: stalled)
    try FileManager.default.setAttributes(
        [.posixPermissions: 0o700], ofItemAtPath: stalled.path)
    ops.commandLineExecutable = stalled
    ops.commandLineTimeout = 0.3
    let started = Date()
    let value = ops.commandLine(getpid())
    let elapsed = Date().timeIntervalSince(started)
    try require(value == .unknown, "a stalled probe did not report unknown")
    try require(elapsed < 2.0,
                "stalled ps probe blocked the main actor for \(elapsed)s")
    let pidText = try String(contentsOf: pidFile, encoding: .utf8)
        .trimmingCharacters(in: .whitespacesAndNewlines)
    guard let stalledPID = Int32(pidText) else {
        throw HarnessFailure(description: "stalled probe never wrote its pid")
    }
    var gone = false
    for _ in 0..<40 {
        if kill(stalledPID, 0) != 0 && errno == ESRCH { gone = true; break }
        Thread.sleep(forTimeInterval: 0.05)
    }
    try require(gone, "a timed-out ps child survived the probe")
}

private func testConfigStoreReadIsBoundedAndNeverOverwritesUnreadable(_ root: URL) throws {
    let directory = root.appendingPathComponent("config-bounded")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

    func kind(_ result: ConfigStore.ConfigText) -> String {
        switch result {
        case .absent: return "absent"
        case .unreadable: return "unreadable"
        case .text(let text): return "text:\(text)"
        }
    }

    let missing = directory.appendingPathComponent("missing.toml")
    try require(kind(ConfigStore.readConfigText(at: missing)) == "absent", "missing file is absent")

    let regular = directory.appendingPathComponent("regular.toml")
    try "[stt]\nservice = \"whisper\"\n".write(to: regular, atomically: true, encoding: .utf8)
    try require(
        kind(ConfigStore.readConfigText(at: regular)) == "text:[stt]\nservice = \"whisper\"\n",
        "a regular file reads back verbatim")

    let oversized = directory.appendingPathComponent("oversized.toml")
    try Data(repeating: 0x61, count: ConfigStore.maxConfigBytes + 1).write(to: oversized)
    try require(kind(ConfigStore.readConfigText(at: oversized)) == "unreadable", "oversized is unreadable")

    let notUTF8 = directory.appendingPathComponent("binary.toml")
    try Data([0xff, 0xfe, 0xfd]).write(to: notUTF8)
    try require(kind(ConfigStore.readConfigText(at: notUTF8)) == "unreadable", "invalid UTF-8 is unreadable")

    // A FIFO with no writer would block String(contentsOf:) forever.
    let fifo = directory.appendingPathComponent("fifo.toml")
    try require(mkfifo(fifo.path, 0o600) == 0, "mkfifo failed")
    try require(kind(ConfigStore.readConfigText(at: fifo)) == "unreadable", "a FIFO must not hang or read")

    // The writer must refuse, never replace the whole file with one key.
    for target in [oversized, notUTF8, fifo] {
        var threw = false
        do {
            try ConfigStore.writeValue(section: "stt", key: "service", value: "mlx", at: target)
        } catch { threw = true }
        try require(threw, "writeValue must refuse an unreadable config: \(target.lastPathComponent)")
    }
    let untouched = try Data(contentsOf: notUTF8)
    try require(untouched == Data([0xff, 0xfe, 0xfd]), "the unreadable config was left untouched")

    // A symlinked config is written THROUGH: the link survives, the target changes.
    let realTarget = directory.appendingPathComponent("dotfiles-real.toml")
    try "[stt]\nservice = \"whisper\"\n".write(to: realTarget, atomically: true, encoding: .utf8)
    let link = directory.appendingPathComponent("linked.toml")
    try FileManager.default.createSymbolicLink(at: link, withDestinationURL: realTarget)
    try ConfigStore.writeValue(section: "stt", key: "service", value: "mlx", at: link)
    let linkAttrs = try FileManager.default.attributesOfItem(atPath: link.path)
    try require(linkAttrs[.type] as? FileAttributeType == .typeSymbolicLink, "the config symlink was replaced by a regular file")
    try require(
        kind(ConfigStore.readConfigText(at: realTarget)).contains("service = \"mlx\""),
        "the symlink target must receive the edit")

    // Absent still creates it, a readable one is edited in place.
    let created = directory.appendingPathComponent("created.toml")
    try ConfigStore.writeValue(section: "stt", key: "service", value: "mlx", at: created)
    try require(kind(ConfigStore.readConfigText(at: created)).contains("service = \"mlx\""), "created")
    try ConfigStore.writeValue(section: "stt", key: "service", value: "whisper", at: regular)
    try require(kind(ConfigStore.readConfigText(at: regular)).contains("whisper"), "edited in place")
}

@MainActor
private func testUnknownIdentityProbeKeepsTheLastProvenVerdict(_ root: URL) throws {
    let directory = root.appendingPathComponent("unknown-probe")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.unknown-probe",
        directory: DirectoryChoice(directory))

    // No prior proof: an unproven identity fails closed.
    putPid(ops, directory: directory, pid: 90, epoch: 40, command: "onoats bot --one")
    ops.unknownCommands = [90]
    model.refresh()
    try require(model.state == .stopped, "unproven identity was accepted without a prior proof")

    // Proven once, then the probe stalls: the live recorder must not flip to Stopped.
    ops.unknownCommands = []
    model.refresh()
    try require(model.state == .running(ours: false), "proven generation was rejected")
    ops.unknownCommands = [90]
    model.refresh()
    try require(model.state == .running(ours: false),
                "a stalled probe read a proven live recorder as dead")

    // A different generation at the same pid does not inherit the verdict.
    putPid(ops, directory: directory, pid: 90, epoch: 41, command: "onoats bot --one")
    model.refresh()
    try require(model.state == .stopped, "a new generation inherited an old verdict")

    // Definitive absence clears the verdict even if the probe later stalls.
    ops.unknownCommands = []
    model.refresh()
    try require(model.state == .running(ours: false), "re-proven generation was rejected")
    ops.commands[90] = nil
    model.refresh()
    try require(model.state == .stopped, "an absent process stayed running")
    ops.commands[90] = "onoats bot --one"
    ops.unknownCommands = [90]
    model.refresh()
    try require(model.state == .stopped, "an absent verdict was resurrected by a stalled probe")
}

@MainActor
private func testNativeBoundedReadStateSpace(_ root: URL) throws {
    let ops = NativeSystemOps()
    let directory = root.appendingPathComponent("bounded-read")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    let regular = directory.appendingPathComponent("regular")
    try Data("abcdef".utf8).write(to: regular)
    try require(ops.readData(at: regular, maxBytes: 6) == Data("abcdef".utf8),
                "bounded reader rejected an in-limit regular file")
    try require(ops.readData(at: regular, maxBytes: 5) == nil,
                "bounded reader accepted an oversized regular file")
    try require(ops.readTail(at: regular, maxBytes: 3) == "def",
                "tail reader did not read from its validated descriptor")

    let symlink = directory.appendingPathComponent("symlink")
    try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: regular)
    try require(ops.readData(at: symlink, maxBytes: 32) == nil,
                "bounded reader followed a symbolic link")

    let fifo = directory.appendingPathComponent("fifo")
    guard Darwin.mkfifo(fifo.path, S_IRUSR | S_IWUSR) == 0 else {
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    let started = Date()
    try require(ops.readData(at: fifo, maxBytes: 32) == nil,
                "bounded reader accepted a FIFO")
    try require(Date().timeIntervalSince(started) < 0.5,
                "bounded reader blocked while opening a FIFO")
    try require(ops.readData(at: directory, maxBytes: 32) == nil,
                "bounded reader accepted a directory")

    let writable = directory.appendingPathComponent("group-writable")
    try Data("authority".utf8).write(to: writable)
    try FileManager.default.setAttributes([.posixPermissions: 0o660], ofItemAtPath: writable.path)
    try require(ops.readData(at: writable, maxBytes: 32) == nil,
                "bounded reader accepted a group-writable authority file")
}

@MainActor
private func testStatusRecordsUseTheBoundedAuthorityReader(_ root: URL) throws {
    let directory = root.appendingPathComponent("bounded-status-record")
    let ops = FakeSystemOps()
    try ops.putJSON(status(pid: 42, epoch: 84), active(directory, "onoats.status.json"))
    ops.boundedReadLimits.removeAll()
    guard case .record = RecorderRecordReader.status(
        under: directory, expectedSchema: 2, using: ops
    ) else {
        throw HarnessFailure(description: "bounded status reader rejected a valid record")
    }
    try require(ops.boundedReadLimits.last == 65_536,
                "status polling bypassed the bounded authority reader")
}

@MainActor
private func testStampFieldsNeverRejectTheStatusRecord(_ root: URL) throws {
    // Every shape of warning_at/stopped_at decodes the record; the menu bar
    // reads neither field, so a malformed stamp must change nothing.
    let directory = root.appendingPathComponent("stamp-tolerance")
    let ops = FakeSystemOps()
    let shapes: [(String, [String: Any])] = [
        ("absent", [:]),
        ("null", ["warning_at": NSNull(), "stopped_at": NSNull()]),
        ("well-typed", ["warning_at": ["system": 84.0], "stopped_at": 85.0]),
        ("wrong-typed", ["warning_at": "x", "stopped_at": "later"]),
        ("wrong-entry", ["warning_at": ["system": "x"], "stopped_at": [1]]),
        ("wrong-container", ["warning_at": [84.0], "stopped_at": ["at": 1]]),
    ]
    for (name, extra) in shapes {
        try ops.putJSON(
            status(pid: 42, epoch: 84, warning: "system: silent", extra: extra),
            active(directory, "onoats.status.json"))
        guard case .record(let record) = RecorderRecordReader.status(
            under: directory, expectedSchema: 2, using: ops
        ) else {
            throw HarnessFailure(description: "\(name) stamps rejected the status record")
        }
        try require(record.pid == 42 && record.running && record.warning == "system: silent",
                    "\(name) stamps changed the decoded record")
    }

    let choice = DirectoryChoice(root.appendingPathComponent("stamp-tolerance-model"))
    let modelOps = FakeSystemOps()
    let model = makeModel(modelOps, suite: "onoats.harness.stamp-tolerance", directory: choice)
    model.start()
    let supervisor = modelOps.processes[0]
    try modelOps.putJSON(
        status(pid: supervisor.pid, epoch: modelOps.nowValue.timeIntervalSince1970,
               warning: "waiting-for-permission",
               extra: ["warning_at": "x", "stopped_at": "later"]),
        active(choice.url, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail == "waiting-for-permission",
                "malformed stamps hid the prestart detail")
    try require(model.state == .starting, "malformed stamps changed liveness")
}

@MainActor
private func testSchemaDriftClearsOnlyWhenEvidenceDisappears(_ root: URL) throws {
    let first = root.appendingPathComponent("schema-first")
    let second = root.appendingPathComponent("schema-second")
    let choice = DirectoryChoice(first)
    let ops = FakeSystemOps()
    try ops.putJSON(["schema": 999], active(first, "onoats.status.json"))
    let model = makeModel(ops, suite: "onoats.harness.schema-drift", directory: choice)
    try require(model.schemaDrift, "current unsupported status schema was hidden")
    ops.files[active(first, "onoats.status.json").path] = nil
    model.refresh()
    try require(!model.schemaDrift, "missing status retained stale schema drift")
    try ops.putJSON(["schema": 999], active(first, "onoats.status.json"))
    model.refresh()
    try require(model.schemaDrift, "restored unsupported schema was not surfaced")
    choice.url = second
    model.refresh()
    try require(!model.schemaDrift, "data-directory change retained prior schema drift")
}

@MainActor
private func testRunLogCollisionReservesFreshPath(_ root: URL) throws {
    let directory = root.appendingPathComponent("collision-data")
    let ops = FakeSystemOps()
    ops.nowValue = Date(timeIntervalSince1970: 1_700_000_000)
    let logs = root.standardizedFileURL.appendingPathComponent(
        "Library/Logs/Onoats", isDirectory: true)
    let stale = logs.appendingPathComponent("onoats-bot-1700000000000.log")
    let expected = logs.appendingPathComponent("onoats-bot-1700000000001.log")
    let staleContents = "stale\n\(RecorderModel.invalidCategoryErrorTag)\n"
    ops.put(staleContents, stale)
    let unrelated = logs.appendingPathComponent("onoats-bot-1700000000000.log.saved")
    ops.put("keep", unrelated)

    let model = makeModel(
        ops, suite: "onoats.harness.log-collision", directory: DirectoryChoice(directory))
    model.seminarMode = true
    model.start()
    let process = ops.processes[0]
    guard let reserved = ops.requests[0].appendOutputTo else {
        throw HarnessFailure(description: "colliding Start did not reserve a run log")
    }
    try require(reserved == expected,
                "colliding Start reserved \(reserved.path), expected \(expected.path)")
    try require(ops.storedText(at: stale) == staleContents,
                "colliding Start truncated or rewrote the stale run log")
    try require(ops.fileExists(at: unrelated),
                "collision handling touched a non-matching log-like file")

    // The stale tag belongs to the previous run and must not classify this exit.
    ops.finish(process, status: 2)
    try require(!model.seminarConfigurationFailure,
                "a stale colliding log classified the new Start failure")
    try require(ops.fileExists(at: stale), "the stale collision file was deleted")
    try require(ops.fileExists(at: unrelated), "pruning deleted a non-run-log file")
}

@MainActor
private func testNativeAppendIsAtomicAcrossSeparateWriters(_ root: URL) throws {
    let log = root.appendingPathComponent("atomic-append/onoats-bot-1.log")
    let ops = NativeSystemOps()
    guard let sink = try ops.reserveRunLogSink(at: log) else {
        throw HarnessFailure(description: "could not reserve descriptor-owned run log")
    }
    let probe = try sink.duplicateOutputHandle()!
    defer { try? probe.close() }
    try require(Darwin.fcntl(probe.fileDescriptor, F_GETFL) & O_APPEND != 0,
                "duplicated run-log writer lost O_APPEND")

    // Replace the presentation pathname after reservation. Every child and
    // the bounded tag reader must remain attached to the reserved inode.
    let reservedInode = log.appendingPathExtension("reserved-inode")
    try FileManager.default.moveItem(at: log, to: reservedInode)
    try Data("replacement-path\n".utf8).write(to: log)
    let recorderLine = "RECORDER-COMPLETE-" + String(repeating: "r", count: 4096) + "\n"
    let auxiliaryLine = "AUXILIARY-COMPLETE-" + String(repeating: "a", count: 4096) + "\n"
    let tagLine = RecorderModel.invalidCategoryErrorTag + "\n"
    let harness = URL(fileURLWithPath: CommandLine.arguments[0])
    let recorder = try ops.spawn(
        ProcessRequest(
            executable: harness,
            arguments: ["--append-writer", "0.2", recorderLine + tagLine],
            environment: nil, outputSink: sink),
        onExit: { _ in })
    let auxiliary = try ops.spawn(
        ProcessRequest(
            executable: harness,
            arguments: ["--append-writer", "0", auxiliaryLine],
            environment: nil, outputSink: sink),
        onExit: { _ in })

    let deadline = Date().addingTimeInterval(3)
    while (recorder.isRunning || auxiliary.isRunning) && Date() < deadline {
        Thread.sleep(forTimeInterval: 0.01)
    }
    try require(!recorder.isRunning && !auxiliary.isRunning,
                "concurrent append regression exceeded its bounded deadline")
    try require(recorder.terminationStatus == 0 && auxiliary.terminationStatus == 0,
                "concurrent append fixture writer failed")
    let contents = try String(contentsOf: reservedInode, encoding: .utf8)
    try require(contents.components(separatedBy: recorderLine).count == 2,
                "recorder output was overwritten or split by the auxiliary writer")
    try require(contents.components(separatedBy: auxiliaryLine).count == 2,
                "auxiliary output was overwritten or split by the recorder writer")
    try require(contents.utf8.count == recorderLine.utf8.count
                    + auxiliaryLine.utf8.count + tagLine.utf8.count,
                "concurrent writers left truncated or interleaved output")
    let replacementContents = try String(contentsOf: log, encoding: .utf8)
    try require(replacementContents == "replacement-path\n",
                "child output was retargeted through the replaced pathname")
    try require(sink.readTail(maxBytes: 65_536)?.contains(
                    RecorderModel.invalidCategoryErrorTag) == true,
                "bounded invalid-category read reopened the replaced pathname")
    sink.closeOwner()
    try require(sink.readTail(maxBytes: 65_536) == nil,
                "run-log owner descriptor remained usable after explicit release")
}

@MainActor
private func testOpenLogResolution(_ root: URL) throws {
    let directory = root.appendingPathComponent("open-log-data")
    let ops = FakeSystemOps()
    let model = makeModel(
        ops, suite: "onoats.harness.open-log", directory: DirectoryChoice(directory))
    model.start()
    let remembered = ops.requests[0].appendOutputTo!
    let folder = remembered.deletingLastPathComponent()
    ops.finish(ops.processes[0], status: 0)
    model.openLog()
    try require(ops.opened.last == remembered, "in-process Open Log lost its run path")

    ops.files[remembered.path] = nil
    let older = folder.appendingPathComponent("onoats-bot-100.log")
    ops.put("old", older)
    model.openLog()
    try require(ops.opened.last == folder,
                "missing in-memory run log scanned an older file instead of opening folder")

    let newest = folder.appendingPathComponent("onoats-bot-999.log")
    ops.put("new", newest)
    let unsafeNewest = folder.appendingPathComponent("onoats-bot-1000.log")
    ops.put("unsafe", unsafeNewest)
    ops.nonRegularFiles.insert(unsafeNewest.path)
    let relaunched = makeModel(
        ops, suite: "onoats.harness.open-log-relaunch", directory: DirectoryChoice(directory))
    relaunched.openLog()
    try require(ops.opened.last == newest, "fresh launch did not resolve newest surviving log")
    try require(ops.opened.last != unsafeNewest,
                "fresh launch opened a non-regular matching entry")
    relaunched.showLogsFolder()
    try require(ops.opened.last == folder, "Show Logs Folder did not open canonical folder")
}

@MainActor
private func invalidCategoryCase(
    _ root: URL, suite: String, exit: Int32, contents: String,
    publication: String? = nil, refreshAfterPublication: Bool = true,
    removePidBeforeExit: Bool = false
) throws -> (RecorderModel, FakeSystemOps) {
    let directory = root.appendingPathComponent(suite)
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: suite, directory: DirectoryChoice(directory))
    model.seminarMode = true
    model.start()
    let process = ops.processes[0]
    guard let log = ops.requests[0].appendOutputTo else {
        throw HarnessFailure(description: "invalid-category run has no log")
    }
    ops.put(contents, log)
    if let publication {
        let attempt = ops.nowValue.timeIntervalSince1970
        let pid = publication == "foreign" ? process.pid + 1 : process.pid
        let epoch = publication == "stale" ? attempt - 1 : attempt
        putPid(ops, directory: directory, pid: pid, epoch: epoch)
        try ops.putJSON(status(pid: pid, epoch: epoch),
                        active(directory, "onoats.status.json"))
        if refreshAfterPublication { model.refresh() }
        if removePidBeforeExit { removePid(ops, directory: directory, pid: pid) }
    }
    ops.finish(process, status: exit)
    return (model, ops)
}

@MainActor
private func testInvalidCategoryStableTagMatrix(_ root: URL) throws {
    let tag = RecorderModel.invalidCategoryErrorTag
    let (matched, matchedOps) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-match", exit: 2,
        contents: "prefix\n\(tag)\n")
    try require(matched.seminarConfigurationFailure,
                "tagged nonzero pre-publication exit was not classified")
    try require(matched.canOpenLogForCurrentSurface,
                "failed app-owned Start did not expose Open Log")
    try require((1...65_536).contains(RecorderModel.categoryErrorTailBytes),
                "log tail bound is missing or unreasonably large")
    try require(matchedOps.tailReadLimits == [RecorderModel.categoryErrorTailBytes],
                "failure did not read exactly one bounded log tail")

    let (zero, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-zero", exit: 0, contents: tag)
    try require(!zero.seminarConfigurationFailure, "zero exit matched invalid-category tag")

    let (published, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-published", exit: 2,
        contents: tag, publication: "current")
    try require(!published.seminarConfigurationFailure,
                "a run that published a recorder PID matched the pre-PID failure")

    let (publishedThenExited, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-publish-exit-race", exit: 2,
        contents: tag, publication: "current", refreshAfterPublication: false,
        removePidBeforeExit: true)
    try require(publishedThenExited.seminarConfigurationFailure,
                "status without a stored command-bearing generation suppressed a pre-PID failure")

    let (stalePublication, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-stale-publication", exit: 2,
        contents: tag, publication: "stale", refreshAfterPublication: false)
    try require(stalePublication.seminarConfigurationFailure,
                "stale publication suppressed a true pre-PID invalid-category failure")

    let (foreignPublication, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-foreign-publication", exit: 2,
        contents: tag, publication: "foreign", refreshAfterPublication: false)
    try require(foreignPublication.seminarConfigurationFailure,
                "foreign publication suppressed a true pre-PID invalid-category failure")

    let (missing, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-missing", exit: 2,
        contents: "--category must be one of: seminars")
    try require(!missing.seminarConfigurationFailure,
                "human prose was used as machine interface")

    let (outsideTail, _) = try invalidCategoryCase(
        root, suite: "onoats.harness.invalid-tag-old", exit: 2,
        contents: tag + "\n" + String(repeating: "x", count: 70_000))
    try require(!outsideTail.seminarConfigurationFailure,
                "tag outside bounded tail was accepted")
}

@MainActor
private func testStartAuxiliaryStateSpace(_ root: URL) throws {
    for count in 0...2 {
        for exitStatus: Int32 in [0, 1] {
            let ops = FakeSystemOps()
            let model = makeModel(ops, suite: "onoats.harness.start-auxiliary",
                                  directory: DirectoryChoice(root))
            try require(model.canStart, "idle model disabled Start")
            model.start()
            let recorder = ops.processes[0]
            putPid(
                ops, directory: root, pid: recorder.pid,
                epoch: ops.nowValue.timeIntervalSince1970)
            model.refresh()
            for _ in 0..<count { model.flush() }
            try require(!model.canStart, "live recorder enabled Start")
            ops.finish(recorder, status: exitStatus)
            try require(model.canStart == (count == 0), "exit ignored auxiliary ownership")
            for index in 0..<count {
                ops.finish(ops.processes[index + 1], status: 0)
                try require(model.canStart == (index == count - 1),
                            "Start availability disagrees with remaining auxiliary count")
            }
            model.start()
            try require(ops.requests.count == count + 2, "enabled Start did not spawn")
        }
    }
    cleanupSuite("onoats.harness.start-auxiliary")
}

@MainActor
private func testExitDiagnosticIdentityStateSpace(_ root: URL) throws {
    // The last reason would start recovery if the generation were known.
    let reasons = ["owned-diagnostic", RecorderModel.heartbeatStallExitReason]
    for published in [false, true] {
      for matchingPid in [false, true] {
        for offset in [-1.0, 0.0, 1.0] {
          for running in [false, true] {
            for reason in reasons {
              let ops = FakeSystemOps()
              let model = makeModel(ops, suite: "onoats.harness.exit-identity",
                                    directory: DirectoryChoice(root))
              model.start()
              let handle = ops.processes[0]
              let epoch = ops.nowValue.timeIntervalSince1970
              if published {
                  putPid(ops, directory: root, pid: handle.pid, epoch: epoch)
                  model.refresh()
              }
              var record = status(pid: matchingPid ? handle.pid : handle.pid + 1,
                                  epoch: epoch + offset, running: running)
              record["exit_reason"] = reason
              record["last_error"] = "owned-detail"
              try ops.putJSON(record, active(root, "onoats.status.json"))
              ops.finish(handle, status: 1)
              // A published recorder's diagnostic must match its exact stored
              // generation. A Start that ended before it published a PID has none:
              // its own stopped record, not older than the spawn, is the diagnostic,
              // and it never admits automatic recovery.
              let accepted = matchingPid && (published ? offset == 0 : offset >= 0 && !running)
              let cell = "published=\(published) pid=\(matchingPid) offset=\(offset) "
                  + "running=\(running) reason=\(reason)"
              let recovers = published && accepted
                  && reason == RecorderModel.heartbeatStallExitReason
              try require(model.automaticRecoveryActive == recovers,
                          "exit diagnostic recovery admission failed: \(cell)")
              if !recovers {
                  try require(model.state == .failed(
                      reason: accepted ? reason : "exit code 1",
                      detail: accepted ? "owned-detail" : nil),
                      "exit diagnostic identity matrix failed: \(cell)")
              }
            }
          }
        }
      }
    }
    cleanupSuite("onoats.harness.exit-identity")
}

@MainActor
private func testCancelIsOfferedOnlyWhileAStartWaits(_ root: URL) throws {
    let suite = "onoats.harness.cancel-start"
    defer { cleanupSuite(suite) }
    let directory = root.appendingPathComponent("cancel-start")
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: suite, directory: DirectoryChoice(directory))
    try require(!model.canCancelStart, "Cancel was offered with nothing started")
    model.start()
    let child = ops.processes[0]
    let epoch = ops.nowValue.timeIntervalSince1970
    func put(warning: String?, pid: Int32) throws {
        let now = ops.nowValue.timeIntervalSince1970
        try ops.putJSON(status(pid: pid, epoch: now, warning: warning),
                        active(directory, "onoats.status.json"))
        model.refresh()
    }
    try require(!model.canCancelStart, "Cancel was offered before the Start waited")
    try put(warning: "Downloading", pid: child.pid + 1)
    try require(!model.canCancelStart, "another process's wait offered Cancel")
    try put(warning: "Downloading", pid: child.pid)
    try require(model.canCancelStart, "a waiting Start did not offer Cancel")
    try put(warning: nil, pid: child.pid)
    try require(!model.canCancelStart, "Cancel outlived the wait")
    try put(warning: "Downloading", pid: child.pid)

    model.stop()
    try require(child.terminateCount == 1 && model.state == .stopping,
                "Cancel did not stop the Start")
    try require(!model.canCancelStart, "Cancel stayed after it was used")
    var record = stoppedStatus(pid: child.pid, epoch: epoch, reason: "graceful")
    record["supervisor_rc"] = 0
    try ops.putJSON(record, active(directory, "onoats.status.json"))
    ops.finish(child, status: 0)
    try require(model.state == .stopped, "a cancelled Start read as a failure")

    // Once recording, Stop Recording is the way out.
    model.start()
    let recorder = ops.processes[1]
    try put(warning: "Downloading", pid: recorder.pid)
    putPid(ops, directory: directory, pid: recorder.pid, epoch: epoch)
    model.refresh()
    try require(model.state == .running(ours: true) && !model.canCancelStart,
                "Cancel was offered for a running recorder")

    // An automatic restart has its own Cancel Recovery.
    removePid(ops, directory: directory, pid: recorder.pid)
    try ops.putJSON(
        stoppedStatus(pid: recorder.pid, epoch: epoch,
                      reason: RecorderModel.heartbeatStallExitReason),
        active(directory, "onoats.status.json"))
    ops.finish(recorder, status: 1)
    try ops.fireNextOneShot()
    try require(ops.processes.count == 3 && model.automaticRecoveryActive,
                "recovery setup failed")
    try put(warning: "Downloading", pid: ops.processes[2].pid)
    try require(model.prestartDetail != nil && !model.canCancelStart,
                "Cancel was offered during automatic recovery")
}

@MainActor
private func testHeartbeatAutomaticRecovery(_ root: URL) throws {
    let suite = "onoats.harness.heartbeat-recovery"
    defer { cleanupSuite(suite) }
    let directory = root.appendingPathComponent("heartbeat-recovery")
    let choice = DirectoryChoice(directory)
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: suite, directory: choice)

    model.seminarMode = true
    model.start()
    let failed = ops.processes[0]
    let failedEpoch = ops.nowValue.timeIntervalSince1970
    putPid(ops, directory: directory, pid: failed.pid, epoch: failedEpoch)
    model.refresh()
    let failedLog = model.mostRecentRunLogURL

    removePid(ops, directory: directory, pid: failed.pid)
    try ops.putJSON(
        stoppedStatus(
            pid: failed.pid, epoch: failedEpoch,
            reason: RecorderModel.heartbeatStallExitReason),
        active(directory, "onoats.status.json"))
    ops.finish(failed, status: 1)

    try require(model.automaticRecoveryActive, "heartbeat exit did not admit recovery")
    try require(ops.processes.count == 1, "replacement spawned before classification delay")
    try require(model.flushNote?.contains("checking recovery status") == true,
                "pending recovery classification notice was not visible")
    try requirePreparedUpdateBlocked(model, ops, "recorder recovery")
    try require(model.automaticRecoveryActive, "guarded Quit retired recorder recovery")
    model.refresh()
    try require(model.state == .starting && model.automaticRecoveryActive,
                "lifecycle polling hid an admitted recovery")

    try ops.fireNextOneShot()
    try require(ops.processes.count == 2, "classified heartbeat did not spawn replacement")
    try require(ops.requests[1].arguments == ["bot", "--category", "seminars"],
                "automatic recovery lost the recording category")
    try require(
        ops.requests[1].environment?[RecorderModel.dataDirEnvironment] == directory.path,
        "automatic recovery lost the pinned data directory")
    try require(model.mostRecentRunLogURL != failedLog,
                "automatic recovery reused the failed generation's run log")

    let replacement = ops.processes[1]
    let replacementEpoch = ops.nowValue.timeIntervalSince1970
    putPid(ops, directory: directory, pid: replacement.pid, epoch: replacementEpoch)
    model.refresh()
    try require(model.state == .running(ours: true),
                "replacement publication did not restore running state")
    try require(model.flushNote?.contains("recovered automatically") == true,
                "confirmed recovery notice was not visible")

    let staleStabilityAction = ops.oneShotActions[0].2
    // A missing or replaced publication cancels the current stability window.
    // The same owned generation must publish authoritatively for a fresh full
    // window before the one-restart budget rearms.
    removePid(ops, directory: directory, pid: replacement.pid)
    staleStabilityAction()
    try require(model.automaticRecoveryActive,
                "final authority check wedged or rearmed recovery")
    putPid(ops, directory: directory, pid: replacement.pid, epoch: replacementEpoch)
    model.refresh()
    staleStabilityAction()
    try require(model.automaticRecoveryActive,
                "stale queued stability callback rearmed recovery")
    let foreignPid = replacement.pid + 100
    putPid(ops, directory: directory, pid: foreignPid, epoch: replacementEpoch + 1)
    model.refresh()
    putPid(ops, directory: directory, pid: replacement.pid, epoch: replacementEpoch)
    model.refresh()
    try ops.fireNextOneShot()
    try ops.fireNextOneShot()
    try require(model.automaticRecoveryActive,
                "cancelled stability timer rearmed after authority loss")
    try ops.fireNextOneShot()
    try require(!model.automaticRecoveryActive,
                "fresh stable authority window did not rearm recovery")

    removePid(ops, directory: directory, pid: replacement.pid)
    try ops.putJSON(
        stoppedStatus(
            pid: replacement.pid, epoch: replacementEpoch,
            reason: RecorderModel.heartbeatStallExitReason),
        active(directory, "onoats.status.json"))
    ops.finish(replacement, status: 1)
    try require(model.automaticRecoveryActive,
                "stable replacement did not rearm later heartbeat recovery")
    try ops.fireNextOneShot()
    try require(ops.processes.count == 3,
                "rearmed heartbeat recovery did not create a fresh generation")
}

@MainActor
private func testHeartbeatRecoveryFailureAndCancellationMatrix(_ root: URL) throws {
    typealias OwnedCase = (
        model: RecorderModel, ops: FakeSystemOps, directory: URL,
        process: FakeProcess, epoch: Double
    )
    var suites: [String] = []
    defer { for suite in suites { cleanupSuite(suite) } }

    func makeCase(_ name: String) -> OwnedCase {
        let suite = "onoats.harness.heartbeat-" + name
        suites.append(suite)
        let directory = root.appendingPathComponent("heartbeat-" + name)
        let ops = FakeSystemOps()
        let model = makeModel(
            ops, suite: suite, directory: DirectoryChoice(directory))
        model.start()
        let process = ops.processes[0]
        let epoch = ops.nowValue.timeIntervalSince1970
        putPid(ops, directory: directory, pid: process.pid, epoch: epoch)
        model.refresh()
        return (model, ops, directory, process, epoch)
    }

    func finish(
        _ owned: OwnedCase, reason: String, statusPid: Int32? = nil,
        statusEpoch: Double? = nil
    ) throws {
        removePid(owned.ops, directory: owned.directory, pid: owned.process.pid)
        try owned.ops.putJSON(
            stoppedStatus(
                pid: statusPid ?? owned.process.pid,
                epoch: statusEpoch ?? owned.epoch, reason: reason),
            active(owned.directory, "onoats.status.json"))
        owned.ops.finish(owned.process, status: 1)
    }

    do {
        // Whisper was picked during the recording, and its model is not here.
        let owned = makeCase("model-missing")
        owned.ops.runtime = .ready(InstalledRuntime(
            name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: [.whisper]))
        UserDefaults(suiteName: "onoats.harness.heartbeat-model-missing")!
            .removeObject(forKey: OnoatsCLI.defaultsKey)
        try writeSttConfig("service = \"whisper\"")
        defer { try? writeSttConfig(nil) }
        owned.ops.checkAnswers = { checkResult($0 == ["--version"] ? "onoats 1.9.0\n" : modelJSON(cached: false)) }
        owned.model.refresh()
        owned.model.recheckCommandLine()
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 1 && !owned.model.automaticRecoveryActive
                    && owned.model.flushNote?.contains("recovery failed") == true,
                    "recovery without a model: \(owned.ops.processes.count), \(String(describing: owned.model.startRefusal)), \(String(describing: owned.model.flushNote))")
    }

    // A check that ran out of time does not stop a restart; a wrong version does.
    for timedOut in [true, false] {
        let name = "version-\(timedOut)"
        let owned = makeCase(name)
        owned.ops.runtime = .ready(InstalledRuntime(name: RuntimeDirectoryName("1.9.0-0000beef")!, addons: []))
        UserDefaults(suiteName: "onoats.harness.heartbeat-" + name)!.removeObject(forKey: OnoatsCLI.defaultsKey)
        try writeSttConfig("service = \"websocket\"")
        defer { try? writeSttConfig(nil) }
        owned.ops.checkAnswers = { _ in
            timedOut
                ? SessionResult(
                    status: 15, outputTail: Data(), outputTruncated: false, wasSignaled: true, timedOut: true)
                : checkResult("onoats 1.8.9\n")
        }
        owned.model.refresh()
        owned.model.recheckCommandLine()
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == (timedOut ? 2 : 1),
                    "\(name): \(owned.ops.processes.count), \(String(describing: owned.model.startRefusal))")
    }

    for writable in [true, false] {
        let folder = root.appendingPathComponent("chosen-\(writable)")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        chmod(folder.path, writable ? 0o755 : 0o555)
        defer { chmod(folder.path, 0o755) }
        try require((RecorderModel.dataDirProblem(folder)?.contains("read-only") == true) == !writable,
                    "writable \(writable): \(String(describing: RecorderModel.dataDirProblem(folder)))")
    }

    // The recorder refuses a control socket whose path is longer than macOS allows.
    do {
        let room = RecorderModel.maxSocketPathBytes - 1 - RecorderModel.controlSocketPath.utf8.count
        for (path, fits) in [
            ("/" + String(repeating: "a", count: room - 1), true),
            ("/" + String(repeating: "a", count: room), false),
            ("/" + String(repeating: "é", count: room / 2 + 1), false),
        ] {
            try require((RecorderModel.dataDirProblem(URL(fileURLWithPath: path)) == nil) == fits, path)
        }
    }

    do {
        let owned = makeCase("generic")
        try finish(owned, reason: "capturer-crash")
        try require(!owned.model.automaticRecoveryActive,
                    "generic capturer failure admitted automatic recovery")
        try require(owned.ops.oneShotActions.isEmpty,
                    "generic capturer failure scheduled recovery work")
    }

    do {
        let owned = makeCase("fatal-not-heartbeat")
        try finish(owned, reason: "fatal_error_frame")
        try require(
            owned.model.flushNote?.contains("checking recovery status") == true,
            "unclassified fatal exit claimed that a restart was certain")
        try owned.ops.fireNextOneShot()
        try require(!owned.model.automaticRecoveryActive,
                    "plain fatal exit admitted automatic recovery")
        try require(owned.model.flushNote == nil,
                    "plain fatal exit retained the classification notice")
    }

    do {
        let owned = makeCase("stale")
        try finish(
            owned, reason: RecorderModel.heartbeatStallExitReason,
            statusPid: owned.process.pid + 1)
        try require(!owned.model.automaticRecoveryActive,
                    "foreign heartbeat status admitted automatic recovery")
    }

    do {
        let owned = makeCase("delayed-status")
        try finish(owned, reason: "fatal_error_frame")
        try owned.ops.putJSON(
            stoppedStatus(
                pid: owned.process.pid, epoch: owned.epoch,
                reason: RecorderModel.heartbeatStallExitReason),
            active(owned.directory, "onoats.status.json"))
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 2,
                    "delayed authoritative heartbeat status was not recovered")
    }

    do {
        let owned = makeCase("stop-before-exit")
        owned.model.stop()
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try require(!owned.model.automaticRecoveryActive,
                    "user Stop lost to heartbeat recovery")
    }

    do {
        let owned = makeCase("stop-after-process-exit-before-callback")
        removePid(owned.ops, directory: owned.directory, pid: owned.process.pid)
        try owned.ops.putJSON(
            stoppedStatus(
                pid: owned.process.pid, epoch: owned.epoch,
                reason: RecorderModel.heartbeatStallExitReason),
            active(owned.directory, "onoats.status.json"))
        owned.process.isRunning = false
        owned.model.stop()
        owned.ops.finish(owned.process, status: 1)
        try require(!owned.model.automaticRecoveryActive,
                    "queued exit callback discarded Stop intent")
        try require(owned.ops.processes.count == 1,
                    "queued exit callback spawned a replacement after Stop")
    }

    do {
        let owned = makeCase("cancel-delay")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        owned.model.cancelAutomaticRecovery()
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 1,
                    "cancelled delayed recovery still spawned")
        try require(owned.model.state == .failed(
            reason: RecorderModel.heartbeatStallExitReason,
            detail: "capturer exited"), "cancelled recovery hid the original failure")
    }

    do {
        let owned = makeCase("quit-delay")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        owned.model.quitApp()
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 1,
                    "Quit allowed delayed recovery to spawn")
        try require(owned.ops.applicationTerminations == 1,
                    "Quit did not finish after cancelling delayed recovery")
    }

    do {
        let owned = makeCase("spawn-failure")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        owned.ops.failSpawn = true
        try owned.ops.fireNextOneShot()
        if case .failed(let reason, _) = owned.model.state {
            try require(reason == "automatic-restart-spawn-failed",
                        "automatic spawn failure used the wrong reason")
        } else {
            throw HarnessFailure(description: "automatic spawn failure was not visible")
        }
        try require(!owned.model.automaticRecoveryActive,
                    "automatic replacement spawn failure entered a retry loop")
        try require(owned.ops.processes.count == 1,
                    "spawn failure created an unexpected replacement")
    }

    do {
        let owned = makeCase("log-reservation-failure")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        owned.ops.failReservation = true
        try owned.ops.fireNextOneShot()
        try require(!owned.model.automaticRecoveryActive,
                    "automatic log failure left recovery latched")
        try require(owned.model.canStart,
                    "automatic log failure permanently disabled manual Start")
        try require(owned.ops.processes.count == 1,
                    "automatic log failure created an unexpected replacement")
    }

    do {
        let owned = makeCase("cli-unavailable")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        owned.ops.executable = false
        try owned.ops.fireNextOneShot()
        try require(!owned.model.automaticRecoveryActive,
                    "missing CLI left automatic recovery latched")
        try require(owned.ops.processes.count == 1,
                    "missing CLI created an unexpected replacement")
        owned.ops.executable = true
        try require(owned.model.canStart,
                    "restored CLI did not re-enable manual Start")
    }

    do {
        let owned = makeCase("external-successor")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        putPid(
            owned.ops, directory: owned.directory, pid: 7_777,
            epoch: owned.ops.nowValue.timeIntervalSince1970 + 1)
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 1,
                    "automatic recovery launched beside an external successor")
        try require(!owned.model.automaticRecoveryActive,
                    "external successor left automatic recovery latched")
        try require(owned.model.state == .running(ours: false),
                    "external successor was not adopted as recorder authority")
    }

    do {
        let owned = makeCase("retirement-order")
        owned.model.flush()
        let auxiliary = owned.ops.processes[1]
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        try require(owned.ops.processes.count == 2,
                    "replacement spawned before failed log ownership retired")
        owned.ops.finish(auxiliary, status: 0)
        try require(owned.ops.processes.count == 3,
                    "replacement did not start after failed ownership retired")
    }

    do {
        let owned = makeCase("cancel-after-spawn")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        let replacement = owned.ops.processes[1]
        owned.model.cancelAutomaticRecovery()
        try require(replacement.terminateCount == 1,
                    "Cancel Recovery did not stop the starting replacement")
        owned.ops.finish(replacement, status: 0)
        try require(owned.ops.processes.count == 2,
                    "cancelled starting replacement spawned another generation")
    }

    do {
        let owned = makeCase("early-second-stall")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        let replacement = owned.ops.processes[1]
        let epoch = owned.ops.nowValue.timeIntervalSince1970
        putPid(owned.ops, directory: owned.directory, pid: replacement.pid, epoch: epoch)
        owned.model.refresh()
        removePid(owned.ops, directory: owned.directory, pid: replacement.pid)
        try owned.ops.putJSON(
            stoppedStatus(
                pid: replacement.pid, epoch: epoch,
                reason: RecorderModel.heartbeatStallExitReason),
            active(owned.directory, "onoats.status.json"))
        owned.ops.finish(replacement, status: 1)
        try require(owned.ops.processes.count == 2,
                    "second early stall entered an automatic restart loop")
        try require(!owned.model.automaticRecoveryActive,
                    "second early stall did not remain visibly failed")
        try owned.ops.fireNextOneShot()
        try require(!owned.model.automaticRecoveryActive,
                    "stale stability timer rearmed a failed replacement")
    }

    do {
        let owned = makeCase("replacement-startup-failure")
        try finish(owned, reason: RecorderModel.heartbeatStallExitReason)
        try owned.ops.fireNextOneShot()
        let replacement = owned.ops.processes[1]
        owned.ops.finish(replacement, status: 1)
        try require(owned.ops.processes.count == 2,
                    "replacement startup failure triggered an unbounded retry")
        try require(!owned.model.automaticRecoveryActive,
                    "replacement startup failure did not settle visibly")
    }
}

@MainActor
private func testPruningQuarantineStateSpace(_ root: URL) throws {
    for replacement in ["unchanged", "regular", "symlink", "missing", "occupied", "recreated"] {
        let ops = NativeSystemOps()
        let directory = root.appendingPathComponent("prune-" + replacement)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let path = directory.appendingPathComponent("log")
        let original = directory.appendingPathComponent("original")
        let target = directory.appendingPathComponent("target")
        try Data("old".utf8).write(to: path)
        try Data("target".utf8).write(to: target)
        ops.beforeLogQuarantine = { url in
            guard replacement != "unchanged" && replacement != "recreated" else { return }
            try! FileManager.default.moveItem(at: url, to: original)
            if replacement == "regular" || replacement == "occupied" {
                try! Data("replacement".utf8).write(to: url)
            } else if replacement == "symlink" {
                try! FileManager.default.createSymbolicLink(at: url, withDestinationURL: target)
            }
        }
        if replacement == "occupied" || replacement == "recreated" {
            ops.afterLogQuarantine = { url in
                try! Data("arrival".utf8).write(to: url)
            }
        }
        let deleted: Bool
        do {
            try ops.deleteRegularFile(at: path)
            deleted = true
        } catch { deleted = false }
        try require(deleted == (replacement == "unchanged" || replacement == "recreated"),
                    "pruning deletion disagreed with descriptor identity")
        if replacement == "regular" || replacement == "occupied" || replacement == "recreated" {
            let contents = try String(contentsOf: path, encoding: .utf8)
            try require(contents == (replacement == "regular" ? "replacement" : "arrival"),
                        "pruning deleted replacement")
        }
        if replacement == "occupied" {
            let candidates = try FileManager.default.contentsOfDirectory(at: directory,
                includingPropertiesForKeys: nil).filter { $0.lastPathComponent.hasPrefix(".onoats-prune-") }
            try require(candidates.count == 1, "raced candidate was lost instead of retained")
            let preserved = try String(contentsOf: candidates[0].appendingPathComponent("candidate"), encoding: .utf8)
            try require(preserved == "replacement", "quarantined replacement was destroyed")
        }
        let targetContents = try String(contentsOf: target, encoding: .utf8)
        try require(targetContents == "target",
                    "pruning touched symlink target")
    }
}

/// Counts reader calls and records whether any ran on the main thread.
private final class AudioReaderProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var callCount = 0
    private var sawMainThread = false
    let gate = DispatchSemaphore(value: 0)
    let blockFirstRead: Bool

    init(blockFirstRead: Bool) { self.blockFirstRead = blockFirstRead }

    var calls: Int { lock.lock(); defer { lock.unlock() }; return callCount }
    var readOnMainThread: Bool { lock.lock(); defer { lock.unlock() }; return sawMainThread }

    func read() -> AudioDeviceSnapshot {
        lock.lock()
        callCount += 1
        let n = callCount
        if Thread.isMainThread { sawMainThread = true }
        lock.unlock()
        if n == 1 && blockFirstRead { _ = gate.wait(timeout: .now() + 10) }
        return AudioDeviceSnapshot(
            micDevice: "mic-\(n)", outputDevice: "out",
            inputDevices: [AudioInputDevice(id: 7, name: "Fake Mic")], defaultInputID: 7)
    }
}

private func waitUntil(_ timeout: TimeInterval, _ condition: () -> Bool) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition() {
        if Date() > deadline { return false }
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
    }
    return true
}

private func testAudioDeviceMonitorNeverBlocksCallers() throws {
    let probe = AudioReaderProbe(blockFirstRead: true)
    final class Collected: @unchecked Sendable {
        let lock = NSLock()
        private var items: [AudioDeviceSnapshot] = []
        func add(_ s: AudioDeviceSnapshot) { lock.lock(); items.append(s); lock.unlock() }
        var count: Int { lock.lock(); defer { lock.unlock() }; return items.count }
        var lastMic: String? { lock.lock(); defer { lock.unlock() }; return items.last?.micDevice }
    }
    let collected = Collected()
    let monitor = AudioDeviceMonitor(read: { probe.read() }, observeSystem: false) { snapshot in
        collected.add(snapshot)
    }
    func publishedCount() -> Int { collected.count }

    monitor.start()
    try require(waitUntil(2) { probe.calls == 1 }, "monitor never started its first read")

    // The first read is stuck inside "CoreAudio". A caller must not wait on it.
    let began = Date()
    for _ in 0..<200 { monitor.requestRefresh() }
    try require(Date().timeIntervalSince(began) < 0.5,
                "requestRefresh blocked while a read was in flight")

    probe.gate.signal()
    try require(waitUntil(5) { publishedCount() == 2 },
                "expected the stalled read plus ONE coalesced read, got \(publishedCount())")
    _ = waitUntil(0.2) { false }  // settle: a third read would show up here
    try require(probe.calls == 2, "200 requests coalesced into \(probe.calls) reads, expected 2")
    let last = collected.lastMic
    try require(last == "mic-2", "latest read was not the one published last: \(last ?? "nil")")
    try require(!probe.readOnMainThread, "CoreAudio was read on the main thread")

    monitor.stop()
    monitor.requestRefresh()
    _ = waitUntil(0.2) { false }
    try require(probe.calls == 2, "a stopped monitor still read CoreAudio")
}

@MainActor
private func testModelReadsAudioDevicesOffTheMainActor(_ root: URL) throws {
    let directory = root.appendingPathComponent("audio-devices")
    let ops = FakeSystemOps()
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let probe = AudioReaderProbe(blockFirstRead: false)
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { probe.read() }))
    try require(waitUntil(5) { model.micDevice == "mic-1" },
                "the background snapshot never reached the model")
    try require(model.inputDevices.map(\.name) == ["Fake Mic"] && model.defaultInputID == 7,
                "snapshot fields were not applied")
    try require(!probe.readOnMainThread, "CoreAudio was read on the main thread")

    // The 1 s lifecycle poll must not touch CoreAudio at all, through the
    // injected reader OR directly: AudioDevices counts every round trip. Cover
    // the timer's own entry point (`refreshInBackground`, both the off-main
    // gather and its main-actor apply) as well as the inline `refresh()`.
    final class Gathers: @unchecked Sendable {
        let lock = NSLock()
        private var count = 0
        var calls: Int { lock.lock(); defer { lock.unlock() }; return count }
        func note() { lock.lock(); count += 1; lock.unlock() }
    }
    let gathers = Gathers()
    ops.readOffMain(RefreshReader(
        readData: { url, _ in
            if url.lastPathComponent == "onoats.pid" { gathers.note() }  // once per gather
            return nil
        },
        processIsAlive: { _ in false }, commandLine: { _ in .absent },
        runtimeStatus: { _, _ in .notInstalled }), on: .concurrent)
    try require(ops.scheduledIntervals.first == 1.0, "the lifecycle poll is not the first timer")
    let before = probe.calls
    let direct = AudioDevices.coreAudioCallCount
    for _ in 0..<5 { model.refresh() }
    for round in 1...3 {
        ops.pollActions[0]()  // the 1 s timer tick
        try require(waitUntil(5) { gathers.calls >= round }, "the background poll never gathered")
        _ = waitUntil(0.1) { false }  // let its main-actor apply run
    }
    try require(probe.calls == before, "the lifecycle poll read CoreAudio again")
    try require(AudioDevices.coreAudioCallCount == direct,
                "the lifecycle poll called AudioDevices directly (main-actor CoreAudio)")
    // Prove the counter can fail: a real read must move it.
    _ = AudioDevices.inputDevices()
    try require(AudioDevices.coreAudioCallCount > direct, "the CoreAudio call counter is dead")
}

private func testPickedMicSurvivesStaleReads() throws {
    final class Log: @unchecked Sendable {
        let lock = NSLock()
        private var seen: [(id: AudioObjectID, name: String)] = []
        private var current: AudioObjectID = 1
        let gate = DispatchSemaphore(value: 0)
        let listsPick: Bool
        private var reads = 0
        init(listsPick: Bool) { self.listsPick = listsPick }
        var readsStarted: Int { lock.lock(); defer { lock.unlock() }; return reads }
        private var calls: [AudioObjectID] = []
        var setCalls: [AudioObjectID] { lock.lock(); defer { lock.unlock() }; return calls }
        func read() -> AudioDeviceSnapshot {
            lock.lock(); reads += 1; let n = reads; let now = current; lock.unlock()
            if n == 1 { _ = gate.wait(timeout: .now() + 10) }  // a stuck read, old default
            // Enumeration can fail or miss a device while the default reads fine.
            let devices = listsPick
                ? [AudioInputDevice(id: 1, name: "Old"), AudioInputDevice(id: 7, name: "New")]
                : []
            return AudioDeviceSnapshot(
                micDevice: now == 7 ? "New" : "Old", outputDevice: "out",
                inputDevices: devices, defaultInputID: now)
        }
        func set(_ id: AudioObjectID, ok: Bool) -> Bool {
            lock.lock(); calls.append(id); if ok { current = id }; lock.unlock(); return ok
        }
        func publish(_ s: AudioDeviceSnapshot) {
            lock.lock(); seen.append((s.defaultInputID, s.micDevice)); lock.unlock()
        }
        var published: [(id: AudioObjectID, name: String)] {
            lock.lock(); defer { lock.unlock() }; return seen
        }
    }
    for succeeds in [true, false] {
        for listsPick in [true, false] {
            let cell = "set ok=\(succeeds) enumeration lists pick=\(listsPick)"
            let log = Log(listsPick: listsPick)
            let monitor = AudioDeviceMonitor(
                read: { log.read() }, observeSystem: false,
                setDefault: { log.set($0, ok: succeeds) }
            ) { log.publish($0) }
            monitor.start()
            // Wait until the stuck read is really running, so the pick lands while
            // it is in flight (the case that flipped the picker back).
            try require(waitUntil(2) { log.readsStarted >= 1 }, "the first read never started")
            monitor.setDefaultInput(AudioInputDevice(id: 7, name: "New"))  // behind the stuck read
            log.gate.signal()
            try require(waitUntil(5) { log.published.count >= 2 && log.setCalls == [7] },
                        "expected the stuck read then a post-set read (\(cell))")
            let seen = log.published
            // The stuck read described the old default (1) but must publish the
            // pick (7), under the picked name even when the list omits it.
            try require(seen.first?.id == 7 && seen.first?.name == "New",
                        "stale read flipped the picker back (\(cell)): \(seen)")
            // The post-set read is authoritative: 7 if the set worked, 1 if it failed.
            try require(seen.last?.id == (succeeds ? 7 : 1),
                        "post-set read did not report the real default (\(cell)): \(seen)")
            monitor.stop()
        }
    }
}

@MainActor
private func testSetMicDeviceUpdatesThePickerAtOnce(_ root: URL) throws {
    let directory = root.appendingPathComponent("audio-devices-set")
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let probe = AudioReaderProbe(blockFirstRead: true)  // snapshot never arrives in time
    defer { probe.gate.signal() }
    let model = RecorderModel(
        systemOps: FakeSystemOps(), userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { probe.read() }))
    model.setMicDevice(AudioInputDevice(id: 9, name: "Picked"))
    try require(model.defaultInputID == 9 && model.micDevice == "Picked",
                "the picker did not move until a CoreAudio read finished")
}

private final class MonitorBox: @unchecked Sendable { var monitor: AudioDeviceMonitor? }

/// A monitor for the model that never touches CoreAudio or the real default
/// input. `tap` sees each snapshot after it was handed to the main queue.
private func fakeMonitor(
    read: @escaping AudioDeviceMonitor.Reader,
    set: @escaping AudioDeviceMonitor.Setter = { _ in true },
    tap: (@Sendable (AudioDeviceSnapshot) -> Void)? = nil,
    keep: MonitorBox? = nil
) -> RecorderModel.AudioMonitorFactory {
    { publish in
        let monitor = AudioDeviceMonitor(read: read, observeSystem: false, setDefault: set) {
            publish($0)
            tap?($0)
        }
        keep?.monitor = monitor
        return monitor
    }
}

/// The pick must survive a snapshot that was published (so already queued on the
/// main queue) just before the pick landed: it still reports the old default.
@MainActor
private func testPickSurvivesAnAlreadyQueuedSnapshot(_ root: URL) throws {
    final class Taps: @unchecked Sendable {
        let lock = NSLock()
        private var items: [(epoch: Int, id: AudioObjectID)] = []
        func add(_ s: AudioDeviceSnapshot) {
            lock.lock(); items.append((s.pickEpoch, s.defaultInputID)); lock.unlock()
        }
        var seen: [(epoch: Int, id: AudioObjectID)] { lock.lock(); defer { lock.unlock() }; return items }
    }
    let directory = root.appendingPathComponent("audio-devices-queued")
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let fake = GatedSetFake()
    defer { fake.setGate.signal() }
    let taps = Taps()
    let model = RecorderModel(
        systemOps: FakeSystemOps(), userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(
            read: { fake.read() }, set: { fake.set($0) }, tap: { taps.add($0) }))
    // Park THIS thread (not its run loop) until the first snapshot has been
    // handed to the main queue, so it sits there unapplied while the pick lands.
    let deadline = Date().addingTimeInterval(5)
    while taps.seen.isEmpty && Date() < deadline { Thread.sleep(forTimeInterval: 0.005) }
    try require(taps.seen.first.map { $0.epoch == 0 && $0.id == 1 } == true,
                "the first snapshot was not an old-default, pre-pick one: \(taps.seen)")
    try require(!model.audioDevicesLoaded,
                "the first snapshot applied before the pick; the epoch guard was not exercised")
    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(waitUntil(2) { model.audioDevicesLoaded }, "the queued snapshot never applied")
    try require(model.defaultInputID == 9 && model.micDevice == "New",
                "a snapshot read before the pick flipped the picker back: "
                + "\(model.defaultInputID) \(model.micDevice)")
    fake.setGate.signal()
    try require(waitUntil(5) { taps.seen.contains { $0.epoch == 1 && $0.id == 9 } },
                "the post-set read did not report the new default: \(taps.seen)")
    try require(fake.setCalls == [9], "the pick never reached the setter: \(fake.setCalls)")
}

/// A system default input that a set changes once its gate opens. `accepts`:
/// the set returns success; `applies`: an accepted set becomes visible to reads.
private final class GatedSetFake: @unchecked Sendable {
    let lock = NSLock()
    let setGate = DispatchSemaphore(value: 0)
    private var sets: [AudioObjectID] = []
    private var current: AudioObjectID = 1
    private var accept = true
    private var apply = true
    var setCalls: [AudioObjectID] { lock.lock(); defer { lock.unlock() }; return sets }
    func configure(accepts: Bool, applies: Bool) {
        lock.lock(); accept = accepts; apply = applies; lock.unlock()
    }
    func read() -> AudioDeviceSnapshot {
        lock.lock(); let now = current; lock.unlock()
        let devices = [
            AudioInputDevice(id: 1, name: "Old"), AudioInputDevice(id: 5, name: "Other"),
            AudioInputDevice(id: 9, name: "New"),
        ]
        return AudioDeviceSnapshot(
            micDevice: devices.first { $0.id == now }?.name ?? "?", outputDevice: "out",
            inputDevices: devices, defaultInputID: now)
    }
    func set(_ id: AudioObjectID) -> Bool {
        lock.lock(); sets.append(id); lock.unlock()
        _ = setGate.wait(timeout: .now() + 10)  // a slow coreaudiod set
        lock.lock(); defer { lock.unlock() }
        if accept && apply { current = id }
        return accept
    }
}

@MainActor
private func makeAudioModel(
    _ root: URL, _ name: String, _ ops: FakeSystemOps, _ fake: GatedSetFake,
    keep: MonitorBox? = nil, choice: DirectoryChoice? = nil
) -> RecorderModel {
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let directory = root.appendingPathComponent(name)
    return RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { choice?.url ?? directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { fake.read() }, set: { fake.set($0) }, keep: keep))
}

@MainActor
private func testStartWaitsForAPendingMicChange(_ root: URL) throws {
    let ops = FakeSystemOps()
    let fake = GatedSetFake()
    defer { fake.setGate.signal() }
    let model = makeAudioModel(root, "audio-start-waits", ops, fake)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")

    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(waitUntil(5) { fake.setCalls == [9] }, "the set never started")
    model.start()
    _ = waitUntil(0.3) { false }
    try require(ops.requests.isEmpty, "Start spawned before the mic change reached the system")
    try require(model.startDeferred && !model.canStart && model.displayState == .starting,
                "a deferred Start still offered Start, or did not read as Starting")
    try requirePreparedUpdateBlocked(model, ops, "waiting Start")
    try require(model.startDeferred, "guarded Quit retired a waiting Start")
    model.start()  // a second click while deferred must not queue another spawn
    fake.setGate.signal()
    try require(waitUntil(5) { ops.requests.count == 1 && !model.startDeferred },
                "Start did not proceed once the set finished")
    _ = waitUntil(0.2) { false }
    try require(ops.requests.count == 1, "a double click spawned \(ops.requests.count) recorders")
    try require(model.flushNote == nil, "a confirmed mic change left a note: \(model.flushNote ?? "")")
}

/// A Start that waited records in the directory configured at its click, but
/// leaves the next-recording directory a later poll read in place.
@MainActor
private func testWaitingStartKeepsTheNextDirectory(_ root: URL) throws {
    let clicked = root.appendingPathComponent("audio-next-clicked")
    let changed = root.appendingPathComponent("audio-next-changed")
    let choice = DirectoryChoice(clicked)
    let ops = FakeSystemOps()
    let fake = GatedSetFake()
    defer { fake.setGate.signal() }
    let model = makeAudioModel(root, "audio-next", ops, fake, choice: choice)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")

    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(waitUntil(5) { fake.setCalls == [9] }, "the set never started")
    model.start()
    try require(model.startDeferred && model.nextDataDir == clicked,
                "the click did not wait, or did not show its directory as next")
    choice.url = changed
    model.refresh()
    try require(model.startDeferred && model.nextDataDir == changed,
                "the poll did not show the changed directory as next")
    fake.setGate.signal()
    try require(waitUntil(5) { ops.requests.count == 1 }, "the waiting Start never recorded")
    try require(ops.requests[0].environment?[RecorderModel.dataDirEnvironment] == clicked.path
                    && model.activeDataDir == clicked,
                "the Start did not record in the directory of its click")
    try require(model.nextDataDir == changed,
                "the Start pinned the next directory back to \(model.nextDataDir.path)")
}

/// Waits WITHOUT running the main run loop, so main-queue work (a monitor's
/// queued snapshot or wake) stays queued while the condition is reached.
private func park(_ timeout: TimeInterval, _ condition: () -> Bool) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition() {
        if Date() > deadline { return false }
        Thread.sleep(forTimeInterval: 0.002)
    }
    return true
}

/// A system default input driven step by step: sets and reads can each be
/// held, each target has its own set result, and the default can move later
/// (the HAL applying a set late, or another app changing it).
private final class ScriptedMic: @unchecked Sendable {
    let lock = NSLock()
    let setGate = DispatchSemaphore(value: 0)
    let readGate = DispatchSemaphore(value: 0)
    private var current: AudioObjectID = 1
    private var rules: [AudioObjectID: (accepts: Bool, applies: Bool)] = [:]
    private var holdingSets = false
    private var holdingReads = false
    private var unknownNext = false
    private var counts = (setsEntered: 0, setsDone: 0, readsEntered: 0, readsDone: 0)
    func rule(_ id: AudioObjectID, accepts: Bool, applies: Bool) {
        lock.lock(); rules[id] = (accepts, applies); lock.unlock()
    }
    func holdSets(_ hold: Bool) { lock.lock(); holdingSets = hold; lock.unlock() }
    func holdReads(_ hold: Bool) { lock.lock(); holdingReads = hold; lock.unlock() }
    func moveDefault(to id: AudioObjectID) { lock.lock(); current = id; lock.unlock() }
    func reportUnknownOnce() { lock.lock(); unknownNext = true; lock.unlock() }
    var setsEntered: Int { lock.lock(); defer { lock.unlock() }; return counts.setsEntered }
    var setsDone: Int { lock.lock(); defer { lock.unlock() }; return counts.setsDone }
    var readsEntered: Int { lock.lock(); defer { lock.unlock() }; return counts.readsEntered }
    var readsDone: Int { lock.lock(); defer { lock.unlock() }; return counts.readsDone }
    func read() -> AudioDeviceSnapshot {
        lock.lock(); counts.readsEntered += 1; let hold = holdingReads; lock.unlock()
        if hold { _ = readGate.wait(timeout: .now() + 10) }
        lock.lock()
        let id = unknownNext ? AudioObjectID(kAudioObjectUnknown) : current
        unknownNext = false
        counts.readsDone += 1
        lock.unlock()
        let devices = [
            AudioInputDevice(id: 1, name: "Old"), AudioInputDevice(id: 5, name: "Other"),
            AudioInputDevice(id: 9, name: "New"),
        ]
        return AudioDeviceSnapshot(
            micDevice: devices.first { $0.id == id }?.name ?? "?", outputDevice: "out",
            inputDevices: devices, defaultInputID: id)
    }
    func set(_ id: AudioObjectID) -> Bool {
        lock.lock(); counts.setsEntered += 1; let hold = holdingSets; lock.unlock()
        if hold { _ = setGate.wait(timeout: .now() + 10) }
        lock.lock(); defer { lock.unlock() }
        let rule = rules[id] ?? (accepts: true, applies: true)
        if rule.accepts && rule.applies { current = id }
        counts.setsDone += 1
        return rule.accepts
    }
    /// A cell's cleanup: nothing may stay blocked on the monitor's queue.
    func releaseAll() {
        holdSets(false)
        holdReads(false)
        for _ in 0..<4 { setGate.signal(); readGate.signal() }
    }
}

private final class WakeCount: @unchecked Sendable {
    let lock = NSLock()
    private var value = 0
    var count: Int { lock.lock(); defer { lock.unlock() }; return value }
    func add() { lock.lock(); value += 1; lock.unlock() }
}

/// Every read requested so far has published and moved the pick on: the
/// monitor's queue is serial, and a read requested now runs after them.
private func drainReads(_ monitor: AudioDeviceMonitor, _ mic: ScriptedMic) throws {
    let done = mic.readsDone
    monitor.requestRefresh()
    try require(park(2) { mic.readsDone > done }, "a requested read never ran")
    Thread.sleep(forTimeInterval: 0.05)  // its resolution step runs right after it returns
}

/// The monitor's record of the latest pick, across set results and what later
/// reads report: an outcome is always what the facts seen so far say, so a read
/// after a confirmation can take it back, and only the pick's own set and the
/// reads after it count.
private func testMicChangeResolutionStateSpace() throws {
    enum Later {
        case nothing, sameDefaultAgain, applied, movedElsewhere, unknownThenApplied
        case movedAwayAfterConfirming, shownAfterRejection
    }
    let cells: [(accepts: Bool, applies: Bool, later: Later,
                 afterSet: MicChangeOutcome?, afterRead: MicChangeOutcome?,
                 final: MicChangeOutcome?)] = [
        (true, true, .nothing, nil, .confirmed, .confirmed),
        (false, false, .nothing, .failed, .failed, .failed),
        (false, false, .shownAfterRejection, .failed, .failed, .confirmed),
        (true, false, .sameDefaultAgain, nil, nil, nil),
        (true, false, .applied, nil, nil, .confirmed),
        // Another device is not proof the pick failed: an earlier pick of ours
        // may be landing first, and this one can still follow.
        (true, false, .movedElsewhere, nil, nil, nil),
        (true, false, .unknownThenApplied, nil, nil, .confirmed),
        // The picked device unplugged after it was confirmed.
        (true, true, .movedAwayAfterConfirming, nil, .confirmed, nil),
    ]
    for c in cells {
        let cell = "accepts=\(c.accepts) applies=\(c.applies) later=\(c.later)"
        let mic = ScriptedMic()
        defer { mic.releaseAll() }
        mic.rule(9, accepts: c.accepts, applies: c.applies)
        let monitor = AudioDeviceMonitor(
            read: { mic.read() }, observeSystem: false, setDefault: { mic.set($0) }
        ) { _ in }
        monitor.start()
        try require(park(2) { mic.readsDone == 1 }, "first read never ran (\(cell))")
        try drainReads(monitor, mic)
        try require(monitor.micChange == MicChangeStatus(epoch: 0, outcome: .confirmed),
                    "with no pick the change did not read as resolved (\(cell))")
        mic.holdReads(true)
        let readsBefore = mic.readsEntered
        let wakes = WakeCount()
        mic.holdSets(true)
        let epoch = monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
        try require(park(2) { mic.setsEntered == 1 }, "the set never started (\(cell))")
        try require(monitor.whenMicChangeResolves { wakes.add() } != nil,
                    "a pick whose set is running woke a waiter at once (\(cell))")
        mic.holdSets(false)
        mic.setGate.signal()
        try require(park(2) { mic.setsDone == 1 && mic.readsEntered > readsBefore },
                    "no read followed the set (\(cell))")
        try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: c.afterSet),
                    "after the set returned: \(monitor.micChange) (\(cell))")
        try require(wakes.count == (c.afterSet == nil ? 0 : 1),
                    "woken \(wakes.count) times by the set returning (\(cell))")
        let readsDone = mic.readsDone
        mic.holdReads(false)
        mic.readGate.signal()
        try require(park(2) { mic.readsDone > readsDone }, "the post-set read never ran (\(cell))")
        Thread.sleep(forTimeInterval: 0.05)
        try require(monitor.micChange.outcome == c.afterRead,
                    "after the post-set read: \(String(describing: monitor.micChange.outcome)) (\(cell))")
        try require(wakes.count == (c.afterRead == nil ? 0 : 1),
                    "woken \(wakes.count) times by the post-set read (\(cell))")
        switch c.later {
        case .nothing:
            break
        case .sameDefaultAgain:  // device-list events and the fallback timer
            try drainReads(monitor, mic)
            try drainReads(monitor, mic)
        case .applied:  // the default-input listener's read
            mic.moveDefault(to: 9)
            try drainReads(monitor, mic)
        case .movedElsewhere:
            mic.moveDefault(to: 5)
            try drainReads(monitor, mic)
        case .unknownThenApplied:
            mic.reportUnknownOnce()
            try drainReads(monitor, mic)
            try require(monitor.micChange.outcome == nil,
                        "an unreadable default resolved the pick (\(cell))")
            mic.moveDefault(to: 9)
            try drainReads(monitor, mic)
        case .movedAwayAfterConfirming:
            mic.moveDefault(to: 1)
            try drainReads(monitor, mic)
        case .shownAfterRejection:
            mic.moveDefault(to: 9)
            try drainReads(monitor, mic)
        }
        try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: c.final),
                    "final \(monitor.micChange), expected \(String(describing: c.final)) (\(cell))")
        try require(wakes.count == (c.afterSet != nil || c.afterRead != nil || c.final != nil ? 1 : 0),
                    "a resolution must wake each waiter exactly once, got \(wakes.count) (\(cell))")
        try require(monitor.registeredWakeCount == (wakes.count == 0 ? 1 : 0),
                    "a woken waiter stayed registered, or an unwoken one was dropped (\(cell))")
        if c.final != nil {
            let late = WakeCount()
            try require(monitor.whenMicChangeResolves { late.add() } == nil && late.count == 1,
                        "a waiter registered after the resolution was not woken at once (\(cell))")
        } else {
            let cancelled = WakeCount()
            if let key = monitor.whenMicChangeResolves({ cancelled.add() }) {
                monitor.cancelWake(key)
            }
            mic.moveDefault(to: 9)
            try drainReads(monitor, mic)
            try require(monitor.micChange.outcome == .confirmed && wakes.count == 1
                            && cancelled.count == 0 && monitor.registeredWakeCount == 0,
                        "late apply: \(monitor.micChange) wakes \(wakes.count) "
                            + "cancelled \(cancelled.count) (\(cell))")
        }
        monitor.stop()
    }
    try testOvertakenPickKeepsItsOwnRecord()
}

/// An earlier pick's set returning never touches a later pick's record or pin,
/// even with a read queued between the two sets (it runs after the earlier set
/// and must still publish the later pick and leave it unresolved).
private func testOvertakenPickKeepsItsOwnRecord() throws {
    final class Published: @unchecked Sendable {
        let lock = NSLock()
        private var items: [AudioDeviceSnapshot] = []
        func add(_ s: AudioDeviceSnapshot) { lock.lock(); items.append(s); lock.unlock() }
        var all: [AudioDeviceSnapshot] { lock.lock(); defer { lock.unlock() }; return items }
    }
    let mic = ScriptedMic()
    defer { mic.releaseAll() }
    let published = Published()
    let monitor = AudioDeviceMonitor(
        read: { mic.read() }, observeSystem: false, setDefault: { mic.set($0) }
    ) { published.add($0) }
    monitor.start()
    try require(park(2) { mic.readsDone == 1 }, "first read never ran (overtaken pick)")
    Thread.sleep(forTimeInterval: 0.05)
    mic.rule(9, accepts: false, applies: false)  // pick A is rejected
    mic.holdSets(true)
    let first = monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
    try require(park(2) { mic.setsEntered == 1 }, "the first set never started")
    monitor.requestRefresh()  // queued between set A and set B
    let second = monitor.setDefaultInput(AudioInputDevice(id: 5, name: "Other"))
    let readsBefore = mic.readsDone
    let publishedBefore = published.all.count
    mic.setGate.signal()  // set A returns (rejected); the queued read runs; set B holds
    try require(park(2) { mic.setsDone == 1 && mic.readsDone > readsBefore && mic.setsEntered == 2 },
                "set A, then the queued read, then set B did not run in order")
    Thread.sleep(forTimeInterval: 0.05)
    try require(first < second && monitor.micChange == MicChangeStatus(epoch: second, outcome: nil),
                "an earlier pick's set result resolved a later pick: \(monitor.micChange)")
    let between = published.all.dropFirst(publishedBefore).first
    try require(between?.defaultInputID == 5 && between?.micDevice == "Other"
                    && between?.pickEpoch == second,
                "the read between the sets dropped the later pick's pin: \(String(describing: between))")
    mic.holdSets(false)
    mic.setGate.signal()
    try require(park(2) { monitor.micChange.outcome != nil }, "the later pick never resolved")
    try require(monitor.micChange == MicChangeStatus(epoch: second, outcome: .confirmed),
                "the later pick resolved as \(monitor.micChange)")
    monitor.stop()
}

@MainActor
private func makeScriptedModel(
    _ ops: FakeSystemOps, _ mic: ScriptedMic, _ directory: DirectoryChoice, keep: MonitorBox
) -> RecorderModel {
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    return RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory.url }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { mic.read() }, set: { mic.set($0) }, keep: keep))
}

/// What a started recording's panel note says about the latest mic pick.
private enum ExpectedMicNote { case none, failed, timedOut }

private func requireMicNote(
    _ note: String?, _ outcome: ExpectedMicNote, _ cell: String
) throws {
    switch outcome {
    case .none:
        try require(note == nil, "a confirmed or already noted change left a note (\(cell)): \(note ?? "")")
    case .failed:
        try require(note?.contains("microphone change failed") == true,
                    "expected the failed-change note (\(cell)), got \(note ?? "nil")")
    case .timedOut:
        try require(note?.contains("may use the previous microphone") == true,
                    "expected the not-confirmed note (\(cell)), got \(note ?? "nil")")
    }
}

private enum PickResult: CaseIterable { case visible, late, never, failed, hang }
private enum NewerPick: CaseIterable { case none, confirming, failing }
private enum StartTiming: CaseIterable {
    case beforeSetReturns, afterSetBeforeRead, afterNotVisibleRead, afterResolved
}

/// What a Start does for every way the mic change can go: pick A's set result
/// x a newer pick B made during the wait x when Start is clicked. The newer
/// pick always lands in the race that lost B's failure before: A resolves and
/// its wake is queued on the main queue, then B is picked and resolves, all
/// before the main queue runs. The deadline is the model's SystemOps one-shot.
@MainActor
private func testDeferredStartStateSpace(_ root: URL) throws {
    var index = 0
    for result in PickResult.allCases {
        for newer in NewerPick.allCases {
            for timing in StartTiming.allCases {
                if timing == .afterSetBeforeRead && result == .hang { continue }
                if timing == .afterNotVisibleRead && result != .late && result != .never { continue }
                if timing == .afterResolved
                    && ((result != .visible && result != .failed) || newer != .none) { continue }
                // A rejected set resolves when it returns, so this Start does
                // not wait and a newer pick cannot reach it.
                if timing == .afterSetBeforeRead && result == .failed && newer != .none { continue }
                index += 1
                try deferredStartCell(root, index, result, newer, timing)
            }
        }
    }
    try require(index == 33, "the state space shrank to \(index) cells")
}

@MainActor
private func deferredStartCell(
    _ root: URL, _ index: Int, _ result: PickResult, _ newer: NewerPick, _ timing: StartTiming
) throws {
    let cell = "A=\(result) B=\(newer) Start=\(timing)"
    let ops = FakeSystemOps()
    let mic = ScriptedMic()
    defer { mic.releaseAll() }
    let box = MonitorBox()
    let directory = DirectoryChoice(root.appendingPathComponent("mic-start-\(index)"))
    let model = makeScriptedModel(ops, mic, directory, keep: box)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied (\(cell))")
    guard let monitor = box.monitor else { throw HarnessFailure(description: "no monitor") }
    mic.rule(9, accepts: result != .failed, applies: result == .visible || result == .hang)
    mic.rule(5, accepts: newer != .failing, applies: true)
    mic.holdSets(timing == .beforeSetReturns || timing == .afterSetBeforeRead || result == .hang)
    let readsBeforePick = mic.readsDone
    let enteredBeforePick = mic.readsEntered
    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(park(2) { mic.setsEntered == 1 }, "the set never started (\(cell))")
    switch timing {
    case .beforeSetReturns:
        break
    case .afterSetBeforeRead:
        mic.holdReads(true)
        mic.holdSets(false)
        mic.setGate.signal()
        try require(park(2) { mic.setsDone == 1 && mic.readsEntered > enteredBeforePick },
                    "the post-set read never started (\(cell))")
    case .afterNotVisibleRead:
        try require(park(2) { mic.setsDone == 1 && mic.readsDone > readsBeforePick },
                    "the post-set read never ran (\(cell))")
        Thread.sleep(forTimeInterval: 0.05)
        try require(monitor.micChange.outcome == nil,
                    "a read not showing the pick resolved it (\(cell))")
    case .afterResolved:
        try require(park(2) { monitor.micChange.outcome != nil }, "the pick never resolved (\(cell))")
    }
    model.start()
    if timing == .afterResolved || (timing == .afterSetBeforeRead && result == .failed) {
        // The first recording after a pick notes how it went, whether the pick
        // resolved before or after the click.
        try require(ops.requests.count == 1 && !model.startDeferred,
                    "a Start after the pick resolved did not record at once (\(cell))")
        try requireMicNote(model.flushNote, result == .failed ? .failed : .none, cell)
        return
    }
    try require(ops.requests.isEmpty && model.startDeferred && !model.canStart
                    && model.state == .stopped && model.displayState == .starting,
                "Start did not wait for the unresolved pick, shown as Starting (\(cell))")
    try require(ops.oneShotActions.count == 1 && ops.oneShotActions[0].0 == model.micChangeWait,
                "the deadline was not scheduled through SystemOps (\(cell))")
    let deadline = ops.oneShotActions[0].1

    // Let pick A run its course.
    let readsBeforeRelease = mic.readsDone
    switch timing {
    case .beforeSetReturns where result != .hang:
        mic.holdSets(false)
        mic.setGate.signal()
    case .afterSetBeforeRead:
        mic.holdReads(false)
        mic.readGate.signal()
    default:
        break
    }
    if result == .late {
        // The post-set read still reports the old default; the HAL applies the
        // set later and the default-input listener reads again.
        if timing != .afterNotVisibleRead {
            try require(park(2) { mic.readsDone > readsBeforeRelease },
                        "the post-set read never ran (\(cell))")
        }
        _ = waitUntil(0.2) { false }
        try require(ops.requests.isEmpty && model.startDeferred,
                    "Start recorded while the accepted pick was not visible yet (\(cell))")
        mic.moveDefault(to: 9)
        monitor.requestRefresh()
    }
    if newer != .none {
        if result != .never && result != .hang {
            try require(park(2) { monitor.micChange.outcome != nil }, "pick A never resolved (\(cell))")
        }
        model.setMicDevice(AudioInputDevice(id: 5, name: "Other"))
        if result != .hang {
            try require(park(2) { monitor.micChange.epoch == 2 && monitor.micChange.outcome != nil },
                        "pick B never resolved (\(cell))")
        }
    }
    let expected: ExpectedMicNote
    switch (result, newer) {
    case (.hang, _): expected = .timedOut
    case (_, .confirming): expected = .none
    case (_, .failing): expected = .failed
    case (.never, .none): expected = .timedOut
    case (.failed, .none): expected = .failed
    default: expected = .none
    }
    if expected == .timedOut {
        _ = waitUntil(0.3) { false }
        try require(ops.requests.isEmpty && model.startDeferred,
                    "Start recorded before its deadline with the pick unresolved (\(cell))")
        try ops.fireNextOneShot()
    } else {
        try require(waitUntil(5) { !model.startDeferred }, "the waiting Start never decided (\(cell))")
        try require(deadline.cancelled, "a decided Start left its deadline armed (\(cell))")
    }
    try require(ops.requests.count == 1 && !model.startDeferred && model.displayState == .starting,
                "expected one recorder starting (\(cell)), got \(ops.requests.count) \(model.displayState)")
    try requireMicNote(model.flushNote, expected, cell)
}

private enum RecorderDuringWait: CaseIterable {
    case stopped, owned
    /// A CLI recorder starts in the launch directory and no poll has run
    /// since: the app cannot see it, and the CLI's directory lock refuses the
    /// spawn (the accepted bound).
    case appearsUnpolled
    /// As above, and the 1 s poll then adopts it.
    case appears
    /// A poll adopts a CLI recorder in the newly configured directory, and it
    /// is still running when the Start decides.
    case adoptedElsewhere
    /// As above, but a later poll sees that recorder gone before the pick
    /// resolves: the Start was spent when the recorder showed.
    case adoptedElsewhereThenExits
}

/// The rest of the Start's world while it waits: the recorder (none, ours
/// already running, a CLI one that appears in the launch directory with or
/// without a poll after it, or one adopted in the newly configured directory
/// that keeps running or exits), Quit (none, or waiting for a helper), and the
/// configured data directory (unchanged, or changed during the wait), for a
/// pick that resolves and one that times out. The Start stands down the moment
/// the panel shows a recorder (even one that exits again before the pick
/// resolves), and otherwise launches where it was clicked.
@MainActor
private func testDeferredStartLifecycleStateSpace(_ root: URL) throws {
    var index = 0
    for resolves in [true, false] {
        for recorder in RecorderDuringWait.allCases {
            for quit in [false, true] {
                for directoryChanges in [false, true] {
                    // Only a changed directory has an elsewhere for a poll to adopt.
                    if !directoryChanges
                        && (recorder == .adoptedElsewhere || recorder == .adoptedElsewhereThenExits) {
                        continue
                    }
                    index += 1
                    try lifecycleCell(root, index, resolves, recorder, quit, directoryChanges)
                }
            }
        }
    }
    try require(index == 40, "the lifecycle state space shrank to \(index) cells")
}

@MainActor
private func lifecycleCell(
    _ root: URL, _ index: Int, _ resolves: Bool, _ recorder: RecorderDuringWait,
    _ quit: Bool, _ directoryChanges: Bool
) throws {
    let cell = "resolves=\(resolves) recorder=\(recorder) quit=\(quit) dirChanges=\(directoryChanges)"
    let ops = FakeSystemOps()
    let mic = ScriptedMic()
    defer { mic.releaseAll() }
    let box = MonitorBox()
    let launch = root.appendingPathComponent("mic-life-\(index)-a")
    let directory = DirectoryChoice(launch)
    let model = makeScriptedModel(ops, mic, directory, keep: box)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied (\(cell))")
    guard let monitor = box.monitor else { throw HarnessFailure(description: "no monitor") }
    mic.rule(9, accepts: true, applies: resolves)
    var helper: FakeProcess?
    if quit {
        // A Flush helper for a CLI recorder that has since exited keeps Quit waiting.
        putPid(ops, directory: launch, pid: 88, epoch: 40)
        model.refresh()
        model.flush()
        helper = ops.processes.last
        removePid(ops, directory: launch, pid: 88)
        model.refresh()
        try require(helper != nil && model.state == .stopped && model.canStart,
                    "Quit setup failed (\(cell))")
    }
    if recorder == .owned {
        model.start()
        try require(model.isOwnedSession, "our recorder did not spawn (\(cell))")
    }
    let spawnsBefore = ops.requests.count
    mic.holdSets(true)
    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(park(2) { mic.setsEntered == 1 }, "the set never started (\(cell))")
    model.start()
    if recorder == .owned {
        try require(!model.startDeferred && ops.requests.count == spawnsBefore,
                    "a Start while our recorder runs was not refused (\(cell))")
        return
    }
    try require(model.startDeferred, "Start did not wait (\(cell))")
    let elsewhere = root.appendingPathComponent("mic-life-\(index)-b")
    if directoryChanges { directory.url = elsewhere }
    switch recorder {
    case .appearsUnpolled:
        putPid(ops, directory: launch, pid: 77, epoch: 50)
    case .appears:
        putPid(ops, directory: launch, pid: 77, epoch: 50)
        model.refresh()  // the 1 s poll, which reads the configured directory
    case .adoptedElsewhere, .adoptedElsewhereThenExits:
        putPid(ops, directory: elsewhere, pid: 66, epoch: 45)
        model.refresh()
        try require(model.state == .running(ours: false) && model.activeDataDir?.path == elsewhere.path,
                    "the poll did not adopt the recorder in the new directory (\(cell))")
        try require(!model.startDeferred, "the adopted recorder did not retire the Start (\(cell))")
        if recorder == .adoptedElsewhereThenExits {
            removePid(ops, directory: elsewhere, pid: 66)
            model.refresh()
            try require(model.state == .stopped, "the poll did not see the recorder exit (\(cell))")
        }
    case .stopped, .owned:
        break
    }
    let shown = model.state == .running(ours: false) || recorder == .adoptedElsewhereThenExits
    if quit {
        model.quitApp()
        try require(ops.applicationTerminations == 0, "Quit did not wait for the helper (\(cell))")
        try require(!model.startDeferred && !model.canStart,
                    "Quit left a Start waiting or offered (\(cell))")
        model.start()
        try require(!model.startDeferred && ops.requests.count == spawnsBefore,
                    "a Start was accepted while Quit waits (\(cell))")
    }
    mic.holdSets(false)
    mic.setGate.signal()
    if resolves {
        try require(park(2) { monitor.micChange.outcome != nil }, "the pick never resolved (\(cell))")
        _ = waitUntil(0.3) { !model.startDeferred }
    } else {
        _ = waitUntil(0.2) { false }
        try ops.fireNextOneShot()
    }
    _ = waitUntil(0.2) { false }
    try require(!model.startDeferred, "the Start is still waiting (\(cell))")
    if quit {
        try require(ops.requests.count == spawnsBefore, "a waiting Start spawned after Quit (\(cell))")
        if let helper { ops.finish(helper, status: 0) }
        try require(ops.applicationTerminations == 1, "Quit never completed (\(cell))")
    } else if shown {
        try require(recorder == .appears ? !directoryChanges : recorder != .appearsUnpolled,
                    "the model showed a recorder it should not (\(cell))")
        let exited = recorder == .adoptedElsewhereThenExits
        try require(ops.requests.count == spawnsBefore && model.flushNote == nil
                        && model.state == (exited ? .stopped : .running(ours: false)),
                    "did not stand down for the recorder the panel showed (\(cell)): \(model.state)")
    } else {
        // Nothing shown: it launches where it was clicked. A recorder the poll
        // has not seen (or reads in another directory) is refused by the CLI.
        try require(ops.requests.count == spawnsBefore + 1
                        && ops.requests.last?.environment?[RecorderModel.dataDirEnvironment]
                            == launch.path,
                    "the Start did not launch in the directory it was clicked with (\(cell))")
    }
}

/// A serial runner the test steps by hand: a monitor's reads and sets, or the
/// model's off-main poll reads, run exactly when, and in the order, a sequence
/// says.
private final class ManualSerialRunner: @unchecked Sendable {
    private var blocks: [@Sendable () -> Void] = []
    var count: Int { blocks.count }
    func enqueue(_ block: @escaping @Sendable () -> Void) { blocks.append(block) }
    func runNext() { blocks.removeFirst()() }
    func run(at index: Int) { blocks.remove(at: index)() }
    var background: BackgroundRunner { BackgroundRunner { [self] block in self.enqueue(block) } }
}

/// What a queued main-actor item is, for the explorer's spec. Wakes and
/// deadline callbacks name the Start they belong to; a fired deadline's
/// callback is queued as a task that cancelling the timer no longer stops.
private enum MainItem: Equatable {
    case snapshot, wake(start: Int), deadline(start: Int)
    case untagged
}

/// Main-actor work the model hands over, delivered one item at a time in
/// order, as the main queue would.
private final class ManualMainHop: @unchecked Sendable {
    private var items: [(tag: MainItem, work: @MainActor () -> Void)] = []
    var count: Int { items.count }
    var tags: [MainItem] { items.map(\.tag) }
    var hop: MainActorHop { MainActorHop { [self] work in self.items.append((.untagged, work)) } }
    func enqueue(_ tag: MainItem, _ work: @escaping @MainActor () -> Void) { items.append((tag, work)) }
    /// Names the items queued from `index` on (`tag` gets each one's offset).
    func tag(from index: Int, _ tag: (Int) -> MainItem) {
        for i in index..<items.count { items[i].tag = tag(i - index) }
    }
    @MainActor @discardableResult func deliverNext() -> MainItem {
        let item = items.removeFirst()
        item.work()
        return item.tag
    }
}

/// The system default input with every answer chosen by the sequence.
private final class ChosenSystem: @unchecked Sendable {
    static let old = AudioInputDevice(id: 1, name: "Built-in")
    static let usb = AudioInputDevice(id: 5, name: "USB")
    static let headset = AudioInputDevice(id: 9, name: "Headset")
    static let display = AudioInputDevice(id: 7, name: "Display")
    static let all = [old, usb, headset, display]
    var nextSetAccepted = true
    var nextRead = old.id
    /// Runs inside the read, after the default was read and before the device
    /// list is: a device change the read overlaps.
    var duringRead: (() -> Void)?
    private var reads = 0
    func read() -> AudioDeviceSnapshot {
        reads += 1
        duringRead?()
        // Every other read lists only a device nothing picks or reports, so the
        // picker must keep its own selection among its options.
        let listed = reads % 2 == 0 ? Self.all : [Self.display]
        return AudioDeviceSnapshot(
            micDevice: Self.all.first { $0.id == nextRead }?.name ?? "<none>",
            outputDevice: "out", inputDevices: listed, defaultInputID: nextRead)
    }
    func set(_ id: AudioObjectID) -> Bool { nextSetAccepted }
}

private enum InterleavingStep: Equatable, CustomStringConvertible {
    case pick(AudioObjectID), setReturns(accepted: Bool), read(AudioObjectID, overlapped: Bool)
    case deviceChange, start, fireDeadline, quit, deliver, adopt, stopRecording, externalExits
    case exit, helperExits
    // The checks of the CLI (`CheckSpec`).
    case recheck, otherModel, otherCLI, answer(Int, good: Bool)
    var description: String {
        switch self {
        case .pick(let id): return "pick(\(id))"
        case .setReturns(let ok): return ok ? "set-ok" : "set-rejected"
        case .read(let id, let overlapped): return overlapped ? "read(\(id))+change" : "read(\(id))"
        case .deviceChange: return "device-change"
        case .start: return "start"
        case .fireDeadline: return "deadline-fires"
        case .quit: return "quit"
        case .deliver: return "deliver"
        case .adopt: return "adopt"
        case .stopRecording: return "stop-recording"
        case .externalExits: return "external-exits"
        case .exit: return "exit"
        case .helperExits: return "helper-exits"
        case .recheck: return "recheck"
        case .otherModel: return "other-model"
        case .otherCLI: return "other-cli"
        case .answer(let index, let good): return "answer(\(index), \(good ? "good" : "bad"))"
        }
    }
}

/// The contract's account of the checks of the app's own runtime: the last answers and the
/// asks that are open, in order. `current` is false for an ask that a later one replaced.
private struct CheckSpec {
    struct Ask { let isVersion: Bool; var current = true }
    var asks: [Ask] = []
    var versionFits = true
    /// nil: not known, which never refuses.
    var modelHere: Bool? = true
    /// The user configured a CLI of their own: only its first version answer matters.
    var explicit = false
    var versionKnown = true
    var refusal: StartRefusal? { versionKnown ? waitingRefusal : .checking }
    /// A waiting Start keeps the last answers while the new CLI is asked.
    var waitingRefusal: StartRefusal? {
        if explicit { return nil }
        if !versionFits { return .wrongVersion(.found("1.9.1")) }
        return modelHere == false ? .modelMissing : nil
    }
    mutating func drop(version: Bool) {
        for i in asks.indices where asks[i].isVersion == version { asks[i].current = false }
    }
    mutating func ask(version: Bool) {
        drop(version: version)
        asks.append(Ask(isVersion: version))
    }
}

/// One model + monitor driven step by step, with the contract's own account
/// kept alongside to check the code against: the mic outcome derived from the
/// trace (`oracle`), the recorder the poll adopted (`external`) and the Start
/// state machine (`waiting`).
@MainActor
private final class InterleavingWorld {
    static let usb = ChosenSystem.usb.id
    static let headset = ChosenSystem.headset.id
    static let externalPid: Int32 = 70
    static let plainReads: [AudioObjectID] = [
        ChosenSystem.old.id, usb, headset, AudioObjectID(kAudioObjectUnknown),
    ]
    /// A device change overlapping a read matters when the read shows a pick.
    static let overlappedReads: [AudioObjectID] = [usb, headset]
    /// Exploration starts from each of these, so short suffixes reach a Start
    /// waiting on a set, a Start whose wake is queued over a confirmed pick, a
    /// decided Start whose fired deadline's callback is still queued, and a
    /// waiting Start the poll's adopted recorder retired (that recorder then
    /// stopped from the panel or exiting before the pick resolves).
    static let seeds: [(name: String, steps: [InterleavingStep])] = {
        let wakeQueued: [InterleavingStep] = [
            .pick(usb), .start, .setReturns(accepted: true), .read(usb, overlapped: false),
        ]
        return [
            ("fresh", []),
            ("a Start waits on a queued set", [.pick(usb), .start]),
            ("a Start's wake is queued over a confirmed pick", wakeQueued),
            ("a decided Start's fired deadline is still queued",
             wakeQueued + [.fireDeadline, .deliver, .deliver, .helperExits, .exit]),
            ("an adopted recorder retired a waiting Start", [.pick(usb), .start, .adopt]),
        ]
    }()

    let ops = FakeSystemOps()
    let runner = ManualSerialRunner()
    let main = ManualMainHop()
    let system = ChosenSystem()
    let directory: URL
    let model: RecorderModel
    let monitor: AudioDeviceMonitor
    let maxPicks: Int
    let maxStarts: Int
    private enum Block: Equatable { case read, set }
    private var blocks: [Block] = [.read]
    private var picks = 0, starts = 0, quit = false
    // The spec. `reported`: the latest pick a recording noted. `waiting`: the
    // Start waiting (its serial; 0 for none), `deadlinePassed` its deadline's
    // callback delivered. `external`: the poll shows a CLI recorder.
    private var reported = 0
    private var waiting = 0
    private var deadlinePassed = false
    private var external = false
    private var startSerial = 0
    /// Each deadline's Start; holding the handle keeps its identifier unique.
    private var owners: [ObjectIdentifier: (handle: PollHandle, start: Int)] = [:]
    private var recorder: FakeProcess?
    private var helper: FakeProcess?
    /// The Stop Recording helper for the adopted recorder; it returns once
    /// that recorder has exited.
    private var stopHelper: FakeProcess?
    /// The trace index of the latest Start click the model offered.
    private var lastClick: Int?
    /// Quit finished: the app is gone and the sequence ends.
    var terminated: Bool { ops.applicationTerminations > 0 }
    private(set) var trace: [InterleavingStep] = []
    /// Not nil when the sequences also step the checks of a managed runtime.
    private var spec: CheckSpec?
    private var rechecks = 0, otherModels = 0
    private let defaults: UserDefaults

    /// The latest pick's outcome from the trace alone, not from the monitor's
    /// record or its update rule: sets run in pick order, so the k-th set to
    /// return is the k-th pick's; after the latest pick's own set returned and
    /// after the latest device change (a notification, or one a read
    /// overlapped), the last read that neither failed nor overlapped a change
    /// names the default. A device change since the pick leaves even a
    /// rejected set unresolved until such a read.
    var oracle: MicChangeStatus {
        var epoch = 0, target = AudioObjectID(kAudioObjectUnknown), picked = -1
        for (index, step) in trace.enumerated() {
            guard case .pick(let id) = step else { continue }
            (epoch, target, picked) = (epoch + 1, id, index)
        }
        if epoch == 0 { return MicChangeStatus(epoch: 0, outcome: .confirmed) }
        var setsSeen = 0
        guard let ownSet = trace.firstIndex(where: { step in
            guard case .setReturns = step else { return false }
            setsSeen += 1
            return setsSeen == epoch
        }), case .setReturns(let accepted) = trace[ownSet] else {
            return MicChangeStatus(epoch: epoch, outcome: nil)
        }
        let lastChange = trace.lastIndex { step in
            if case .deviceChange = step { return true }
            if case .read(_, true) = step { return true }
            return false
        }
        let from = max(ownSet, (lastChange ?? -1) + 1)
        let shown = trace[from...].reversed().lazy.compactMap { step -> AudioObjectID? in
            guard case .read(let id, false) = step, id != kAudioObjectUnknown else { return nil }
            return id
        }.first
        if shown == target { return MicChangeStatus(epoch: epoch, outcome: .confirmed) }
        if accepted || (shown == nil && (lastChange ?? -1) > picked) {
            return MicChangeStatus(epoch: epoch, outcome: nil)
        }
        return MicChangeStatus(epoch: epoch, outcome: .failed)
    }
    /// A Start may record now as far as the mic goes.
    private var micReady: Bool {
        let latest = oracle
        return latest.epoch <= reported || latest.outcome != nil || deadlinePassed
    }
    private var recorderSpawns: Int { ops.requests.filter { $0.arguments.first == "bot" }.count }
    private var deadlines: [(TimeInterval, FakePoll, @MainActor () -> Void)] {
        ops.oneShotActions.filter { $0.0 == model.micChangeWait && !$0.1.cancelled }
    }

    init(
        directory: URL, defaults: UserDefaults, maxPicks: Int = 2, maxStarts: Int = 2,
        checks: Bool = false
    ) throws {
        self.defaults = defaults
        if checks {
            spec = CheckSpec()
            ops.runtime = .ready(InstalledRuntime(
                name: RuntimeDirectoryName(version: "1.9.0", id: "0123abcd"), addons: [.whisper]))
            try? FileManager.default.removeItem(at: ConfigStore.configURL)
        }
        self.directory = directory
        self.maxPicks = maxPicks
        self.maxStarts = maxStarts
        ops.hop = main.hop
        let box = MonitorBox()
        let (runner, system) = (runner, system)
        model = RecorderModel(
            systemOps: ops, userDefaults: defaults, resolveDataDir: { directory },
            appVersion: "1.9.0", startPolling: false,
            makeAudioMonitor: { publish in
                let monitor = AudioDeviceMonitor(
                    read: { system.read() }, observeSystem: false,
                    setDefault: { system.set($0) }, runSerially: runner.background,
                    publish: publish)
                box.monitor = monitor
                return monitor
            })
        guard let monitor = box.monitor else { throw HarnessFailure(description: "no monitor") }
        self.monitor = monitor
        try require(main.count == 1, "the launch cleanup did not run")
        main.deliverNext()
        runner.runNext()  // the first read: the old default
        blocks = []
        main.deliverNext()
        // A Flush helper still running, so Quit waits (the app stays up and must
        // refuse every Start) until the helper exits.
        putPid(ops, directory: directory, pid: 88, epoch: 40)
        model.refresh()
        model.flush()
        helper = ops.processes.last
        removePid(ops, directory: directory, pid: 88)
        model.refresh()
        try require(model.audioDevicesLoaded && model.canStart && ops.processes.count == 1,
                    "interleaving setup failed")
        ops.holdChecks = true
    }

    var enabled: [InterleavingStep] {
        guard !terminated else { return [] }
        var out: [InterleavingStep] = []
        if let spec {
            // The mic's own answers are explored without the checks; here two reads do.
            if picks < maxPicks { out.append(.pick(Self.usb)) }
            switch blocks.first {
            case .set?: out += [.setReturns(accepted: true), .setReturns(accepted: false)]
            case .read?: out += [.read(Self.usb, overlapped: false), .read(ChosenSystem.old.id, overlapped: false)]
            case nil: break
            }
            if rechecks < 2 { out.append(.recheck) }
            if otherModels < 1 { out.append(.otherModel) }
            if !spec.explicit { out.append(.otherCLI) }
            for index in spec.asks.indices { out += [.answer(index, good: true), .answer(index, good: false)] }
            return out + lifecycleSteps
        }
        if picks < maxPicks { out += [.pick(Self.usb), .pick(Self.headset)] }
        switch blocks.first {
        case .set?: out += [.setReturns(accepted: true), .setReturns(accepted: false)]
        case .read?:
            out += Self.plainReads.map { .read($0, overlapped: false) }
            out += Self.overlappedReads.map { .read($0, overlapped: true) }
        case nil: break
        }
        out.append(.deviceChange)
        return out + lifecycleSteps
    }

    private var lifecycleSteps: [InterleavingStep] {
        var out: [InterleavingStep] = []
        if starts < maxStarts { out.append(.start) }
        if !deadlines.isEmpty { out.append(.fireDeadline) }
        if !quit { out.append(.quit) }
        if main.count > 0 { out.append(.deliver) }
        if external {
            out.append(.externalExits)
            if !model.stopRequested { out.append(.stopRecording) }
        } else if recorder?.isRunning != true {
            out.append(.adopt)
        }
        if recorder?.isRunning == true { out.append(.exit) }
        if helper?.isRunning == true { out.append(.helperExits) }
        return out
    }

    func fail(_ message: String) -> HarnessFailure {
        HarnessFailure(description: "\(message) after \(trace)")
    }

    private struct Before {
        let spawns: Int, deferred: Bool, canStart: Bool, micReady: Bool
        let blocking: Int, reservations: Int, wakes: Int, note: String?, state: RecorderState
    }

    func perform(_ step: InterleavingStep) throws {
        trace.append(step)
        let before = Before(
            spawns: recorderSpawns, deferred: model.startDeferred, canStart: model.canStart,
            micReady: micReady, blocking: ops.blockingCalls, reservations: ops.reservations,
            wakes: monitor.registeredWakeCount, note: model.flushNote, state: model.state)
        let queued = main.count
        var delivered: MainItem?
        switch step {
        case .pick(let id):
            picks += 1
            model.setMicDevice(ChosenSystem.all.first { $0.id == id }!)
            blocks.append(.set)
            guard model.defaultInputID == id else { throw fail("a pick did not show at once") }
        case .setReturns(let ok):
            guard blocks.first == .set else { throw fail("no set queued") }
            blocks.removeFirst()
            system.nextSetAccepted = ok
            runner.runNext()
            if !blocks.contains(.read) { blocks.append(.read) }
            main.tag(from: queued) { _ in .wake(start: waiting) }
        case .read(let id, let overlapped):
            guard blocks.first == .read else { throw fail("no read queued") }
            blocks.removeFirst()
            system.nextRead = id
            let monitor = monitor
            system.duringRead = overlapped ? { monitor.noteDeviceChange() } : nil
            runner.runNext()
            system.duringRead = nil
            // The notification queued the read that decides instead.
            if overlapped { blocks.append(.read) }
            main.tag(from: queued) { $0 == 0 ? .snapshot : .wake(start: waiting) }
        case .deviceChange:
            // A read already queued coalesces with the one this asks for.
            monitor.noteDeviceChange()
            if !blocks.contains(.read) { blocks.append(.read) }
        case .start:
            starts += 1
            model.start()
        case .fireDeadline:
            guard let index = ops.oneShotActions.firstIndex(where: {
                $0.0 == model.micChangeWait && !$0.1.cancelled
            }) else { throw fail("no deadline armed") }
            let (_, poll, action) = ops.oneShotActions.remove(at: index)
            main.enqueue(.deadline(start: owners[ObjectIdentifier(poll)]?.start ?? 0), action)
        case .quit:
            quit = true
            model.quitApp()
        case .deliver:
            delivered = main.deliverNext()
        case .adopt:
            // The 1 s poll's result: a CLI recorder runs in the data directory.
            putPid(ops, directory: directory, pid: Self.externalPid, epoch: 45)
            model.refresh()
            external = true
            guard model.state == .running(ours: false) else { throw fail("the poll did not adopt") }
        case .stopRecording:
            model.stopExternal()
            stopHelper = ops.processes.last
            guard model.stopRequested, stopHelper?.isRunning == true else {
                throw fail("Stop Recording did not ask the CLI to stop the adopted recorder")
            }
        case .externalExits:
            removePid(ops, directory: directory, pid: Self.externalPid)
            model.refresh()
            external = false
            if let stop = stopHelper { ops.finish(stop, status: 0) }
            stopHelper = nil
            switch model.state {
            case .stopped, .failed: break
            default: throw fail("the poll still shows \(model.state)")
            }
        case .exit:
            ops.finish(recorder!, status: 0)
        case .helperExits:
            ops.finish(helper!, status: 0)
        case .recheck:
            rechecks += 1
            model.recheckCommandLine()
            spec?.ask(version: true)
            if spec?.versionKnown == true { spec?.ask(version: false) }
        case .otherCLI:
            defaults.set("/opt/onoats", forKey: OnoatsCLI.defaultsKey)
            model.refresh()
            spec?.explicit = true
            spec?.versionKnown = false
            spec?.modelHere = nil
            spec?.drop(version: false)
            spec?.ask(version: true)
        case .otherModel:
            otherModels += 1
            try FileManager.default.createDirectory(
                at: ConfigStore.configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data("[stt]\nmodel = \"small\"\n".utf8).write(to: ConfigStore.configURL)
            model.refresh()
            spec?.modelHere = nil
            if spec?.versionKnown == true { spec?.ask(version: false) }
        case .answer(let index, let good):
            let ask = spec!.asks.remove(at: index)
            guard ops.heldChecks.indices.contains(index),
                  (ops.heldChecks[index].arguments == ["--version"]) == ask.isVersion
            else { throw fail("the open checks are \(ops.heldChecks.map(\.arguments))") }
            ops.answerCheck(index, .success(checkResult(
                ask.isVersion ? "onoats 1.9.\(good ? 0 : 1)\n" : modelJSON(cached: good))))
            if ask.current {
                if ask.isVersion {
                    // The model is asked for once the new CLI said what it is.
                    if spec?.versionKnown == false { spec?.ask(version: false) }
                    spec?.versionKnown = true
                    spec?.versionFits = good
                } else {
                    spec?.modelHere = good
                }
            }
        }
        if let spec, spec.asks.count != ops.heldChecks.count {
            throw fail("\(ops.heldChecks.count) checks are open, not \(spec.asks.count)")
        }
        if main.tags.contains(.untagged) { throw fail("\(step) queued unexpected main-actor work") }
        try check(step, before, delivered)
    }

    private enum Expect { case nothing, spawn, waits, retires, stays }

    private func check(_ step: InterleavingStep, _ before: Before, _ delivered: MainItem?) throws {
        guard runner.count == blocks.count else { throw fail("the serial runner holds unexpected blocks") }
        // The monitor's record agrees with the outcome derived from the trace.
        guard monitor.micChange == oracle else {
            throw fail("record \(monitor.micChange), oracle \(oracle)")
        }
        // I5: the picker's selection is always one of its options.
        let selected = model.defaultInputID
        guard selected == kAudioObjectUnknown || model.inputDevices.contains(where: { $0.id == selected })
        else { throw fail("the picker selects \(selected), which is not among \(model.inputDevices)") }

        // What the spec says this step does to the Start. A waiting Start is
        // retired, with no note, as soon as the poll shows a recorder or Quit
        // begins; otherwise it decides only on its own wake or deadline: it
        // records if the mic is ready or the deadline passed, and waits otherwise.
        var expect = Expect.stays
        switch (step, delivered) {
        case (.start, _):
            if !before.canStart {
                expect = .nothing
            } else {
                guard !quit, !external, recorder?.isRunning != true else {
                    throw fail("Start was offered while Quit waits or a recorder shows")
                }
                lastClick = trace.count - 1
                if before.micReady {
                    expect = .spawn
                } else {
                    startSerial += 1
                    (waiting, deadlinePassed) = (startSerial, false)
                    expect = .waits
                }
            }
        case (.quit, _), (.adopt, _):
            // The model now shows a recorder (or quits): the click is spent.
            if waiting != 0 { expect = .retires }
        case (.otherModel, _):
            // The waiting click was made for another model.
            if waiting != 0 { expect = .retires }
        case (.answer, _):
            if waiting != 0, spec?.waitingRefusal != nil { expect = .retires }
        case (.deliver, .wake(let s)?) where s == waiting && s != 0:
            expect = micReady ? .spawn : .waits
        case (.deliver, .deadline(let s)?) where s == waiting && s != 0:
            deadlinePassed = true
            expect = .spawn
        case (.deliver, .snapshot?):
            break
        case (.deliver, _):
            // A stale wake or deadline callback: nothing may change.
            expect = .nothing
        default:
            break
        }

        let spawned = recorderSpawns - before.spawns
        guard spawned == 0 || spawned == 1, recorderSpawns <= starts else {
            throw fail("\(recorderSpawns) recorders for \(starts) Start clicks")
        }
        if case .spawn = expect {
            guard spawned == 1 else { throw fail("\(step) did not record") }
        } else if spawned == 1 {
            // I6: only a click that need not wait, or the waiting Start's own
            // wake or deadline, records.
            throw fail("\(step) recorded")
        }
        if spawned == 1 {
            recorder = ops.processes.last
            if quit { throw fail("a recorder spawned after Quit") }
            // I8: a Start never spawns while the model shows a recorder.
            switch before.state {
            case .stopped, .failed: break
            default: throw fail("a Start spawned while the model showed \(before.state)")
            }
            // I9, from the trace alone: once the poll showed a recorder, only a
            // click made after that may record, even after the recorder exits.
            if let shown = trace.lastIndex(of: .adopt), (lastClick ?? -1) < shown {
                throw fail("a click made before the poll showed a recorder recorded")
            }
            // I7: from the step's mic read to the spawn nothing blocking ran on
            // the main actor but the run-log reservation, so the outcome it
            // launched on is the current one.
            guard let atSpawn = ops.blockingCallsAtSpawn.last,
                  atSpawn - before.blocking == ops.reservations - before.reservations
            else {
                throw fail("a blocking main-actor call ran before the spawn in the launching step")
            }
            // I1/I2: the note is the latest pick's outcome as of the spawn; only
            // the Start's own passed deadline records over an unresolved pick.
            let latest = oracle
            let note: ExpectedMicNote
            if latest.epoch <= reported {
                note = .none
            } else {
                switch latest.outcome {
                case .confirmed?: note = .none
                case .failed?: note = .failed
                case nil:
                    guard deadlinePassed else { throw fail("recorded over an unresolved pick") }
                    note = .timedOut
                }
            }
            try requireMicNote(model.flushNote, note, trace.description)
            reported = latest.epoch
            (waiting, deadlinePassed) = (0, false)
        }
        switch expect {
        case .waits:
            guard model.startDeferred else { throw fail("\(step) did not leave the Start waiting") }
        case .retires:
            guard !model.startDeferred, model.flushNote == before.note else {
                throw fail("\(step) did not retire the Start without a note")
            }
            if external, model.state != .running(ours: false) {
                throw fail("the adopted recorder retired the Start but the model shows \(model.state)")
            }
            (waiting, deadlinePassed) = (0, false)
        case .nothing:
            guard model.startDeferred == before.deferred, model.flushNote == before.note,
                  monitor.registeredWakeCount == before.wakes
            else { throw fail("\(step) (\(String(describing: delivered))) changed the Start") }
        case .spawn, .stays:
            break
        }
        // Deadlines armed in this step belong to the Start waiting now.
        for entry in ops.oneShotActions where owners[ObjectIdentifier(entry.1)] == nil {
            owners[ObjectIdentifier(entry.1)] = (entry.1, waiting)
        }

        // The checks refuse exactly what the spec refuses, and a refused Start is not offered.
        if let spec {
            guard model.startRefusal == spec.refusal else {
                throw fail("refusal \(String(describing: model.startRefusal)), "
                           + "spec \(String(describing: spec.refusal))")
            }
            if spec.refusal != nil && model.canStart || spec.waitingRefusal != nil && spawned == 1 {
                throw fail("a refused Start was offered or recorded")
            }
            if spawned == 1, spec.explicit, ops.requests.last?.executable.path != "/opt/onoats" {
                throw fail("a Start ran the CLI that was configured before")
            }
        }

        // The model agrees with the spec on whether a Start waits.
        let deferred = model.startDeferred
        guard deferred == (waiting != 0) else {
            throw fail("model waiting=\(deferred), spec waiting=\(waiting)")
        }
        // I3: a waiting Start holds at most one deadline and one wake
        // (registered or queued), and has one of them while it waits on the
        // mic; nothing is left behind once it decides or Quit retires it.
        let wakes = monitor.registeredWakeCount
        let wakeQueued = main.tags.contains(.wake(start: waiting))
        guard deadlines.count <= (deferred ? 1 : 0),
              wakes <= (deferred ? 1 : 0),
              !(deferred && wakes == 0 && !wakeQueued),
              !(deferred && model.canStart)
        else {
            throw fail("leak: deferred=\(deferred) deadlines=\(deadlines.count) wakes=\(wakes)")
        }
        if quit, deferred || (model.canStart && !terminated) {
            throw fail("a Start is waiting or offered after Quit")
        }
        if external, model.canStart { throw fail("Start is offered while the poll shows a recorder") }
        // I4: a click that may record does so at once; one that must wait for
        // the mic waits.
        if case .start = step, before.canStart, !before.micReady {
            guard spawned == 0, deferred else { throw fail("Start did not wait for the pick") }
        }
    }

    /// Lets queued work run until no Start waits: deliveries first, then the
    /// waiting Start's deadline.
    private func settle() throws {
        for _ in 0..<40 {
            if main.count > 0 {
                try perform(.deliver)
            } else if model.startDeferred, !deadlines.isEmpty {
                try perform(.fireDeadline)
            } else {
                return
            }
        }
        throw fail("the world did not settle")
    }

    /// I4 at every end state: queued work runs (a wake that later events
    /// overtook must not record), a waiting Start decides by its deadline, the
    /// recorder the poll shows exits, and a Start clicked now records (at once,
    /// or once its deadline passes) with the note rule.
    func finish() throws {
        guard !terminated else { return }
        try settle()
        if external { try perform(.externalExits) }
        guard !quit, model.canStart else { return }
        let before = recorderSpawns
        try perform(.start)
        try settle()
        guard recorderSpawns == before + 1, monitor.registeredWakeCount == 0, deadlines.isEmpty else {
            throw fail("a final Start did not record cleanly")
        }
    }
}

/// Its own domain in each part, because the parts run at the same time.
private let interleavingSuite = "onoats.harness.audio-devices"
    + (HarnessPart.current.mic.map { ".\($0.index)" } ?? "")

/// Which cases this process runs. `native/test_recorder_model.sh` starts one process for
/// everything but the mic-pick/Start interleavings and some that share those, because
/// they take most of the time. With no argument one process runs all of it.
private struct HarnessPart {
    var others = true
    var mic: (index: Int, count: Int)? = (0, 1)

    static let current: HarnessPart = {
        let text = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "all"
        if text == "others" { return HarnessPart(others: true, mic: nil) }
        let numbers = text.split(separator: "/").compactMap { Int($0) }
        if numbers.count == 2, numbers[1] > 0, (0..<numbers[1]).contains(numbers[0]) {
            return HarnessPart(others: false, mic: (numbers[0], numbers[1]))
        }
        precondition(text == "all", "unknown part \(text)")
        return HarnessPart()
    }()
}

@MainActor
private func makeInterleavingWorld(
    _ root: URL, defaults: UserDefaults? = nil, maxPicks: Int = 2, checks: Bool = false
) throws -> InterleavingWorld {
    let defaults = defaults ?? UserDefaults(suiteName: interleavingSuite)!
    if checks {
        defaults.removeObject(forKey: "cliPath")
    } else {
        defaults.set("/fake/onoats", forKey: "cliPath")
    }
    return try InterleavingWorld(
        directory: root.appendingPathComponent("mic-interleavings"), defaults: defaults,
        maxPicks: maxPicks, checks: checks)
}

/// Every interleaving, up to `depth` steps after each seed, of mic picks (up
/// to two), set results, what reads report (the old default, either picked
/// device, unreadable), a device change during a read that shows a picked
/// device, a device change at any other time (with or without a read already
/// queued), Start clicks (up to two), the deadline firing (its callback
/// queued, so a cancelled one can still arrive), Quit, main-queue deliveries
/// (snapshots, wakes and deadline callbacks, in order), the poll adopting a
/// CLI recorder and that recorder exiting, our recorder exiting and a Flush
/// helper exiting (until it does, Quit waits and the run log stays held). No
/// real time and no CoreAudio: the monitor runs on a hand-stepped runner and
/// the model's main-actor hop is delivered by hand. `InterleavingWorld.check`
/// holds the invariants after every step. One of `part.count` processes takes every
/// `part.count`-th branch below the second step; a sequence that ends sooner is the
/// first one's.
///
/// With `checks` the app runs its own runtime, and the steps are one mic pick with fewer
/// answers, the same Start, Quit and recorder events, and the checks of the CLI: asked again
/// (up to twice), another model and another CLI configured (once each), and each open check answered well or
/// badly, in any order.
@MainActor
private func testMicPickAndStartInterleavings(
    _ root: URL, depth: Int, part: (index: Int, count: Int), checks: Bool = false
) throws -> Int {
    let defaults = UserDefaults(suiteName: interleavingSuite)!
    defaults.removePersistentDomain(forName: interleavingSuite)
    defaults.set("/fake/onoats", forKey: "cliPath")
    // The model logs every rejected set and timed-out Start; keep the harness
    // output readable across this many sequences.
    let savedStderr = dup(STDERR_FILENO)
    let devNull = open("/dev/null", O_WRONLY)
    dup2(devNull, STDERR_FILENO)
    defer {
        dup2(savedStderr, STDERR_FILENO)
        close(savedStderr)
        close(devNull)
    }
    var sequences = 0
    var branches = 0
    func explore(_ seed: [InterleavingStep], _ suffix: [InterleavingStep]) throws {
        if suffix.count == 2 {
            defer { branches += 1 }
            guard branches % part.count == part.index else { return }
        }
        let world = try makeInterleavingWorld(
            root, defaults: defaults, maxPicks: checks ? 1 : 2, checks: checks)
        for step in seed + suffix { try world.perform(step) }
        let next = world.enabled
        if suffix.count == depth || next.isEmpty {
            try world.finish()
            if suffix.count >= 2 || part.index == 0 { sequences += 1 }
            return
        }
        for step in next { try explore(seed, suffix + [step]) }
    }
    for seed in InterleavingWorld.seeds { try explore(seed.steps, []) }
    return sequences
}

/// Runs `steps` through a fresh world (every step checked against the
/// contract) and returns it for a test's own assertions.
@MainActor
private func scriptedWorld(_ root: URL, _ steps: [InterleavingStep]) throws -> InterleavingWorld {
    let world = try makeInterleavingWorld(root, maxPicks: 3)
    for step in steps { try world.perform(step) }
    return world
}

/// A wake is only a prompt: the waiting Start reads the mic outcome again when
/// it acts, so a device change between the confirming read and the wake's
/// delivery makes it wait again (to its deadline, then it records with the
/// timed-out note), not launch on the confirmation it was woken by.
@MainActor
private func testWaitingStartRereadsTheMicAtLaunch(_ root: URL) throws {
    let world = try scriptedWorld(root, InterleavingWorld.seeds[2].steps + [
        .deviceChange, .deliver, .deliver,
    ])
    try require(world.model.startDeferred && world.ops.requests.count == 1,
                "the Start launched on a confirmation a device change had taken back")
    for step: InterleavingStep in [.fireDeadline, .deliver] { try world.perform(step) }
    try require(!world.model.startDeferred && world.ops.requests.count == 2,
                "the Start did not record once its deadline passed")
    try requireMicNote(world.model.flushNote, .timedOut, "re-read at launch")
}

/// A Start waiting for a pick stands down the moment the poll shows a
/// recorder: no spawn, no note, nothing left armed. That recorder then
/// exiting, stopped from the panel or on its own, before the pick resolves
/// does not revive the click; only a new click records.
@MainActor
private func testStoppingAnAdoptedRecorderCannotReviveARetiredStart(_ root: URL) throws {
    let usb = InterleavingWorld.usb
    for stoppedFromPanel in [false, true] {
        let cell = "stopped from the panel: \(stoppedFromPanel)"
        let world = try scriptedWorld(root, InterleavingWorld.seeds[4].steps)
        let bots = { world.ops.requests.filter { $0.arguments.first == "bot" }.count }
        let armed = { world.ops.oneShotActions.filter { !$0.1.cancelled }.count }
        try require(!world.model.startDeferred && world.model.state == .running(ours: false)
                        && world.model.flushNote == nil && !world.model.canStart
                        && world.monitor.registeredWakeCount == 0 && armed() == 0,
                    "the adopted recorder did not retire the waiting Start (\(cell))")
        let exits: [InterleavingStep] = (stoppedFromPanel ? [.stopRecording] : [])
            + [.externalExits, .setReturns(accepted: true), .read(usb, overlapped: false)]
        for step in exits { try world.perform(step) }
        while world.main.count > 0 { try world.perform(.deliver) }
        try require(bots() == 0 && !world.model.startDeferred && world.model.canStart,
                    "the retired Start recorded once the adopted recorder exited (\(cell))")
        try world.perform(.start)
        try require(bots() == 1 && world.model.flushNote == nil,
                    "a new click over the confirmed pick did not record at once (\(cell))")
    }
}

/// A fired deadline or a wake whose callback was already queued when its
/// Start decided reaches the next waiting Start and must change nothing: the
/// callback's token stops it, not cancellation, so each Start decides only on
/// its own prompts.
@MainActor
private func testStaleTimerCallbacksCannotDecideALaterStart(_ root: URL) throws {
    let world = try scriptedWorld(root, InterleavingWorld.seeds[3].steps + [
        .pick(InterleavingWorld.headset), .start,
    ])
    try require(world.model.startDeferred && world.main.tags.count == 1,
                "setup: the second Start is not waiting behind the first one's queued deadline")
    try world.perform(.deliver)  // the first Start's deadline
    try require(world.model.startDeferred && world.ops.requests.count == 2
                    && world.model.flushNote == nil,
                "a stale deadline callback decided the second Start")

    // The first Start decides on its deadline, so its wake stays queued
    // behind it; the second Start's pick is confirmed before that wake runs.
    let usb = InterleavingWorld.usb, headset = InterleavingWorld.headset
    let wake = try scriptedWorld(root, [
        .pick(usb), .start, .fireDeadline, .setReturns(accepted: true), .read(usb, overlapped: false),
        .deliver, .helperExits, .exit, .pick(headset), .start, .setReturns(accepted: true),
        .read(headset, overlapped: false), .deliver,
    ])
    try require(wake.main.tags.first == .wake(start: 1) && wake.model.startDeferred,
                "setup: the first Start's wake is not queued ahead of the second Start's")
    try wake.perform(.deliver)  // the first Start's wake
    try require(wake.model.startDeferred && wake.ops.requests.count == 2,
                "a stale wake decided the second Start")
}

/// A device change during a read (the default read before it, the device list
/// after) keeps that read from confirming the pick; the read the notification
/// queued decides.
private func testDeviceChangeDuringASnapshotCannotConfirmThePick() throws {
    let runner = ManualSerialRunner()
    let system = ChosenSystem()
    let monitor = AudioDeviceMonitor(
        read: { system.read() }, observeSystem: false, setDefault: { system.set($0) },
        runSerially: runner.background) { _ in }
    monitor.start()
    runner.runNext()
    let epoch = monitor.setDefaultInput(ChosenSystem.usb)
    runner.runNext()  // the set returns, accepted; a read is queued
    system.nextRead = ChosenSystem.usb.id
    system.duringRead = { monitor.noteDeviceChange() }  // the mic unplugs mid-read
    runner.runNext()
    system.duringRead = nil
    try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: nil) && runner.count == 1,
                "a read a device change overlapped confirmed the pick: \(monitor.micChange)")
    system.nextRead = ChosenSystem.old.id  // the fallback input
    runner.runNext()
    try require(monitor.micChange.outcome == nil, "the follow-up read resolved an unplugged pick")
    monitor.noteDeviceChange()  // plugged back in
    system.nextRead = ChosenSystem.usb.id
    runner.runNext()
    try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: .confirmed),
                "a settled read of the pick did not confirm it")
    monitor.stop()
}

/// A device notification takes back an earlier confirmation at once: until a
/// read it did not overlap settles, the pick is unresolved (the picked mic may
/// be gone), whether that read is queued by the notification or was already
/// queued, and even if the pick's own set was rejected; the settled read then
/// decides (the pick again: confirmed; another device after a rejected set:
/// failed).
private func testDeviceChangeInvalidatesAnEarlierConfirmation() throws {
    for readAlreadyQueued in [false, true] {
        for setAccepted in [true, false] {
            let cell = "read queued: \(readAlreadyQueued), set accepted: \(setAccepted)"
            let runner = ManualSerialRunner()
            let system = ChosenSystem()
            let monitor = AudioDeviceMonitor(
                read: { system.read() }, observeSystem: false, setDefault: { system.set($0) },
                runSerially: runner.background) { _ in }
            monitor.start()
            runner.runNext()
            let epoch = monitor.setDefaultInput(ChosenSystem.usb)
            system.nextSetAccepted = setAccepted
            runner.runNext()  // the set returns; a read is queued
            system.nextRead = ChosenSystem.usb.id
            runner.runNext()
            try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: .confirmed),
                        "setup: the pick was not confirmed (\(cell))")
            if readAlreadyQueued { monitor.requestRefresh() }
            monitor.noteDeviceChange()
            try require(monitor.micChange == MicChangeStatus(epoch: epoch, outcome: nil) && runner.count == 1,
                        "a device change did not take the confirmation back (\(cell)): \(monitor.micChange)")
            if !setAccepted {
                system.nextRead = ChosenSystem.old.id
                runner.runNext()
                try require(monitor.micChange.outcome == .failed,
                            "a settled read of another device did not fail a rejected pick (\(cell))")
                monitor.noteDeviceChange()
                system.nextRead = ChosenSystem.usb.id
            }
            runner.runNext()
            try require(monitor.micChange.outcome == .confirmed,
                        "a settled read of the pick did not confirm it again (\(cell))")
            monitor.stop()
        }
    }
}

/// The Seminar choice a Start launches with is the one at the click, even when
/// the toggle moves while it waits.
@MainActor
private func testWaitingStartLaunchesWithTheClickedSeminarChoice(_ root: URL) throws {
    for atClick in [true, false] {
        let world = try makeInterleavingWorld(root)
        world.model.seminarMode = atClick
        for step: InterleavingStep in [.pick(InterleavingWorld.usb), .start] { try world.perform(step) }
        world.model.seminarMode = !atClick
        for step: InterleavingStep in [
            .setReturns(accepted: true), .read(InterleavingWorld.usb, overlapped: false),
            .deliver, .deliver,
        ] { try world.perform(step) }
        let argv = world.ops.requests.last?.arguments ?? []
        try require(world.ops.requests.count == 2 && argv.first == "bot"
                        && argv.contains("--category") == atClick,
                    "the waiting Start launched with the toggle's later value (at click \(atClick)): \(argv)")
    }
}

/// A poll read stuck on an unresponsive volume holds back only later ticks of
/// its own generation: once a Start spawns (or the directory changes) the next
/// tick reads afresh and its result applies; the stuck read's late result is
/// dropped; the reads in flight are capped. The production runner is
/// concurrent, so the fresh read does not queue behind the stuck one.
@MainActor
private func testStalledPollDoesNotHoldBackANewGeneration(_ root: URL) throws {
    let directory = root.appendingPathComponent("bg-stall")
    final class Published: @unchecked Sendable { var pid = false }
    let published = Published()
    let ops = FakeSystemOps()
    let background = ManualSerialRunner()
    let main = ManualMainHop()
    ops.hop = main.hop
    ops.readOffMain(RefreshReader(
        readData: { url, _ in
            url.lastPathComponent == "onoats.pid" && published.pid
                ? Data("900\nonoats-bot\nonoats bot\n1700000000\n".utf8) : nil
        },
        processIsAlive: { _ in true }, commandLine: { _ in .command("onoats bot") },
        runtimeStatus: { _, _ in .notInstalled }),
        on: background.background)
    ops.alive.insert(900)
    let model = makeModel(ops, suite: "onoats.harness.background-poll", directory: DirectoryChoice(directory))
    main.deliverNext()  // the launch cleanup
    model.refreshInBackground()
    model.refreshInBackground()
    try require(background.count == 1, "ticks during a read of the same generation were not skipped")
    model.start()  // spawns PID 900: a new generation
    try require(model.state == .starting, "setup: the Start did not spawn")
    published.pid = true
    model.refreshInBackground()
    try require(background.count == 2, "a stuck read held back the read for the new recorder")
    background.run(at: 1)
    main.deliverNext()
    try require(model.state == .running(ours: true), "the new recorder's read did not apply")
    published.pid = false  // what the stuck read saw, from before the spawn
    background.runNext()
    main.deliverNext()
    try require(model.state == .running(ours: true), "the stuck read's late result applied")
    for _ in 0..<(RecorderModel.maxPollGathers + 2) {
        model.refresh()  // an inline refresh bumps the generation
        model.refreshInBackground()
    }
    try require(background.count == RecorderModel.maxPollGathers,
                "\(background.count) poll reads in flight, cap \(RecorderModel.maxPollGathers)")

    let release = DispatchSemaphore(value: 0)
    let second = DispatchSemaphore(value: 0)
    BackgroundRunner.concurrent.submit { _ = release.wait(timeout: .now() + 5) }
    BackgroundRunner.concurrent.submit { second.signal() }
    let overtook = second.wait(timeout: .now() + 2) == .success
    release.signal()
    try require(overtook, "the production runner ran a read behind a stuck one")
}

/// The picker's options always contain its selection, whether a read's device
/// list omits the device just picked (the monitor pins it) or the default the
/// read reports, and the selection is never invented for an unreadable default.
@MainActor
private func testPickerOptionsAlwaysContainTheSelection(_ root: URL) throws {
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: "onoats.harness.audio-devices",
                          directory: DirectoryChoice(root.appendingPathComponent("picker")))
    let old = AudioInputDevice(id: 1, name: "Old")
    let picked = AudioInputDevice(id: 9, name: "New")
    model.applyAudioDevices(AudioDeviceSnapshot(
        micDevice: "Old", inputDevices: [old, picked], defaultInputID: 1))
    model.setMicDevice(picked)
    // A pinned read whose enumeration missed the picked device.
    model.applyAudioDevices(AudioDeviceSnapshot(
        micDevice: "New", inputDevices: [old], defaultInputID: 9))
    try require(model.defaultInputID == 9 && model.inputDevices.map(\.id) == [9, 1]
                    && model.inputDevices.first?.name == "New",
                "the pinned mic is missing from the picker: \(model.inputDevices)")
    // A read whose default is not in its own list.
    model.applyAudioDevices(AudioDeviceSnapshot(
        micDevice: "Unlisted", inputDevices: [old], defaultInputID: 7))
    try require(model.inputDevices.map(\.id) == [1, 7],
                "the reported default is missing from the picker: \(model.inputDevices)")
    // An unreadable default adds nothing.
    model.applyAudioDevices(AudioDeviceSnapshot(
        micDevice: "<none>", inputDevices: [old], defaultInputID: AudioObjectID(kAudioObjectUnknown)))
    try require(model.inputDevices == [old], "an unreadable default added an option: \(model.inputDevices)")
}

@MainActor
private func testStartIsImmediateWithNoPendingMicChange(_ root: URL) throws {
    let ops = FakeSystemOps()
    let fake = GatedSetFake()
    let model = makeAudioModel(root, "audio-start-immediate", ops, fake)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")
    model.start()
    try require(ops.requests.count == 1 && !model.startDeferred,
                "Start deferred with no mic change pending")
}

/// A published lifecycle result may be up to one poll old, so a recorder that
/// exited (its PID even recycled) after the poll's identity probe can briefly
/// show as running. The bound: Stop/Flush carry that generation's PID and start
/// epoch for the CLI to re-verify, and the next poll's probe corrects it.
@MainActor
private func testRecycledPidPublicationIsBoundedByIdentityCheckedControls(_ root: URL) throws {
    let directory = root.appendingPathComponent("bg-recycled-pid")
    let ops = FakeSystemOps()
    let model = makeModel(ops, suite: "onoats.harness.background-poll", directory: DirectoryChoice(directory))
    putPid(ops, directory: directory, pid: 88, epoch: 40)
    let gated = GatedRefreshReader(pidText: "88\nonoats-bot\nonoats bot\n40\n")
    ops.readOffMain(gated.reader, on: .concurrent)
    model.refreshInBackground()
    try require(waitUntil(5) { gated.entered }, "the background gather never started")
    // The recorder crashes (its PID file stays) and an unrelated process takes PID 88.
    ops.commands[88] = "/usr/bin/unrelated"
    gated.gate.signal()
    try require(waitUntil(5) { gated.done && model.state == .running(ours: false) },
                "the stale result was not applied (the window this test bounds)")
    model.stopExternal()
    let stop = ops.requests.last?.arguments ?? []
    try require(stop.starts(with: ["stop", "--data-dir", directory.path])
                    && stop.suffix(4) == ["--expected-pid", "88", "--expected-start-epoch", "40.0"],
                "Stop did not carry the published generation for the CLI to re-verify: \(stop)")
    ops.readInline()
    model.refreshInBackground()
    try require(waitUntil(5) { model.state == .stopped },
                "the next poll's identity probe kept the recycled PID running")
}

private func testMonitorStartIsIdempotentAndStopSilencesSets() throws {
    let probe = AudioReaderProbe(blockFirstRead: false)
    let fake = GatedSetFake()
    let monitor = AudioDeviceMonitor(
        read: { probe.read() }, observeSystem: false, setDefault: { fake.set($0) }
    ) { _ in }
    monitor.start()
    try require(waitUntil(2) { probe.calls == 1 }, "first read never ran")
    _ = waitUntil(0.1) { false }
    monitor.start()  // a second start must not request another read
    _ = waitUntil(0.2) { false }
    try require(probe.calls == 1, "a second start() requested another read (\(probe.calls))")

    let immediate = WakeCount()
    try require(monitor.whenMicChangeResolves { immediate.add() } == nil && immediate.count == 1
                    && monitor.micChange.outcome == .confirmed,
                "with no pick, the change did not read as resolved at once")

    monitor.stop()
    monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
    _ = waitUntil(0.2) { false }
    try require(fake.setCalls.isEmpty && monitor.micChange.outcome == .confirmed,
                "a stopped monitor still changed the default input")
    try testSetQueuedBeforeStopDoesNotRun()
}

/// A set already queued when the monitor stops neither changes the default
/// nor wakes a waiter when it runs, one running when it stops wakes none, and
/// neither records nor wakes a read running when it stops, even one that shows
/// the pick.
private func testSetQueuedBeforeStopDoesNotRun() throws {
    enum StopLands { case beforeSet, duringSet, duringRead }
    for stopLands in [StopLands.beforeSet, .duringSet, .duringRead] {
        let runner = ManualSerialRunner()
        final class Box: @unchecked Sendable {
            var sets = 0
            var reported: AudioObjectID = 1
            var stopInRead = false
            var monitor: AudioDeviceMonitor?
        }
        let box = Box()
        let monitor = AudioDeviceMonitor(
            read: {
                if box.stopInRead { box.monitor?.stop() }
                return AudioDeviceSnapshot(micDevice: "Built-in", outputDevice: "out", inputDevices: [],
                                           defaultInputID: box.reported)
            },
            observeSystem: false,
            setDefault: { _ in
                box.sets += 1
                if stopLands == .duringSet { box.monitor?.stop() }
                // Accepted, the pick waits for a read; rejected, it resolves at once.
                return stopLands == .duringRead
            },
            runSerially: runner.background) { _ in }
        box.monitor = monitor
        defer { box.monitor = nil }
        monitor.start()
        runner.runNext()
        monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
        let woken = WakeCount()
        try require(monitor.whenMicChangeResolves { woken.add() } != nil, "setup: the pick resolved at once")
        if stopLands == .beforeSet { monitor.stop() }
        runner.runNext()
        if stopLands == .duringRead {
            try require(woken.count == 0 && runner.count == 1, "setup: no read queued behind the set")
            (box.reported, box.stopInRead) = (9, true)
            runner.runNext()
        }
        try require(box.sets == (stopLands == .beforeSet ? 0 : 1) && woken.count == 0
                        && runner.count == 0 && monitor.micChange.outcome == nil,
                    "the monitor acted after stop() (\(stopLands)): \(box.sets) sets, "
                        + "\(woken.count) wakes, outcome \(String(describing: monitor.micChange.outcome))")
        // A stopped monitor holds no wake, before or after stop().
        let late = WakeCount()
        try require(monitor.registeredWakeCount == 0
                        && monitor.whenMicChangeResolves({ late.add() }) == nil
                        && late.count == 0 && monitor.registeredWakeCount == 0,
                    "a stopped monitor retained or ran a wake (\(stopLands)): "
                        + "\(monitor.registeredWakeCount) registered, \(late.count) run")
    }
}

@MainActor
private func testMicAccessReachesTheModelAndBlocksOnlyWhenOff(_ root: URL) throws {
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let directory = root.appendingPathComponent("audio-mic-access")
    let model = RecorderModel(
        systemOps: FakeSystemOps(), userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: {
            AudioDeviceSnapshot(
                micDevice: "mic", outputDevice: "out",
                inputDevices: [AudioInputDevice(id: 1, name: "Old")],
                defaultInputID: 1, micAccess: .denied)
        }))
    try require(model.micAccess == .notDetermined && model.micAccessWarning == nil,
                "access reported before any read")
    try require(waitUntil(5) { model.audioDevicesLoaded && model.micAccess == .denied },
                "the background snapshot's mic access never reached the model")
    // The capturer exits mic-denied before opening either socket, so the
    // warning must say the recording fails, not that one channel is silent.
    try require(model.micAccessWarning == RecorderModel.micAccessWarningText
                    && RecorderModel.micAccessWarningText.contains("fail to start"),
                "denied mic access did not produce the fail-to-start warning: "
                    + "\(model.micAccessWarning ?? "nil")")
    // Restricted: a policy holds the setting, so the warning must not send the
    // user to a switch they cannot change.
    model.applyAudioDevices(AudioDeviceSnapshot(micAccess: .restricted))
    let restricted = model.micAccessWarning ?? ""
    try require(restricted == RecorderModel.micAccessRestrictedWarningText
                    && restricted.contains("fail to start") && restricted.contains("restricted")
                    && !restricted.contains("Turn it on"),
                "restricted mic access got the wrong warning: \(restricted)")
    // Granted and not-determined never warn (the prompt appears at Start).
    for access in [MicAccess.granted, .notDetermined] {
        model.applyAudioDevices(AudioDeviceSnapshot(micAccess: access))
        try require(model.micAccessWarning == nil, "\(access) mic access warned")
    }
    // The panel drops the warning while a recorder shows (it offers no Start
    // then); Settings keeps it. A waiting Start still shows `.stopped`, so it warns.
    let warning = RecorderModel.micAccessWarningText
    for state in [RecorderState.stopped, .failed(reason: "x", detail: nil)] {
        try require(RecorderModel.panelMicAccessWarning(warning, state: state) == warning,
                    "the panel hid the mic warning in \(state)")
    }
    for state in [RecorderState.starting, .running(ours: false), .running(ours: true), .stopping] {
        try require(RecorderModel.panelMicAccessWarning(warning, state: state) == nil,
                    "the panel showed the mic warning next to a recorder in \(state)")
    }
    try require(RecorderModel.panelMicAccessWarning(nil, state: .stopped) == nil,
                "the panel invented a mic warning")
}

/// A real `NativeSystemOps` over a temp directory whose `ps` is a stub that logs
/// each call and answers after `delay` seconds, so the poll's blocking probe is
/// observable.
@MainActor
private func makeBackgroundPollFixture(
    _ root: URL, _ name: String, psDelay: Double
) throws -> (model: RecorderModel, directory: URL, pidFile: URL, psLog: URL) {
    let fm = FileManager.default
    let base = root.appendingPathComponent(name)
    let directory = base.appendingPathComponent("data")
    try fm.createDirectory(
        at: directory.appendingPathComponent(".active"), withIntermediateDirectories: true)
    let cmdline = "onoats bot --fixture"
    let psLog = base.appendingPathComponent("ps.log")
    let script = base.appendingPathComponent("ps-stub.sh")
    try """
        #!/bin/sh
        echo run >> '\(psLog.path)'
        sleep \(psDelay)
        printf '%s\\n' '\(cmdline)'
        """.write(to: script, atomically: true, encoding: .utf8)
    try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
    let ops = NativeSystemOps()
    ops.commandLineExecutable = script
    ops.commandLineTimeout = 5
    let defaults = UserDefaults(suiteName: "onoats.harness.background-poll")!
    defaults.removePersistentDomain(forName: "onoats.harness.background-poll")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: false)
    let pidFile = directory.appendingPathComponent(".active/onoats.pid")
    try "\(getpid())\nonoats-bot\n\(cmdline)\n1700000000.0\n"
        .write(to: pidFile, atomically: true, encoding: .utf8)
    return (model, directory, pidFile, psLog)
}

@MainActor
private func testLifecyclePollRunsItsReadsOffTheMainActor(_ root: URL) throws {
    let fixture = try makeBackgroundPollFixture(root, "bg-poll", psDelay: 0.6)
    let model = fixture.model
    try require(model.state == .stopped, "fixture model did not start stopped")
    let began = Date()
    for _ in 0..<5 { model.refreshInBackground() }
    try require(Date().timeIntervalSince(began) < 0.3,
                "the poll blocked the main actor on the ps probe")
    try require(model.state == .stopped, "the poll applied before its reads finished")
    try require(waitUntil(5) { model.state == .running(ours: false) },
                "the background result never reached the model")
    let runs = (try? String(contentsOf: fixture.psLog, encoding: .utf8))?
        .split(separator: "\n").count ?? 0
    try require(runs == 1, "ticks during an in-flight read were not coalesced (\(runs) ps runs)")
}

/// The 1 s timer the model schedules must run the off-main poll, not the inline
/// `refresh()`.
@MainActor
private func testLifecycleTimerPollsOffTheMainActor(_ root: URL) throws {
    final class OffMain: @unchecked Sendable {
        let lock = NSLock()
        private var count = 0
        private var main = false
        var calls: Int { lock.lock(); defer { lock.unlock() }; return count }
        var sawMain: Bool { lock.lock(); defer { lock.unlock() }; return main }
        func note() { lock.lock(); count += 1; if Thread.isMainThread { main = true }; lock.unlock() }
    }
    let off = OffMain()
    let ops = FakeSystemOps()
    ops.readOffMain(RefreshReader(
        readData: { _, _ in off.note(); return nil },
        processIsAlive: { _ in off.note(); return false },
        commandLine: { _ in off.note(); return .absent },
        runtimeStatus: { _, _ in off.note(); return .notInstalled }), on: .concurrent)
    let defaults = UserDefaults(suiteName: "onoats.harness.background-poll")!
    defaults.removePersistentDomain(forName: "onoats.harness.background-poll")
    let directory = root.appendingPathComponent("bg-timer")
    let model = RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
        makeAudioMonitor: fakeMonitor(read: { AudioDeviceSnapshot() }))
    try require(ops.scheduledIntervals.first == 1.0, "the lifecycle poll is not the first timer")
    let mainReads = ops.boundedReadLimits.count
    ops.pollActions[0]()
    try require(waitUntil(5) { off.calls > 0 }, "the 1 s timer did not poll through the background reader")
    _ = waitUntil(0.2) { false }
    try require(!off.sawMain, "the background reader ran on the main thread")
    try require(ops.boundedReadLimits.count == mainReads,
                "the 1 s timer read through the main-actor ops (inline refresh)")
    _ = model
}

/// Holds a background gather inside its first read until released, then answers
/// with `pidText` (nil: no PID record) and a live, matching identity.
private final class GatedRefreshReader: @unchecked Sendable {
    let lock = NSLock()
    let gate = DispatchSemaphore(value: 0)
    private var isEntered = false
    private var isDone = false
    let pidText: String?
    init(pidText: String?) { self.pidText = pidText }
    var entered: Bool { lock.lock(); defer { lock.unlock() }; return isEntered }
    var done: Bool { lock.lock(); defer { lock.unlock() }; return isDone }
    private func finish() { lock.lock(); isDone = true; lock.unlock() }
    var reader: RefreshReader {
        RefreshReader(
            readData: { [self] url, _ in
                if url.lastPathComponent == "onoats.status.json" {
                    lock.lock(); isEntered = true; lock.unlock()
                    _ = gate.wait(timeout: .now() + 10)
                    return nil
                }
                if url.lastPathComponent == "onoats.pid" {
                    guard let pidText else { finish(); return nil }
                    return Data(pidText.utf8)
                }
                return nil
            },
            processIsAlive: { _ in true },
            commandLine: { [self] _ in finish(); return .command("onoats bot") },
            runtimeStatus: { _, _ in .notInstalled })
    }
}

/// The generation guard and the exit re-check over every invalidator: a result
/// gathered before a spawn, an owned exit, an inline refresh or a main-actor
/// identity probe is dropped; with none, it applies unless its recorder has
/// since exited.
@MainActor
private func testBackgroundResultInvalidationStateSpace(_ root: URL) throws {
    for cell in ["none", "exited", "refresh", "spawn", "exit", "probe"] {
        let suite = "onoats.harness.background-poll"
        let directory = root.appendingPathComponent("bg-invalidation-\(cell)")
        let ops = FakeSystemOps()
        let model = makeModel(ops, suite: suite, directory: DirectoryChoice(directory))
        var stale = "88\nonoats-bot\nonoats bot\n40\n"
        var expected = RecorderState.stopped
        switch cell {
        case "spawn":
            // Describes the very process the Start is about to spawn: had the
            // result applied, the Start would read as running already.
            stale = "\(ops.nextPid)\nonoats-bot\nonoats bot\n\(ops.nowValue.timeIntervalSince1970)\n"
            ops.alive.insert(ops.nextPid)
            expected = .starting
        case "exit":
            model.start()
            ops.alive.insert(88)
        case "probe":
            // A recovered owned recorder inside its stability window.
            model.start()
            let failed = ops.processes[0]
            let failedEpoch = ops.nowValue.timeIntervalSince1970
            putPid(ops, directory: directory, pid: failed.pid, epoch: failedEpoch)
            model.refresh()
            removePid(ops, directory: directory, pid: failed.pid)
            try ops.putJSON(
                stoppedStatus(pid: failed.pid, epoch: failedEpoch,
                              reason: RecorderModel.heartbeatStallExitReason),
                active(directory, "onoats.status.json"))
            ops.finish(failed, status: 1)
            try ops.fireNextOneShot()
            let replacement = ops.processes[1]
            putPid(ops, directory: directory, pid: replacement.pid,
                   epoch: ops.nowValue.timeIntervalSince1970)
            model.refresh()
            try require(model.state == .running(ours: true), "recovery setup did not run")
            expected = .running(ours: true)
        case "none":
            ops.alive.insert(88)
            expected = .running(ours: false)
        case "exited", "refresh":
            if cell == "refresh" { ops.alive.insert(88) }
        default:
            break
        }
        // "probe": the stale result has no PID record; applied, it would demote
        // the running owned recorder to Starting.
        let gated = GatedRefreshReader(pidText: cell == "probe" ? nil : stale)
        ops.readOffMain(gated.reader, on: .concurrent)
        model.refreshInBackground()
        try require(waitUntil(5) { gated.entered }, "the background gather never started (\(cell))")
        switch cell {
        case "refresh": model.refresh()
        case "spawn": model.start()
        case "exit": ops.finish(ops.processes[0], status: 0)
        case "probe": try ops.fireNextOneShot()  // stability check: main-actor identity probe
        default: break
        }
        gated.gate.signal()
        try require(waitUntil(5) { gated.done }, "the background gather never finished (\(cell))")
        _ = waitUntil(0.2) { false }
        try require(model.state == expected,
                    "\(cell): expected \(expected), got \(model.state)")
    }
}

func testAppVersionLabel() throws {
    try require(appVersionLabel(info: ["CFBundleShortVersionString": "1.7.2", "CFBundleVersion": "2"])
                == "Onoats 1.7.2 (build 2)", "version and build")
    try require(appVersionLabel(info: ["CFBundleShortVersionString": " 1.7.2 "]) == "Onoats 1.7.2",
                "version without build, trimmed")
    try require(appVersionLabel(info: ["CFBundleShortVersionString": "1.7.2", "CFBundleVersion": ""])
                == "Onoats 1.7.2", "blank build omitted")
    try require(appVersionLabel(info: ["CFBundleShortVersionString": 7]) == "Onoats dev build",
                "non-string version")
    try require(appVersionLabel(info: nil) == "Onoats dev build", "no bundle info")
}

@main
struct RecorderModelHarness {
    static let interleavingDepth = Int(ProcessInfo.processInfo.environment["ONOATS_INTERLEAVING_DEPTH"] ?? "") ?? 5

    @MainActor
    static func main() throws {
        if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--hold-recorder-lock" {
            let fd = open(CommandLine.arguments[2], O_CREAT | O_RDWR | O_NOFOLLOW, 0o644)
            try require(fd >= 0, "could not open the test recorder lock")
            defer { close(fd) }
            try require(flock(fd, LOCK_EX | LOCK_NB) == 0, "could not hold the test recorder lock")
            FileHandle.standardOutput.write(Data([1]))
            _ = FileHandle.standardInput.readDataToEndOfFile()
            return
        }
        if CommandLine.arguments.count == 4,
           CommandLine.arguments[1] == "--append-writer",
           let delay = TimeInterval(CommandLine.arguments[2]) {
            Thread.sleep(forTimeInterval: delay)
            FileHandle.standardOutput.write(Data(CommandLine.arguments[3].utf8))
            return
        }
        guard (2...3).contains(CommandLine.arguments.count) else {
            throw HarnessFailure(description: "usage: harness <isolated-home> [others|<index>/<count>]")
        }
        let home = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let root = home.appendingPathComponent("data")
        if let part = HarnessPart.current.mic {
            let began = Date()
            let sequences = try testMicPickAndStartInterleavings(
                root, depth: interleavingDepth, part: part)
            cleanupSuite(interleavingSuite)
            print("RecorderModelHarness: \(sequences) mic-pick/Start interleavings to depth "
                  + "\(interleavingDepth) in \(Int(Date().timeIntervalSince(began))) s")
            let checksBegan = Date()
            let checked = try testMicPickAndStartInterleavings(
                root, depth: interleavingDepth, part: part, checks: true)
            print("RecorderModelHarness: \(checked) of them with CLI checks to depth "
                  + "\(interleavingDepth) in \(Int(Date().timeIntervalSince(checksBegan))) s")
        }
        guard HarnessPart.current.others else { return }
        try testPreparedUpdateCanQuitBeforeFirstRecording()
        try testPreparedUpdateRequiresReadableRecorderConfig(root)
        try testMenuBarStatus()
        try testLoginItemRegistration()
        try testLaunchStateRefreshAndQuit(root)
        try testNoticeTakesItsOwnHeight(root)
        try testAppVersionLabel()
        try testStartAuxiliaryStateSpace(root)
        try testExitDiagnosticIdentityStateSpace(root)
        try testCancelIsOfferedOnlyWhileAStartWaits(root)
        try testHeartbeatAutomaticRecovery(root)
        try testHeartbeatRecoveryFailureAndCancellationMatrix(root)
        try testPruningQuarantineStateSpace(root)
        try testQuitOwnershipMatrix(root)
        try testUpdateCandidateLifetimes()
        try testUpdateNoticeAndPreferenceBridge()
        try testUpdateLockResolvesAliasesAndRejectsReplacedPublicInode(root)
        try testUpdateLockRefusesUnavailableRootAndLinkedActiveDirectory(root)
        try testPreparedUpdateQuitDoesNotStopWork(root)
        try testPreparedUpdateBlockerTracksRecorder(root)
        try testUpdateQuitRevalidatesDirectoryBeforeExit(root)
        try testUpdateRestartWaitsForPrePIDRecorderAndReleasesAfterQuitTimeout(root)
        try testUpdateLockCheckStaysSingleFlightPastTimeout(root)
        try testUpdateLockCanRecoverAfterFolderChange(root)
        try testUpdateLockBoundsStalledFolderSets(root)
        try testDirectoryAuthority(root)
        try testStartPublicationAssociation(root)
        try testExternalRoutingAndPidReuse(root)
        try testPrestartDetailBoundaries(root)
        try testTelemetryNeverControlsLiveness(root)
        try testPanelTelemetryPresentationInputs(root)
        try testOwnedSeminarBadgeSurvivesTelemetryLoss(root)
        try testMissingCliDisablesStart(root)
        try testCommandLineResolutionStateSpace(root)
        try testStartChecksStateSpace(root)
        try testStartCheckLifecycle(root)
        try testStartCheckAsksAgain(root)
        try testQuitTakesTheResultOfACommand()
        try testEveryExitRunsQuit(root)
        try testUnseenStepsAreOffered(root)
        try testInstallerInTheModel(root)
        try testSetupQuestionsStateSpace(root)
        try testSetupOpening(root)
        try testRecorderSetupAfterReplacement(root)
        try testRuntimeStateInTheApp(root)
        try testSetupRaces(root)
        try testSetupAnswersThatMustNotBeLost(root)
        try testQuitWaitsForAPublishingInstall(root)
        try testModelDownloadAllowsStart(root)
        try testSetupFirstInstall(root)
        try testSettingsPickInstallsTheAddon(root)
        try testSuggestedFolder(root)
        try testLevelReadings()
        try testPermissionsStepStateSpace()
        try testPermissionsInTheApp(root)
        try testPermissionGuideClosesWithTheWindow()
        try testWindowsAreNotResizedInsideLayout(root)
        try testDeepgramKeyNotice(root)
        try testExternalControlsWithoutACommandLine(root)
        try testPerRunLogsPruningAndOwnedRouting(home)
        try testRunLogOwnerOutlivesOverlappingFlush(home)
        try testActiveRunLogSurvivesClockRollback(home)
        try testReservationFailureClearsPriorRunAuthority(home)
        try testNativeBoundedReadStateSpace(home)
        try testNativeCommandLineProbeIsBounded(home)
        try testStatusRecordsUseTheBoundedAuthorityReader(home)
        try testStampFieldsNeverRejectTheStatusRecord(root)
        try testSchemaDriftClearsOnlyWhenEvidenceDisappears(home)
        try testNativeAppendIsAtomicAcrossSeparateWriters(home)
        try testOpenLogResolution(home)
        try testInvalidCategoryStableTagMatrix(root)
        try testRunLogCollisionReservesFreshPath(home)
        try testPollingDiscipline(root)
        try testAudioDeviceMonitorNeverBlocksCallers()
        try testModelReadsAudioDevicesOffTheMainActor(root)
        try testPickedMicSurvivesStaleReads()
        try testSetMicDeviceUpdatesThePickerAtOnce(root)
        try testPickSurvivesAnAlreadyQueuedSnapshot(root)
        try testStartWaitsForAPendingMicChange(root)
        try testWaitingStartKeepsTheNextDirectory(root)
        try testMicChangeResolutionStateSpace()
        try testDeferredStartStateSpace(root)
        try testDeferredStartLifecycleStateSpace(root)
        try testPickerOptionsAlwaysContainTheSelection(root)
        try testWaitingStartRereadsTheMicAtLaunch(root)
        try testStoppingAnAdoptedRecorderCannotReviveARetiredStart(root)
        try testStaleTimerCallbacksCannotDecideALaterStart(root)
        try testDeviceChangeDuringASnapshotCannotConfirmThePick()
        try testDeviceChangeInvalidatesAnEarlierConfirmation()
        try testWaitingStartLaunchesWithTheClickedSeminarChoice(root)
        try testStalledPollDoesNotHoldBackANewGeneration(root)
        try testStartIsImmediateWithNoPendingMicChange(root)
        try testMonitorStartIsIdempotentAndStopSilencesSets()
        try testMicAccessReachesTheModelAndBlocksOnlyWhenOff(root)
        try testLifecyclePollRunsItsReadsOffTheMainActor(root)
        try testLifecycleTimerPollsOffTheMainActor(root)
        try testBackgroundResultInvalidationStateSpace(root)
        try testRecycledPidPublicationIsBoundedByIdentityCheckedControls(root)
        try testGenerationCacheRequiresPidCommandAndPositiveEpoch(root)
        try testUnknownIdentityProbeKeepsTheLastProvenVerdict(root)
        try testConfigStoreReadIsBoundedAndNeverOverwritesUnreadable(root)
        try testModelDeallocation(root)
        try testQuitWaitsForSettingsCommands(root)
        try testQuitWaitsForSettingsSpawn(root)
        try runSttChoicesHarness()
        for suite in [
            "onoats.harness.directory", "onoats.harness.publication-association",
            "onoats.harness.external", "onoats.harness.prestart",
            "onoats.harness.prestart-publication", "onoats.harness.telemetry",
            "onoats.harness.polling", "onoats.harness.audio-devices",
            "onoats.harness.background-poll",
            "onoats.harness.deallocation-complete",
            "onoats.harness.generation-cache",
            "onoats.harness.deallocation-failed",
            "onoats.harness.panel-telemetry", "onoats.harness.owned-seminar",
            "onoats.harness.missing-cli", "onoats.harness.logs",
            "onoats.harness.owner-lifetime",
            "onoats.harness.clock-rollback", "onoats.harness.reservation-failure",
            "onoats.harness.schema-drift",
            "onoats.harness.logs-external", "onoats.harness.open-log",
            "onoats.harness.log-collision", "onoats.harness.open-log-relaunch",
            "onoats.harness.invalid-tag-match",
            "onoats.harness.invalid-tag-zero", "onoats.harness.invalid-tag-published",
            "onoats.harness.invalid-tag-publish-exit-race",
            "onoats.harness.invalid-tag-stale-publication",
            "onoats.harness.invalid-tag-foreign-publication",
            "onoats.harness.invalid-tag-missing", "onoats.harness.invalid-tag-old",
        ] { cleanupSuite(suite) }
        print("RecorderModelHarness: ok")
    }
}
