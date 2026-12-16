import CoreAudio
import Foundation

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

@MainActor
private final class FakeSystemOps: SystemOps {
    var nowValue = Date(timeIntervalSince1970: 1_700_000_000)
    var files: [String: Data] = [:]
    var nonRegularFiles: Set<String> = []
    var alive: Set<Int32> = []
    var commands: [Int32: String] = [:]
    var executable = true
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
    /// When set, the 1 s poll gathers through this off the main actor.
    var background: RefreshReader?
    var backgroundReader: RefreshReader? { background }
    func terminateApplication() { applicationTerminations += 1 }

    func spawn(
        _ request: ProcessRequest,
        onExit: @escaping @MainActor (ProcessHandle) -> Void
    ) throws -> ProcessHandle {
        if failSpawn { throw FakeSpawnError() }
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
        return alive.contains(pid)
    }
    func commandLine(_ pid: Int32) -> CommandLineProbe {
        commandLineCount += 1
        if unknownCommands.contains(pid) { return .unknown }
        return commands[pid].map(CommandLineProbe.command) ?? .absent
    }
    func readData(at url: URL, maxBytes: Int) -> Data? {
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
        if failReservation { throw FakeSpawnError() }
        guard files[url.path] == nil else { return false }
        files[url.path] = Data()
        return true
    }
    func fileExists(at url: URL) -> Bool { files[url.path] != nil }
    func isRegularFile(at url: URL) -> Bool {
        files[url.path] != nil && !nonRegularFiles.contains(url.path)
    }
    func contentsOfDirectory(at url: URL) -> [URL] {
        files.keys.compactMap { path in
            let candidate = URL(fileURLWithPath: path)
            return candidate.deletingLastPathComponent().path == url.path ? candidate : nil
        }
    }
    func readTail(at url: URL, maxBytes: Int) -> String? {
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
    pid: Int32, epoch: Double, warning: String? = nil, running: Bool = true
) -> [String: Any] {
    [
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
        resolveDataDir: { directory.url }, startPolling: false)
}

@MainActor
private func cleanupSuite(_ suite: String) {
    UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite)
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
               warning: "waiting-for-permission"),
        active(directory, "onoats.status.json"))
    model.refresh()
    try require(model.prestartDetail == "waiting-for-permission",
                "equal attempt timestamp was rejected")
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
    for published in [false, true] {
      for matchingPid in [false, true] {
        for offset in [-1.0, 0.0, 1.0] {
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
                                epoch: epoch + offset)
            record["exit_reason"] = "owned-diagnostic"
            record["last_error"] = "owned-detail"
            try ops.putJSON(record, active(root, "onoats.status.json"))
            ops.finish(handle, status: 1)
            // Exit diagnostics require the complete stored generation.  A
            // status record alone cannot substitute for the PID-file command
            // fingerprint captured while the owned recorder was alive.
            let accepted = published && matchingPid && offset == 0
            try require(model.state == .failed(
                reason: accepted ? "owned-diagnostic" : "exit code 1",
                detail: accepted ? "owned-detail" : nil),
                "exit diagnostic identity matrix failed")
        }
      }
    }
    cleanupSuite("onoats.harness.exit-identity")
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
    // injected reader OR directly: AudioDevices counts every round trip.
    let before = probe.calls
    let direct = AudioDevices.coreAudioCallCount
    for _ in 0..<5 { model.refresh() }
    _ = waitUntil(0.2) { false }
    try require(probe.calls == before, "refresh() read CoreAudio again")
    try require(AudioDevices.coreAudioCallCount == direct,
                "refresh() called AudioDevices directly (main-actor CoreAudio)")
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
    keep: MonitorBox? = nil
) -> RecorderModel {
    let defaults = UserDefaults(suiteName: "onoats.harness.audio-devices")!
    defaults.removePersistentDomain(forName: "onoats.harness.audio-devices")
    defaults.set("/fake/onoats", forKey: "cliPath")
    let directory = root.appendingPathComponent(name)
    return RecorderModel(
        systemOps: ops, userDefaults: defaults,
        resolveDataDir: { directory }, startPolling: true,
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
    try require(model.startDeferred && !model.canStart, "a deferred Start still offered Start")
    model.start()  // a second click while deferred must not queue another spawn
    fake.setGate.signal()
    try require(waitUntil(5) { ops.requests.count == 1 && !model.startDeferred },
                "Start did not proceed once the set finished")
    _ = waitUntil(0.2) { false }
    try require(ops.requests.count == 1, "a double click spawned \(ops.requests.count) recorders")
    try require(model.flushNote == nil, "a confirmed mic change left a note: \(model.flushNote ?? "")")
}

/// The monitor settles a pick only on a read that ran after every set: a set
/// returning is not the change being applied, and a rejected set never is.
private func testMicChangeSettlesOnAReadAfterTheSet() throws {
    final class Fake: @unchecked Sendable {
        let lock = NSLock()
        let readGate = DispatchSemaphore(value: 0)
        private var current: AudioObjectID = 1
        private var reads = 0
        private var blockReads = false
        let accepts: Bool
        let applies: Bool
        init(accepts: Bool, applies: Bool) { self.accepts = accepts; self.applies = applies }
        var readCount: Int { lock.lock(); defer { lock.unlock() }; return reads }
        func holdReads(_ hold: Bool) { lock.lock(); blockReads = hold; lock.unlock() }
        func changeDefaultElsewhere(_ id: AudioObjectID) { lock.lock(); current = id; lock.unlock() }
        func read() -> AudioDeviceSnapshot {
            lock.lock(); reads += 1; let hold = blockReads; lock.unlock()
            if hold { _ = readGate.wait(timeout: .now() + 10) }
            lock.lock(); let now = current; lock.unlock()
            return AudioDeviceSnapshot(
                micDevice: "mic-\(now)", outputDevice: "out",
                inputDevices: [AudioInputDevice(id: 1, name: "Old"), AudioInputDevice(id: 9, name: "New")],
                defaultInputID: now)
        }
        func set(_ id: AudioObjectID) -> Bool {
            lock.lock(); defer { lock.unlock() }
            if accepts && applies { current = id }
            return accepts
        }
    }
    final class Result: @unchecked Sendable {
        let lock = NSLock()
        private var stored: MicChangeOutcome?
        var value: MicChangeOutcome? { lock.lock(); defer { lock.unlock() }; return stored }
        func set(_ outcome: MicChangeOutcome) { lock.lock(); stored = outcome; lock.unlock() }
    }
    // (set accepted, set visible to reads, default changes later as the HAL
    // listener would report, expected outcome)
    let cells: [(Bool, Bool, Bool, MicChangeOutcome)] = [
        (true, true, false, .confirmed),
        (false, true, false, .failed),
        (true, false, false, .timedOut),
        (true, false, true, .confirmed),
    ]
    for (accepts, applies, appliedLater, expected) in cells {
        let cell = "accepts=\(accepts) applies=\(applies) appliedLater=\(appliedLater)"
        let fake = Fake(accepts: accepts, applies: applies)
        let monitor = AudioDeviceMonitor(
            read: { fake.read() }, observeSystem: false, setDefault: { fake.set($0) }
        ) { _ in }
        monitor.start()
        try require(waitUntil(2) { fake.readCount == 1 }, "first read never ran (\(cell))")
        _ = waitUntil(0.1) { false }
        fake.holdReads(true)
        monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
        // The set has returned and its follow-up read is now held.
        try require(waitUntil(2) { fake.readCount == 2 }, "no read followed the set (\(cell))")
        try require(monitor.hasUnconfirmedChange,
                    "a returned set counted as confirmed before any read (\(cell))")
        let result = Result()
        monitor.whenSetsSettle(timeout: 1.0) { result.set($0) }
        _ = waitUntil(0.2) { false }
        try require(result.value == nil,
                    "settled as \(String(describing: result.value)) before the post-set read (\(cell))")
        fake.holdReads(false)
        fake.readGate.signal()
        if appliedLater {
            _ = waitUntil(0.2) { false }
            fake.changeDefaultElsewhere(9)
            monitor.requestRefresh()  // what the default-input listener does
        }
        try require(waitUntil(3) { result.value != nil }, "never settled (\(cell))")
        try require(result.value == expected,
                    "settled as \(String(describing: result.value)), expected \(expected) (\(cell))")
        try require(!monitor.hasUnconfirmedChange, "still unconfirmed after settling (\(cell))")
        monitor.stop()
    }
}

/// What a deferred Start does for each way the mic change can end.
@MainActor
private func testDeferredStartOutcomeStateSpace(_ root: URL) throws {
    // (set accepted, set visible to reads, set returns at all, expected note)
    let cells: [(Bool, Bool, Bool, String?)] = [
        (true, true, true, nil),
        (false, true, true, "microphone change failed"),
        (true, false, true, "may use the previous microphone"),
        (true, true, false, "may use the previous microphone"),
    ]
    for (index, (accepts, applies, returns, note)) in cells.enumerated() {
        let cell = "accepts=\(accepts) applies=\(applies) returns=\(returns)"
        let ops = FakeSystemOps()
        let fake = GatedSetFake()
        fake.configure(accepts: accepts, applies: applies)
        defer { fake.setGate.signal() }
        let model = makeAudioModel(root, "audio-start-outcome-\(index)", ops, fake)
        model.micChangeWait = 0.5
        try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")
        model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
        try require(waitUntil(5) { fake.setCalls == [9] }, "the set never started (\(cell))")
        model.start()
        try require(model.startDeferred, "Start did not defer behind the pending set (\(cell))")
        if returns { fake.setGate.signal() }
        try require(waitUntil(5) { ops.requests.count == 1 && !model.startDeferred },
                    "the deferred Start never recorded (\(cell))")
        if let note {
            try require(model.flushNote?.contains(note) == true,
                        "expected a note containing '\(note)' (\(cell)), got \(model.flushNote ?? "nil")")
        } else {
            try require(model.flushNote == nil,
                        "a confirmed change left a note (\(cell)): \(model.flushNote ?? "")")
        }
    }
}

/// A pick made after the first pick settled, but before that outcome reached the
/// main queue, must be waited for too: the waiter was already taken.
@MainActor
private func testDeferredStartWaitsForANewerPick(_ root: URL) throws {
    let ops = FakeSystemOps()
    let fake = GatedSetFake()
    let box = MonitorBox()
    defer { fake.setGate.signal(); fake.setGate.signal() }
    let model = makeAudioModel(root, "audio-start-newer-pick", ops, fake, keep: box)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")
    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(waitUntil(5) { fake.setCalls == [9] }, "the first set never started")
    model.start()
    try require(model.startDeferred, "Start did not defer behind the pending set")
    guard let monitor = box.monitor else { throw HarnessFailure(description: "no monitor") }
    // Park the main thread so the first pick's outcome is queued, not delivered,
    // when the second pick lands.
    fake.setGate.signal()
    let deadline = Date().addingTimeInterval(5)
    while monitor.hasUnconfirmedChange && Date() < deadline { Thread.sleep(forTimeInterval: 0.002) }
    try require(!monitor.hasUnconfirmedChange, "the first pick never settled")
    Thread.sleep(forTimeInterval: 0.05)
    model.setMicDevice(AudioInputDevice(id: 5, name: "Other"))
    _ = waitUntil(0.3) { false }
    try require(ops.requests.isEmpty && model.startDeferred,
                "the deferred Start recorded while a newer mic change was still pending")
    fake.setGate.signal()
    try require(waitUntil(5) { ops.requests.count == 1 && !model.startDeferred },
                "Start did not proceed once the newer change landed")
    try require(fake.setCalls == [9, 5] && model.flushNote == nil,
                "unexpected sets \(fake.setCalls) or note \(model.flushNote ?? "nil")")
}

/// Quit can stay pending behind a Flush helper; a Start deferred behind a mic
/// change must not spawn a recorder Quit never asked to stop.
@MainActor
private func testQuitCancelsADeferredStart(_ root: URL) throws {
    let name = "audio-start-quit"
    let directory = root.appendingPathComponent(name)
    let ops = FakeSystemOps()
    let fake = GatedSetFake()
    defer { fake.setGate.signal() }
    let model = makeAudioModel(root, name, ops, fake)
    try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")
    putPid(ops, directory: directory, pid: 88, epoch: 40)
    model.refresh()
    model.flush()
    try require(ops.requests.count == 1, "the external Flush helper did not spawn")
    let helper = ops.processes[0]
    removePid(ops, directory: directory, pid: 88)
    model.refresh()
    try require(model.state == .stopped && model.canStart, "the external recorder did not exit")
    model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
    try require(waitUntil(5) { fake.setCalls == [9] }, "the set never started")
    model.start()
    try require(model.startDeferred, "Start did not defer behind the pending set")
    model.quitApp()
    try require(ops.applicationTerminations == 0, "Quit did not wait for the Flush helper")
    try require(!model.startDeferred, "Quit left the deferred Start pending")
    fake.setGate.signal()
    _ = waitUntil(0.5) { false }
    try require(ops.requests.count == 1, "a deferred Start spawned a recorder after Quit")
    ops.finish(helper, status: 0)
    try require(ops.applicationTerminations == 1, "Quit never completed after the helper exited")
}

/// The deferred Start decides on fresh liveness, not on the last 1 s poll:
/// a CLI recorder that appeared or exited during the wait must be seen.
@MainActor
private func testDeferredStartDecidesOnFreshLiveness(_ root: URL) throws {
    for appeared in [true, false] {
        let name = "audio-start-fresh-\(appeared)"
        let directory = root.appendingPathComponent(name)
        let ops = FakeSystemOps()
        let fake = GatedSetFake()
        defer { fake.setGate.signal() }
        let model = makeAudioModel(root, name, ops, fake)
        try require(waitUntil(5) { model.audioDevicesLoaded }, "first snapshot never applied")
        model.setMicDevice(AudioInputDevice(id: 9, name: "New"))
        try require(waitUntil(5) { fake.setCalls == [9] }, "the set never started")
        model.start()
        try require(model.startDeferred, "Start did not defer behind the pending set")
        putPid(ops, directory: directory, pid: 88, epoch: 40)
        if !appeared {
            // Seen running by a poll, then gone before the next one.
            model.refresh()
            try require(model.state == .running(ours: false), "the external recorder was not seen")
            removePid(ops, directory: directory, pid: 88)
        }
        fake.setGate.signal()
        try require(waitUntil(5) { !model.startDeferred }, "the deferred Start never settled")
        if appeared {
            try require(ops.requests.isEmpty && model.state == .running(ours: false),
                        "a deferred Start spawned over a recorder that appeared during the wait")
        } else {
            try require(ops.requests.count == 1,
                        "a deferred Start was dropped for a recorder that had already exited")
        }
    }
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

    final class Flag: @unchecked Sendable { var value: MicChangeOutcome? }
    let immediate = Flag()
    monitor.whenSetsSettle(timeout: 5) { immediate.value = $0 }
    try require(immediate.value == .confirmed,
                "whenSetsSettle did not complete at once with no set pending")

    monitor.stop()
    monitor.setDefaultInput(AudioInputDevice(id: 9, name: "New"))
    _ = waitUntil(0.2) { false }
    try require(fake.setCalls.isEmpty && !monitor.hasUnconfirmedChange,
                "a stopped monitor still changed the default input")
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
    ops.background = RefreshReader(
        readData: { _, _ in off.note(); return nil },
        processIsAlive: { _ in off.note(); return false },
        commandLine: { _ in off.note(); return .absent })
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
            commandLine: { [self] _ in finish(); return .command("onoats bot") })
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
        ops.background = gated.reader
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
    @MainActor
    static func main() throws {
        if CommandLine.arguments.count == 4,
           CommandLine.arguments[1] == "--append-writer",
           let delay = TimeInterval(CommandLine.arguments[2]) {
            Thread.sleep(forTimeInterval: delay)
            FileHandle.standardOutput.write(Data(CommandLine.arguments[3].utf8))
            return
        }
        guard CommandLine.arguments.count == 2 else {
            throw HarnessFailure(description: "usage: harness <isolated-home>")
        }
        let home = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let root = home.appendingPathComponent("data")
        try testAppVersionLabel()
        try testStartAuxiliaryStateSpace(root)
        try testExitDiagnosticIdentityStateSpace(root)
        try testHeartbeatAutomaticRecovery(root)
        try testHeartbeatRecoveryFailureAndCancellationMatrix(root)
        try testPruningQuarantineStateSpace(root)
        try testQuitOwnershipMatrix(root)
        try testDirectoryAuthority(root)
        try testStartPublicationAssociation(root)
        try testExternalRoutingAndPidReuse(root)
        try testPrestartDetailBoundaries(root)
        try testTelemetryNeverControlsLiveness(root)
        try testPanelTelemetryPresentationInputs(root)
        try testOwnedSeminarBadgeSurvivesTelemetryLoss(root)
        try testMissingCliDisablesStart(root)
        try testPerRunLogsPruningAndOwnedRouting(home)
        try testRunLogOwnerOutlivesOverlappingFlush(home)
        try testActiveRunLogSurvivesClockRollback(home)
        try testReservationFailureClearsPriorRunAuthority(home)
        try testNativeBoundedReadStateSpace(home)
        try testNativeCommandLineProbeIsBounded(home)
        try testStatusRecordsUseTheBoundedAuthorityReader(home)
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
        try testMicChangeSettlesOnAReadAfterTheSet()
        try testDeferredStartOutcomeStateSpace(root)
        try testDeferredStartWaitsForANewerPick(root)
        try testQuitCancelsADeferredStart(root)
        try testDeferredStartDecidesOnFreshLiveness(root)
        try testStartIsImmediateWithNoPendingMicChange(root)
        try testMonitorStartIsIdempotentAndStopSilencesSets()
        try testMicAccessReachesTheModelAndBlocksOnlyWhenOff(root)
        try testLifecyclePollRunsItsReadsOffTheMainActor(root)
        try testLifecycleTimerPollsOffTheMainActor(root)
        try testBackgroundResultInvalidationStateSpace(root)
        try testGenerationCacheRequiresPidCommandAndPositiveEpoch(root)
        try testUnknownIdentityProbeKeepsTheLastProvenVerdict(root)
        try testConfigStoreReadIsBoundedAndNeverOverwritesUnreadable(root)
        try testModelDeallocation(root)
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
