// Recorder state for the menu bar. PID identity is the sole liveness
// authority; lifecycle status and UI telemetry only decorate that verdict.
import AppKit
import CoreAudio
import Foundation
import SwiftUI

enum RecorderState: Equatable {
    case stopped
    case starting
    case running(ours: Bool)
    case stopping
    case failed(reason: String, detail: String?)
}


@MainActor
final class RecorderModel: ObservableObject {
    nonisolated static let statusSchemaVersion = 2
    static let sttServices = ["whisper", "websocket", "deepgram"]
    static let seminarCategory = "seminars"
    static let dataDirEnvironment = "ONOATS_DATA_DIR"
    static let dataDirArgument = "--data-dir"
    static let transcriptPreviewDefaultsKey = "showTranscriptPreview"
    static let invalidCategoryErrorTag = "ONOATS-ERROR invalid-category"
    static let runLogPrefix = "onoats-bot-"
    static let runLogSuffix = ".log"
    static let maxRunLogs = 10
    static let categoryErrorTailBytes = 64 * 1024
    static let telemetryMaxBytes = UiTelemetryContract.maxSnapshotBytes
    static let heartbeatStallExitReason = "capture-heartbeat-stalled"
    static let heartbeatRecoveryClassificationDelay: TimeInterval = 0.5
    static let heartbeatRecoveryStabilityWindow: TimeInterval = 60

    /// Stop/Flush helpers need only a deterministic executable search path and
    /// basic user/locale context. Never forward the app's API keys, recorder
    /// configuration, or dynamic-loader injection variables to these helpers.
    static func auxiliaryEnvironment(
        from source: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String] {
        var environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin"]
        for key in ["HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"] {
            if let value = source[key], !value.contains("\0") { environment[key] = value }
        }
        return environment
    }

    @Published var state: RecorderState = .stopped
    @Published var micDevice = "—"
    @Published var outputDevice = "—"
    @Published var inputDevices: [AudioInputDevice] = []
    @Published var defaultInputID = AudioObjectID(kAudioObjectUnknown)
    @Published var sttLabel: String?
    @Published var audioSource: String?
    @Published var startTime: Date?
    @Published var warning: String?
    @Published var schemaDrift = false
    @Published var sttService = "whisper"
    @Published var seminarMode = false
    @Published var dataDirDisplay = ""
    @Published private(set) var activeDataDir: URL? {
        didSet { invalidateBackgroundRefresh() }
    }
    @Published private(set) var nextDataDir: URL
    @Published private(set) var activeDataDirDisplay: String?
    @Published private(set) var nextDataDirDisplay = ""
    @Published var flushNote: String?
    /// Why the last config.toml edit from the panel was refused, or nil. The
    /// writer refuses an unreadable config rather than overwrite it, so the
    /// panel must say so instead of silently snapping the picker back.
    @Published private(set) var configWriteFailure: String?
    @Published var stopRequested = false
    @Published private(set) var prestartDetail: String?
    @Published private(set) var seminarConfigurationFailure = false
    @Published private(set) var lastFailureWasAppOwned = false
    @Published private(set) var mostRecentRunLogURL: URL?
    @Published private var mostRecentRunLogSink: RunLogSink?
    private var runLogFinishing = false
    private var runLogReservationAttempted = false
    @Published private(set) var mostRecentRunStartedAt: Date?
    @Published private(set) var automaticRecoveryActive = false

    @Published private(set) var meActivity: UiTelemetryActivity?
    @Published private(set) var themActivity: UiTelemetryActivity?
    @Published private(set) var meStt: UiTelemetrySttBranch?
    @Published private(set) var themStt: UiTelemetrySttBranch?
    @Published private(set) var aggregateStt: UiSttState?
    @Published private(set) var telemetryCategory: String?
    @Published private(set) var transcriptPreview: UiTelemetryTranscript?
    @Published private(set) var telemetryAvailable = false
    @Published private(set) var transcriptPreviewEnabled: Bool

    var categoryForDisplay: String? {
        if proc != nil, seminarMode { return Self.seminarCategory }
        return telemetryCategory == Self.seminarCategory ? Self.seminarCategory : nil
    }
    var categoryUnavailable: Bool {
        if case .running(ours: false) = state { return categoryForDisplay == nil }
        return false
    }

    private let ops: SystemOps
    private let hop: MainActorHop
    private let defaults: UserDefaults
    private let dataDirResolver: @Sendable () -> URL
    private var proc: ProcessHandle? {
        didSet { invalidateBackgroundRefresh() }
    }
    private var auxiliary: [ObjectIdentifier: ProcessHandle] = [:]
    /// Published because it gates `canStart`.
    @Published private var quitRequestedAt: Date?
    private var quitPoll: PollHandle?
    private var userRequestedStop = false
    private var spawnedAt: Date?
    private var statusPoll: PollHandle?
    private var audioMonitor: AudioDeviceMonitor?
    /// The latest mic pick a started recording has accounted for (waited for
    /// and noted). A pick is waited for by at most one recording, so a pick
    /// macOS never applies costs one Start its wait, not every later one.
    private var reportedPickEpoch = 0
    /// What a Start notes about the latest pick. `timedOut` is the Start's own
    /// deadline, never a monitor outcome.
    private enum MicNote { case none, failed, timedOut }
    private struct MicDecision {
        let epoch: Int
        let note: MicNote
    }
    /// A Start that could not record at once. It waits for the latest mic pick
    /// to resolve (or its deadline), then for fresh liveness of where it would
    /// record, read off the main actor; it launches in the same main-actor step
    /// that reads the mic outcome again. Everything it launches with is fixed
    /// at the click.
    private struct PendingStart {
        let token: UInt64
        let directory: URL
        let seminar: Bool
        /// `micChangeWait` after the click. A one-shot's callback can already be
        /// queued when it is cancelled, so every callback carries `token`.
        let deadline: PollHandle
        var deadlinePassed = false
        var wake: UUID?
        /// Open from the moment the mic decision is ready until an answer
        /// decides or `bound` passes.
        var check: LivenessCheck?
    }
    private struct LivenessCheck {
        let id: UInt64
        /// `livenessWait` after the check opened.
        let bound: PollHandle
    }
    @Published private var pendingStart: PendingStart?
    private var pendingStartToken: UInt64 = 0
    private var livenessCheckSerial: UInt64 = 0
    /// True while a Start waits for a mic change or for liveness.
    var startDeferred: Bool { pendingStart != nil }
    /// How long `start()` waits for a pending mic change before recording anyway.
    var micChangeWait: TimeInterval = 3
    /// How long a waiting Start waits for a conclusive liveness answer before it
    /// gives up without recording.
    var livenessWait: TimeInterval = 2
    static let livenessUnknownNote =
        "Did not start: could not tell whether a recorder is already running in this "
        + "data directory. Try Start again."
    /// The last applied lifecycle read could not prove whether its recorder
    /// runs, so a Start must not trust it and asks again first.
    private var livenessInconclusive = false
    /// False until the first background CoreAudio snapshot has been applied.
    @Published private(set) var audioDevicesLoaded = false
    /// Microphone privacy state as of the last background read.
    @Published private(set) var micAccess = MicAccess.notDetermined
    /// The capturer checks the same grant before opening either audio socket and
    /// exits `mic-denied`, so with access off a menu-bar Start fails outright.
    static let micAccessWarningText =
        "Microphone access is off for Onoats, so recording will fail to start (mic-denied). "
        + "Turn it on in System Settings › Privacy & Security › Microphone."
    /// `.restricted`: a policy (a device-management profile or Screen Time) holds
    /// the setting, so the user cannot turn it on from System Settings.
    static let micAccessRestrictedWarningText =
        "Microphone access for Onoats is restricted on this Mac, so recording will fail to "
        + "start (mic-denied). Ask whoever manages this Mac to allow it."
    /// What the panel and Settings show about microphone access, or nil.
    var micAccessWarning: String? {
        guard audioDevicesLoaded else { return nil }
        switch micAccess {
        case .denied: return Self.micAccessWarningText
        case .restricted: return Self.micAccessRestrictedWarningText
        case .granted, .notDetermined: return nil
        }
    }
    private var telemetryPoll: PollHandle?
    private var stopRequestedForPid: Int32?
    private var stopRequestedForStartEpoch: Double?
    private struct RecorderGeneration: Hashable {
        let pid: Int32
        let command: String
        let startEpoch: Double
    }
    private var ownedRecorderGeneration: RecorderGeneration?

    private struct HeartbeatRecoveryRequest {
        let failedGeneration: RecorderGeneration
        let directory: URL
        let seminarMode: Bool
        let token: UInt64
        let failureReason: String
        let failureDetail: String?
    }
    private var heartbeatRecoveryRequest: HeartbeatRecoveryRequest?
    private var heartbeatRecoveryClassification: PollHandle?
    private var heartbeatRecoveryStability: PollHandle?
    private var heartbeatRecoveryGeneration: RecorderGeneration?
    private var heartbeatRecoveryReady = false
    private var heartbeatRecoveryToken: UInt64 = 0
    private var heartbeatRecoveryStabilityToken: UInt64 = 0
    private var heartbeatRecoveryBudgetConsumed = false

    private struct ControlAuthority: Equatable {
        let directory: URL
        let pid: Int32
        let startEpoch: Double
    }
    private var controlAuthority: ControlAuthority?

    var cliPath: String {
        if let override = defaults.string(forKey: "cliPath"), !override.isEmpty {
            return (override as NSString).expandingTildeInPath
        }
        return NSHomeDirectory() + "/.local/bin/onoats"
    }
    var cliAvailable: Bool { ops.isExecutable(at: URL(fileURLWithPath: cliPath)) }
    var capturerPath: String { Bundle.main.bundlePath + "/Contents/MacOS/onoats-capturer" }
    var dataDir: URL { nextDataDir }
    var logsDirectory: URL {
        URL(fileURLWithPath: NSHomeDirectory() + "/Library/Logs/Onoats", isDirectory: true)
    }

    /// The phase the panel and the menu-bar icon show: `state`, except that a
    /// Start waiting for a mic change already reads as Starting.
    var displayState: RecorderState {
        switch state {
        case .stopped, .failed: return startDeferred ? .starting : state
        case .starting, .running, .stopping: return state
        }
    }

    var isOwnedSession: Bool {
        if case .running(ours: true) = state { return true }
        return proc != nil
    }

    var canOpenLogForCurrentSurface: Bool {
        if isOwnedSession { return true }
        if case .failed = state { return lastFailureWasAppOwned }
        return false
    }

    nonisolated static func resolveDataDir() -> URL {
        if let value = ConfigStore.readValue(section: "storage", key: "data_dir") {
            return URL(fileURLWithPath: (value as NSString).expandingTildeInPath)
        }
        return URL(fileURLWithPath: NSHomeDirectory() + "/.local/share/onoats")
    }

    /// Builds the device monitor around the model's publish callback; tests pass
    /// one with a fake read/set and `observeSystem: false`.
    typealias AudioMonitorFactory =
        (@escaping @Sendable (AudioDeviceSnapshot) -> Void) -> AudioDeviceMonitor

    init(
        systemOps: SystemOps? = nil,
        userDefaults: UserDefaults = .standard,
        resolveDataDir: (@Sendable () -> URL)? = nil,
        startPolling: Bool = true,
        makeAudioMonitor: AudioMonitorFactory? = nil
    ) {
        ops = systemOps ?? NativeSystemOps()
        hop = ops.mainActorHop
        defaults = userDefaults
        dataDirResolver = resolveDataDir ?? { Self.resolveDataDir() }
        nextDataDir = dataDirResolver()
        transcriptPreviewEnabled = userDefaults.bool(forKey: Self.transcriptPreviewDefaultsKey)
        // A passed factory always builds the monitor; without one, only a
        // polling model reads the real devices.
        let factory = makeAudioMonitor ?? (startPolling ? { AudioDeviceMonitor(publish: $0) } : nil)
        if let factory {
            // CoreAudio is read off the main actor: a slow coreaudiod answer
            // must never freeze the menu (see AudioDeviceMonitor).
            let hop = hop
            let publish: @Sendable (AudioDeviceSnapshot) -> Void = { [weak self] snapshot in
                // In order, so snapshots apply in the order they were read.
                hop.submit { [weak self] in self?.applyAudioDevices(snapshot) }
            }
            let monitor = factory(publish)
            audioMonitor = monitor
            monitor.start()
        }
        refresh()
        if startPolling {
            statusPoll = ops.schedule(every: 1.0) { [weak self] in self?.refreshInBackground() }
            telemetryPoll = ops.schedule(every: 0.25) { [weak self] in self?.refreshTelemetry() }
        }
    }

    deinit {
        audioMonitor?.stop()
        statusPoll?.cancel()
        telemetryPoll?.cancel()
        quitPoll?.cancel()
        heartbeatRecoveryClassification?.cancel()
        heartbeatRecoveryStability?.cancel()
    }

    private func displayPath(_ url: URL) -> String {
        url.path.replacingOccurrences(of: NSHomeDirectory(), with: "~")
    }
    private func refreshDirectoryDisplays(configured: URL) {
        if configured.standardizedFileURL != nextDataDir.standardizedFileURL {
            schemaDrift = false
        }
        nextDataDir = configured
        nextDataDirDisplay = displayPath(configured)
        dataDirDisplay = nextDataDirDisplay
        activeDataDirDisplay = activeDataDir.map(displayPath)
    }

    private func readStatus(under directory: URL) -> StatusRecord? {
        adoptStatus(RecorderRecordReader.status(
            under: directory, expectedSchema: Self.statusSchemaVersion, using: ops))
    }

    /// The one mapping from a status read to `schemaDrift` and a usable record.
    private func adoptStatus(_ read: StatusRecordRead) -> StatusRecord? {
        switch read {
        case .missingOrInvalid:
            schemaDrift = false
            return nil
        case .unsupportedSchema:
            schemaDrift = true
            return nil
        case .record(let record):
            schemaDrift = false
            return record
        }
    }

    private func readPid(under directory: URL) -> RecorderPidRecord? {
        RecorderRecordReader.pid(under: directory, using: ops)
    }

    private func processAlive(
        _ pid: Int32, storedCmdline: String, startEpoch: Double
    ) -> Bool {
        let result = Self.probeAlive(
            pid, storedCmdline: storedCmdline, startEpoch: startEpoch,
            prior: identityVerdict, reader: MainActorRefreshReader(ops: ops))
        identityVerdict = result.verdict
        return result.liveness == .running
    }

    /// What one lifecycle read proves about a recorder. `unknown`: a live PID
    /// whose identity probe stalled with no earlier proof for that generation.
    fileprivate enum Liveness { case running, notRunning, unknown }

    /// Whether the recorded PID is still the recorder, and the verdict to keep.
    /// Pure of model state so the lifecycle poll can run it off the main actor.
    nonisolated fileprivate static func probeAlive(
        _ pid: Int32, storedCmdline: String, startEpoch: Double,
        prior: IdentityVerdict?, reader: some RefreshReading
    ) -> (liveness: Liveness, verdict: IdentityVerdict?) {
        guard !storedCmdline.isEmpty, startEpoch.isFinite, startEpoch > 0 else {
            return (.notRunning, prior)
        }
        guard reader.isAlive(pid) else { return (.notRunning, nil) }
        // A PID may be recycled while a cached fingerprint is still fresh.
        // Revalidate the live command on every lifecycle refresh; the PID file's
        // positive epoch still keys downstream status and telemetry authority.
        let generation = IdentityVerdict(
            pid: pid, cmdline: storedCmdline, startEpoch: startEpoch, alive: true)
        switch reader.command(of: pid) {
        case .command(let live):
            let matches = live == storedCmdline
            return (matches ? .running : .notRunning, IdentityVerdict(
                pid: pid, cmdline: storedCmdline, startEpoch: startEpoch, alive: matches))
        case .absent:
            return (.notRunning, nil)
        case .unknown:
            // A stalled probe proves nothing: keep the last proven verdict for
            // this exact generation (so a slow `ps` cannot flip a live recorder
            // to Stopped and invite a second Start). With no prior proof the
            // display fails closed and a Start does not trust it.
            if let prior, prior.sameGeneration(as: generation) {
                return (prior.alive ? .running : .notRunning, prior)
            }
            return (.unknown, prior)
        }
    }

    /// The inline `refresh()`'s reads, through the main-actor `ops`. Not
    /// Sendable, so it cannot be handed to the poll's queue, where it would trap.
    fileprivate struct MainActorRefreshReader: RefreshReading {
        let ops: SystemOps
        func read(_ url: URL, maxBytes: Int) -> Data? {
            MainActor.assumeIsolated { ops.readData(at: url, maxBytes: maxBytes) }
        }
        func isAlive(_ pid: Int32) -> Bool {
            MainActor.assumeIsolated { ops.processIsAlive(pid) }
        }
        func command(of pid: Int32) -> CommandLineProbe {
            MainActor.assumeIsolated { ops.commandLine(pid) }
        }
    }

    fileprivate struct IdentityVerdict {
        let pid: Int32
        let cmdline: String
        let startEpoch: Double
        let alive: Bool
        func sameGeneration(as other: IdentityVerdict) -> Bool {
            pid == other.pid && cmdline == other.cmdline && startEpoch == other.startEpoch
        }
    }
    private var identityVerdict: IdentityVerdict? {
        didSet { invalidateBackgroundRefresh() }
    }

    private func setControlAuthority(_ authority: ControlAuthority?) {
        if controlAuthority != authority { clearTelemetry() }
        controlAuthority = authority
        if authority == nil { clearTelemetry() }
    }

    /// Publish a background CoreAudio read. Assigns only what changed so the
    /// views are not invalidated by identical snapshots.
    func applyAudioDevices(_ snapshot: AudioDeviceSnapshot) {
        if !audioDevicesLoaded { audioDevicesLoaded = true }
        if micAccess != snapshot.micAccess { micAccess = snapshot.micAccess }
        if outputDevice != snapshot.outputDevice { outputDevice = snapshot.outputDevice }
        // A snapshot decided before the user's latest pick (already queued on the
        // main queue when the pick landed) still reports the old default.
        if snapshot.pickEpoch >= audioMonitor?.micChange.epoch ?? 0 {
            if micDevice != snapshot.micDevice { micDevice = snapshot.micDevice }
            if defaultInputID != snapshot.defaultInputID {
                defaultInputID = snapshot.defaultInputID
            }
        }
        setPickerOptions(snapshot.inputDevices)
    }

    /// The picker's options always contain its selection: a read can list the
    /// devices without the one just picked (pinned) or without the default it
    /// reports, and a picker whose selection has no option shows nothing.
    private func setPickerOptions(_ devices: [AudioInputDevice]) {
        var options = devices
        if defaultInputID != kAudioObjectUnknown,
           !options.contains(where: { $0.id == defaultInputID }) {
            options.append(AudioInputDevice(id: defaultInputID, name: micDevice))
            options.sort { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
        }
        if inputDevices != options { inputDevices = options }
    }

    /// Everything the lifecycle poll reads from disk and the process table.
    fileprivate struct RefreshFacts {
        let sttService: String
        let configured: URL
        let directory: URL
        let status: StatusRecordRead
        let pid: RecorderPidRecord?
        var liveness: Liveness
        var verdict: IdentityVerdict?
        var alive: Bool { liveness == .running }
    }

    /// The blocking half of a refresh: config, status and PID file reads and the
    /// `ps` identity probe. Takes copies of the model state it needs and touches
    /// none, so it can run on a background queue.
    nonisolated fileprivate static func gatherRefresh(
        resolveDataDir: @Sendable () -> URL, activeDataDir: URL?, prior: IdentityVerdict?,
        reader: some RefreshReading
    ) -> RefreshFacts {
        let stt = ConfigStore.readValue(section: "stt", key: "service") ?? "whisper"
        let configured = resolveDataDir()
        let directory = activeDataDir ?? configured
        let read = { (url: URL, maxBytes: Int) in reader.read(url, maxBytes: maxBytes) }
        let status = RecorderRecordReader.status(
            under: directory, expectedSchema: statusSchemaVersion, read: read)
        let pid = RecorderRecordReader.pid(under: directory, read: read)
        var verdict = prior
        var liveness = Liveness.notRunning
        if let pid {
            let result = probeAlive(
                pid.pid, storedCmdline: pid.cmdline, startEpoch: pid.startEpoch,
                prior: prior, reader: reader)
            liveness = result.liveness
            verdict = result.verdict
        }
        return RefreshFacts(
            sttService: stt, configured: configured, directory: directory,
            status: status, pid: pid, liveness: liveness, verdict: verdict)
    }

    /// A background result gathered before a bump is dropped instead of applied
    /// over newer state. The complete set of bumps: every write to `proc` (spawn,
    /// exit), `activeDataDir` (the directory the gather reads) and
    /// `identityVerdict` (the gather's prior, also written by main-actor probes),
    /// each through its `didSet`, plus every inline `refresh()`.
    private var refreshGeneration = 0
    /// The generations whose poll read is still running. A read stuck on an
    /// unresponsive volume holds back only later ticks of its own generation, so
    /// a spawn, an exit or a new directory gets its own read at once; the cap
    /// bounds the workers a dead volume can hold.
    private var pollGathers: Set<Int> = []
    static let maxPollGathers = 4

    private func invalidateBackgroundRefresh() { refreshGeneration &+= 1 }

    /// The 1 s lifecycle poll. With a background reader the blocking reads run off
    /// the main actor and are applied on it; without one (test fakes) it is the
    /// inline `refresh()`.
    func refreshInBackground() {
        guard let reader = ops.backgroundReader else {
            refresh()
            return
        }
        let generation = refreshGeneration
        guard !pollGathers.contains(generation), pollGathers.count < Self.maxPollGathers
        else { return }
        pollGathers.insert(generation)
        let resolve = dataDirResolver
        let activeDir = activeDataDir
        let prior = identityVerdict
        let hop = hop
        ops.backgroundRunner.submit { [weak self] in
            let facts = Self.gatherRefresh(
                resolveDataDir: resolve, activeDataDir: activeDir, prior: prior, reader: reader)
            hop.submit { [weak self] in
                guard let self else { return }
                self.pollGathers.remove(generation)
                guard generation == self.refreshGeneration else { return }
                self.applyGathered(facts)
            }
        }
    }

    /// Applies a lifecycle read made off the main actor.
    private func applyGathered(_ facts: RefreshFacts) {
        var facts = facts
        // An external recorder that exited after the probe leaves no bump
        // behind; a non-blocking signal-0 re-check catches the common case. It
        // is not an identity proof (a recycled PID passes), and need not be: any
        // published liveness is up to one poll old anyway, the next poll's `ps`
        // probe corrects it, and Stop/Flush send --expected-pid/
        // --expected-start-epoch, which the CLI re-verifies against the live
        // command line.
        if facts.alive, let pid = facts.pid, !ops.processIsAlive(pid.pid) {
            facts.liveness = .notRunning
            facts.verdict = nil
        }
        applyRefresh(facts)
    }

    func refresh() {
        invalidateBackgroundRefresh()
        applyRefresh(Self.gatherRefresh(
            resolveDataDir: dataDirResolver, activeDataDir: activeDataDir,
            prior: identityVerdict, reader: MainActorRefreshReader(ops: ops)))
    }

    private func applyRefresh(_ facts: RefreshFacts) {
        sttService = facts.sttService
        let configured = facts.configured
        let directory = facts.directory
        refreshDirectoryDisplays(configured: configured)
        let status = adoptStatus(facts.status)
        identityVerdict = facts.verdict
        livenessInconclusive = facts.liveness == .unknown
        let pid = facts.pid
        let alive = facts.alive
        if proc == nil, alive, activeDataDir == nil {
            activeDataDir = directory
            activeDataDirDisplay = displayPath(directory)
        }

        let ownedPublication: Bool = {
            guard let handle = proc, handle.isRunning, alive, let pid, let attempt = spawnedAt
            else { return false }
            return pid.pid == handle.pid && pid.startEpoch >= attempt.timeIntervalSince1970
        }()
        let externalPublication = proc == nil && alive
        let authority: ControlAuthority? = {
            guard (ownedPublication || externalPublication), let pid else { return nil }
            return ControlAuthority(
                directory: directory, pid: pid.pid, startEpoch: pid.startEpoch)
        }()
        setControlAuthority(authority)

        let matchingStatus: StatusRecord? = {
            guard let authority, let status,
                  status.pid == authority.pid, status.start_time == authority.startEpoch
            else { return nil }
            return status
        }()
        sttLabel = matchingStatus.flatMap { $0.stt_label.isEmpty ? nil : $0.stt_label }
        audioSource = matchingStatus.flatMap { $0.audio_source.isEmpty ? nil : $0.audio_source }
        startTime = matchingStatus.map { Date(timeIntervalSince1970: $0.start_time) }
        warning = matchingStatus?.warning

        if let handle = proc, handle.isRunning {
            if ownedPublication {
                ownedRecorderPidWasPublished = true
                if let pid {
                    ownedRecorderGeneration = RecorderGeneration(
                        pid: pid.pid, command: pid.cmdline, startEpoch: pid.startEpoch)
                }
                prestartDetail = nil
                if case .stopping = state {} else { state = .running(ours: true) }
                if let generation = ownedRecorderGeneration {
                    confirmAutomaticRecovery(generation)
                }
            } else {
                suspendAutomaticRecoveryStability()
                if let status, let attempt = spawnedAt,
                   status.pid == handle.pid,
                   status.start_time >= attempt.timeIntervalSince1970,
                   status.running {
                    prestartDetail = status.warning
                } else { prestartDetail = nil }
                if case .stopping = state {} else { state = .starting }
            }
            return
        }
        if proc != nil { return }

        if automaticRecoveryActive {
            // Classification and old-log retirement intentionally run with no
            // retained child. Keep the admitted recovery visible until its
            // token either starts a replacement or settles as a failure.
            state = .starting
            return
        }

        let stoppedTargetGone = stopRequestedForPid != nil
            && (pid?.pid != stopRequestedForPid || pid?.startEpoch != stopRequestedForStartEpoch)
        if !alive || stoppedTargetGone {
            stopRequested = false
            stopRequestedForPid = nil
            stopRequestedForStartEpoch = nil
        }
        if alive {
            state = .running(ours: false)
        } else {
            prestartDetail = nil
            clearTelemetry()
            activeDataDir = nil
            activeDataDirDisplay = nil
            if case .failed = state {} else { state = .stopped }
        }
    }

    /// Four-hertz display poll. This method deliberately never assigns state.
    func refreshTelemetry() {
        guard let authority = controlAuthority,
              let data = ops.readData(
                at: authority.directory.appendingPathComponent(
                    ".active/\(UiTelemetryContract.fileName)"),
                maxBytes: Self.telemetryMaxBytes),
              let snapshot = UiTelemetryDecoder.decode(
                data, expectedPid: authority.pid, expectedStartEpoch: authority.startEpoch,
                now: ops.now())
        else {
            clearTelemetry()
            return
        }
        telemetryAvailable = true
        meActivity = snapshot.me
        themActivity = snapshot.them
        meStt = snapshot.meStt
        themStt = snapshot.themStt
        aggregateStt = snapshot.aggregateStt
        telemetryCategory = snapshot.lockedCategory
        transcriptPreview = transcriptPreviewEnabled ? snapshot.transcript : nil
    }

    private func clearTelemetry() {
        telemetryAvailable = false
        meActivity = nil
        themActivity = nil
        meStt = nil
        themStt = nil
        aggregateStt = nil
        telemetryCategory = nil
        transcriptPreview = nil
    }

    func setTranscriptPreviewEnabled(_ enabled: Bool) {
        transcriptPreviewEnabled = enabled
        defaults.set(enabled, forKey: Self.transcriptPreviewDefaultsKey)
        if enabled { refreshTelemetry() } else { transcriptPreview = nil }
    }

    private var canSpawnRecorder: Bool {
        proc == nil && mostRecentRunLogSink == nil && cliAvailable
    }
    /// A user Start may spawn: also refused while Quit waits for its helpers,
    /// which never asked a new recorder to stop.
    private var userStartAllowed: Bool {
        canSpawnRecorder && !automaticRecoveryActive && quitRequestedAt == nil
    }
    var canStart: Bool { userStartAllowed && pendingStart == nil }

    func start() {
        guard canStart else { return }
        invalidateHeartbeatRecovery(resetBudget: true)
        let directory = dataDirResolver()
        let seminar = seminarMode
        // The capturer binds the system default input at launch, so a pick macOS
        // does not report yet must land first, or the session records the old
        // device while the picker shows the new one. A Start that records at
        // once trusts the last poll (at most a second old; the CLI's directory
        // lock refuses a second recorder) unless that poll proved nothing.
        if !livenessInconclusive, let decision = micDecision(deadlinePassed: false) {
            launch(directory: directory, seminar: seminar, decision)
            return
        }
        pendingStartToken &+= 1
        let token = pendingStartToken
        let deadline = ops.schedule(after: micChangeWait) { [weak self] in
            self?.pendingStartDeadlinePassed(token: token)
        }
        pendingStart = PendingStart(
            token: token, directory: directory, seminar: seminar, deadline: deadline)
        advancePendingStart()
    }

    /// What a Start records with, from the monitor's record as it is NOW (a wake
    /// is only a prompt: a newer pick or read can land between it and this).
    /// nil: keep waiting.
    private func micDecision(deadlinePassed: Bool) -> MicDecision? {
        guard let monitor = audioMonitor else {
            return MicDecision(epoch: reportedPickEpoch, note: .none)
        }
        let change = monitor.micChange
        guard change.epoch > reportedPickEpoch else {
            return MicDecision(epoch: reportedPickEpoch, note: .none)
        }
        switch change.outcome {
        case .confirmed?: return MicDecision(epoch: change.epoch, note: .none)
        case .failed?: return MicDecision(epoch: change.epoch, note: .failed)
        case nil: return deadlinePassed ? MicDecision(epoch: change.epoch, note: .timedOut) : nil
        }
    }

    private func armPendingStartWake(token: UInt64) {
        guard let monitor = audioMonitor else { return }
        if let stale = pendingStart?.wake { monitor.cancelWake(stale) }
        let hop = hop
        let key = monitor.whenMicChangeResolves { [weak self] in
            hop.submit { [weak self] in self?.pendingStartWoke(token: token) }
        }
        if pendingStart?.token == token { pendingStart?.wake = key }
    }

    private func pendingStartWoke(token: UInt64) {
        guard pendingStart?.token == token else { return }
        advancePendingStart()
    }

    private func pendingStartDeadlinePassed(token: UInt64) {
        guard pendingStart?.token == token else { return }
        pendingStart?.deadlinePassed = true
        advancePendingStart()
    }

    /// The waiting Start's mic phase, on the click, a wake and the deadline:
    /// once the mic decision is ready it asks for liveness. Nothing here
    /// launches; a liveness answer does.
    private func advancePendingStart() {
        guard let pending = pendingStart, pending.check == nil else { return }
        guard micDecision(deadlinePassed: pending.deadlinePassed) != nil else {
            armPendingStartWake(token: pending.token)
            return
        }
        if let key = pending.wake { audioMonitor?.cancelWake(key) }
        pendingStart?.wake = nil
        livenessCheckSerial &+= 1
        let id = livenessCheckSerial
        let token = pending.token
        let bound = ops.schedule(after: livenessWait) { [weak self] in
            self?.livenessCheckTimedOut(token: token, check: id)
        }
        pendingStart?.check = LivenessCheck(id: id, bound: bound)
        askLiveness(token: token, check: id)
    }

    /// Whether a recorder runs where the menu tracks one and where this Start
    /// would record, read with the poll's reader off the main actor (inline
    /// only for test fakes without one).
    private func askLiveness(token: UInt64, check: UInt64) {
        guard let pending = pendingStart else { return }
        let tracked = activeDataDir
        var directories = [pending.directory]
        if let tracked, tracked.standardizedFileURL != pending.directory.standardizedFileURL {
            directories.insert(tracked, at: 0)
        }
        let resolve = dataDirResolver
        let prior = identityVerdict
        guard let reader = ops.backgroundReader else {
            livenessAnswered(token: token, check: check, tracked: tracked, Self.gatherLiveness(
                in: directories, resolveDataDir: resolve, prior: prior,
                reader: MainActorRefreshReader(ops: ops)))
            return
        }
        let hop = hop
        ops.backgroundRunner.submit { [weak self, directories] in
            let answer = Self.gatherLiveness(
                in: directories, resolveDataDir: resolve, prior: prior, reader: reader)
            hop.submit { [weak self] in
                self?.livenessAnswered(token: token, check: check, tracked: tracked, answer)
            }
        }
    }

    fileprivate struct LivenessAnswer {
        let liveness: Liveness
        /// Every directory read, in order, up to the one a recorder runs in.
        let facts: [RefreshFacts]
    }

    nonisolated fileprivate static func gatherLiveness(
        in directories: [URL], resolveDataDir: @Sendable () -> URL, prior: IdentityVerdict?,
        reader: some RefreshReading
    ) -> LivenessAnswer {
        var read: [RefreshFacts] = []
        var inconclusive = false
        for directory in directories {
            let facts = gatherRefresh(
                resolveDataDir: resolveDataDir, activeDataDir: directory, prior: prior,
                reader: reader)
            read.append(facts)
            switch facts.liveness {
            case .running: return LivenessAnswer(liveness: .running, facts: read)
            case .unknown: inconclusive = true
            case .notRunning: break
            }
        }
        return LivenessAnswer(liveness: inconclusive ? .unknown : .notRunning, facts: read)
    }

    /// The one launch point for a waiting Start. From the mic read below to the
    /// spawn nothing blocks, so the decision it launches with is current.
    private func livenessAnswered(
        token: UInt64, check: UInt64, tracked: URL?, _ answer: LivenessAnswer
    ) {
        guard let pending = pendingStart, pending.token == token,
              pending.check?.id == check else { return }
        // The menu started or stopped tracking a recorder meanwhile.
        guard activeDataDir == tracked else {
            askLiveness(token: token, check: check)
            return
        }
        switch answer.liveness {
        case .running:
            // Show it the way a poll would; the tracked directory's read first,
            // so a recorder found where this Start launches is adopted.
            retirePendingStart()
            for facts in answer.facts { applyGathered(facts) }
        case .unknown:
            // Proves nothing either way: no spawn, and no immediate re-ask (a
            // probe that fails fast would spin). The check's bound decides.
            break
        case .notRunning:
            guard userStartAllowed else {
                retirePendingStart()
                return
            }
            guard let decision = micDecision(deadlinePassed: pending.deadlinePassed) else {
                // The pick became unresolved while liveness was read: wait for
                // it again, then read liveness afresh.
                pending.check?.bound.cancel()
                pendingStart?.check = nil
                advancePendingStart()
                return
            }
            retirePendingStart()
            launch(directory: pending.directory, seminar: pending.seminar, decision)
        }
    }

    private func livenessCheckTimedOut(token: UInt64, check: UInt64) {
        guard let pending = pendingStart, pending.token == token,
              pending.check?.id == check else { return }
        retirePendingStart()
        NSLog("onoats: could not tell within %.1f s whether a recorder runs in %@; not starting",
              livenessWait, pending.directory.path)
        flushNote = Self.livenessUnknownNote
    }

    private func launch(directory: URL, seminar: Bool, _ decision: MicDecision) {
        beginStart(directory: directory, seminar: seminar, automatic: false)
        guard proc != nil else { return }
        reportedPickEpoch = decision.epoch
        // Set after `beginStart`, which clears the note.
        switch decision.note {
        case .none:
            break
        case .failed:
            flushNote = "The microphone change failed; this recording uses the previous microphone"
        case .timedOut:
            NSLog("onoats: the mic change was not confirmed after %.1f s; starting anyway",
                  micChangeWait)
            flushNote = "Started before the microphone change reached macOS; "
                + "this recording may use the previous microphone"
        }
    }

    private func retirePendingStart() {
        guard let pending = pendingStart else { return }
        pending.deadline.cancel()
        pending.check?.bound.cancel()
        if let key = pending.wake { audioMonitor?.cancelWake(key) }
        pendingStart = nil
    }

    /// Ask for a fresh device read (Settings opened); never blocks.
    func refreshAudioDevices() { audioMonitor?.requestRefresh() }

    private func beginStart(directory pinned: URL, seminar: Bool, automatic: Bool) {
        guard canSpawnRecorder else { return }
        userRequestedStop = false
        if !automatic { flushNote = nil }
        prestartDetail = nil
        seminarConfigurationFailure = false
        lastFailureWasAppOwned = false
        ownedRecorderPidWasPublished = false
        ownedRecorderGeneration = nil
        setControlAuthority(nil)
        seminarMode = seminar
        activeDataDir = pinned
        refreshDirectoryDisplays(configured: pinned)
        let attempt = ops.now()
        spawnedAt = attempt
        runLogReservationAttempted = true
        mostRecentRunLogURL = nil
        mostRecentRunStartedAt = nil
        runLogFinishing = false
        let initialSpawnEpoch = Int64((attempt.timeIntervalSince1970 * 1000).rounded(.down))
        let runLog: RunLogSink
        do {
            runLog = try reserveRunLog(startingAt: initialSpawnEpoch)
        } catch {
            spawnedAt = nil
            activeDataDir = nil
            activeDataDirDisplay = nil
            lastFailureWasAppOwned = true
            if automatic {
                settleAutomaticRecoveryFailure(
                    reason: "log-reservation-failed", detail: error.localizedDescription,
                    note: "Automatic capture recovery could not create its run log")
            } else {
                state = .failed(
                    reason: "log-reservation-failed", detail: error.localizedDescription)
            }
            return
        }
        mostRecentRunLogSink = runLog
        mostRecentRunLogURL = runLog.url
        mostRecentRunStartedAt = attempt
        var environment = ProcessInfo.processInfo.environment
        environment["AUDIO_SOURCE"] = "socket"
        environment["ONOATS_CAPTURER_BIN"] = capturerPath
        environment[Self.dataDirEnvironment] = pinned.path
        var p = ProcessArguments(arguments: ["bot"])
        if seminar { p.arguments? += ["--category", Self.seminarCategory] }
        let request = ProcessRequest(
            executable: URL(fileURLWithPath: cliPath), arguments: p.arguments ?? ["bot"],
            environment: environment, outputSink: runLog)
        do {
            let handle = try ops.spawn(request) { [weak self] handle in self?.handleExit(handle) }
            proc = handle
            state = .starting
            pruneRunLogs()
        } catch {
            runLog.closeOwner()
            mostRecentRunLogSink = nil
            spawnedAt = nil
            activeDataDir = nil
            activeDataDirDisplay = nil
            lastFailureWasAppOwned = true
            let reason = automatic ? "automatic-restart-spawn-failed" : "spawn-failed"
            if automatic {
                settleAutomaticRecoveryFailure(
                    reason: reason, detail: error.localizedDescription,
                    note: "Automatic capture recovery failed to start")
            } else {
                state = .failed(reason: reason, detail: error.localizedDescription)
            }
            pruneRunLogs()
        }
    }

    func stop() {
        if let handle = proc {
            // Latch intent while this retained generation still belongs to us.
            // The exit callback may already be queued after isRunning flipped.
            userRequestedStop = true
            if automaticRecoveryActive, !handle.isRunning {
                cancelAutomaticRecovery()
                return
            }
            state = .stopping
            if handle.isRunning { handle.terminate() }
            return
        }
        if automaticRecoveryActive {
            cancelAutomaticRecovery()
        }
    }

    func cancelAutomaticRecovery() {
        guard automaticRecoveryActive else { return }
        let request = heartbeatRecoveryRequest
        heartbeatRecoveryToken &+= 1
        heartbeatRecoveryClassification?.cancel()
        heartbeatRecoveryClassification = nil
        heartbeatRecoveryStability?.cancel()
        heartbeatRecoveryStability = nil
        heartbeatRecoveryStabilityToken &+= 1
        heartbeatRecoveryGeneration = nil
        heartbeatRecoveryRequest = nil
        automaticRecoveryActive = false
        flushNote = "Automatic capture recovery cancelled"
        if let handle = proc {
            userRequestedStop = true
            if handle.isRunning {
                state = .stopping
                handle.terminate()
            } else {
                state = .failed(
                    reason: request?.failureReason ?? Self.heartbeatStallExitReason,
                    detail: request?.failureDetail)
            }
        } else {
            state = .failed(
                reason: request?.failureReason ?? Self.heartbeatStallExitReason,
                detail: request?.failureDetail)
        }
    }

    func quitApp() {
        guard quitRequestedAt == nil else { return }
        quitRequestedAt = ops.now()
        retirePendingStart()
        if automaticRecoveryActive, proc?.isRunning != true {
            cancelAutomaticRecovery()
        } else if let handle = proc, handle.isRunning, !userRequestedStop {
            stop()
        }
        finishQuitIfReady()
        guard quitRequestedAt != nil else { return }
        quitPoll = ops.schedule(every: 0.25) { [weak self] in self?.finishQuitIfReady() }
    }

    private func finishQuitIfReady() {
        guard let requested = quitRequestedAt else { return }
        // Only retained children are ours. An external recorder keeps running.
        if proc?.isRunning != true && !auxiliary.values.contains(where: { $0.isRunning }) {
            quitPoll?.cancel()
            quitPoll = nil
            quitRequestedAt = nil
            ops.terminateApplication()
        } else if ops.now().timeIntervalSince(requested) >= 15 {
            // Killing the supervisor would bypass its capturer-group teardown.
            // Keep the app/handles alive and surface a bounded failure instead.
            quitPoll?.cancel()
            quitPoll = nil
            quitRequestedAt = nil
            flushNote = "Quit timed out waiting for recorder cleanup. Check the run log and retry."
        }
    }

    func flush() {
        flushNote = nil
        guard let directory = activeDataDir else {
            flushNote = "Flush failed: no active recorder directory"
            return
        }
        guard let target = controlAuthority, target.directory == directory,
              target.startEpoch > 0 else {
            flushNote = "Flush failed: recorder identity is unavailable"
            return
        }
        spawnAuxiliary(
            arguments: [
                "flush", "--data-dir", directory.path,
                "--expected-pid", String(target.pid),
                "--expected-start-epoch", String(target.startEpoch),
            ],
            logOwnedOutput: proc?.isRunning == true, failureAction: "Flush")
    }

    func stopExternal() {
        guard proc == nil, let directory = activeDataDir else { return }
        guard let stopping = controlAuthority, stopping.directory == directory,
              stopping.startEpoch > 0 else {
            flushNote = "Stop failed: recorder identity is unavailable"
            return
        }
        stopRequested = true
        stopRequestedForPid = stopping.pid
        stopRequestedForStartEpoch = stopping.startEpoch
        flushNote = nil
        spawnAuxiliary(
            arguments: [
                "stop", "--data-dir", directory.path,
                "--expected-pid", String(stopping.pid),
                "--expected-start-epoch", String(stopping.startEpoch),
            ],
            logOwnedOutput: false, failureAction: "Stop", clearExternalStopOnFailure: true)
    }

    private func spawnAuxiliary(
        arguments: [String], logOwnedOutput: Bool, failureAction: String,
        clearExternalStopOnFailure: Bool = false
    ) {
        let request = ProcessRequest(
            executable: URL(fileURLWithPath: cliPath), arguments: arguments,
            environment: Self.auxiliaryEnvironment(),
            outputSink: logOwnedOutput ? mostRecentRunLogSink : nil)
        do {
            let handle = try ops.spawn(request) { [weak self] handle in
                guard let self else { return }
                self.auxiliary[ObjectIdentifier(handle)] = nil
                defer { self.finishQuitIfReady() }
                self.releaseRunLogSinkIfIdle()
                if handle.terminationStatus != 0 {
                    if clearExternalStopOnFailure { self.clearExternalStopRequest() }
                    self.flushNote = "\(failureAction) failed (rc \(handle.terminationStatus))"
                }
            }
            auxiliary[ObjectIdentifier(handle)] = handle
        } catch {
            if clearExternalStopOnFailure { clearExternalStopRequest() }
            flushNote = "\(failureAction) spawn failed: \(error.localizedDescription)"
        }
    }

    private func clearExternalStopRequest() {
        stopRequested = false
        stopRequestedForPid = nil
        stopRequestedForStartEpoch = nil
    }

    private func handleExit(_ handle: ProcessHandle) {
        guard let owned = proc, owned === handle else { return }
        defer { finishQuitIfReady() }
        let directory = activeDataDir
        let knownGeneration = ownedRecorderGeneration
        let attempt = spawnedAt
        let stoppedByUser = userRequestedStop
        prestartDetail = nil
        setControlAuthority(nil)
        var acceptedStatus: StatusRecord?
        if handle.terminationStatus == 0 {
            state = .stopped
        } else {
            if let directory, let knownGeneration, let attempt,
               knownGeneration.pid == handle.pid {
                acceptedStatus = matchingExitStatus(
                    under: directory, generation: knownGeneration, notBefore: attempt)
            }
            let pidWasPublished = ownedRecorderPidWasPublished
                || currentAttemptPublicationEvidence(handle: handle, directory: directory)
            state = .failed(
                reason: acceptedStatus?.exit_reason ?? "exit code \(handle.terminationStatus)",
                detail: acceptedStatus?.last_error)
            lastFailureWasAppOwned = true
            seminarConfigurationFailure = !pidWasPublished
                && runLogTailContainsInvalidCategoryTag()
        }
        let recoveryRequest: HeartbeatRecoveryRequest? = {
            guard handle.terminationStatus != 0, !stoppedByUser, quitRequestedAt == nil,
                  !heartbeatRecoveryBudgetConsumed, let directory, let knownGeneration,
                  let attempt, knownGeneration.pid == handle.pid,
                  !knownGeneration.command.isEmpty,
                  knownGeneration.startEpoch >= attempt.timeIntervalSince1970,
                  acceptedStatus?.exit_reason == Self.heartbeatStallExitReason
                    || acceptedStatus?.exit_reason == "fatal_error_frame"
            else { return nil }
            heartbeatRecoveryToken &+= 1
            return HeartbeatRecoveryRequest(
                failedGeneration: knownGeneration,
                directory: directory,
                seminarMode: seminarMode,
                token: heartbeatRecoveryToken,
                failureReason: acceptedStatus?.exit_reason
                    ?? "exit code \(handle.terminationStatus)",
                failureDetail: acceptedStatus?.last_error)
        }()
        userRequestedStop = false
        ownedRecorderGeneration = nil
        proc = nil
        runLogFinishing = true
        releaseRunLogSinkIfIdle()
        activeDataDir = nil
        activeDataDirDisplay = nil
        spawnedAt = nil
        if recoveryRequest == nil {
            seminarMode = false
            invalidateHeartbeatRecovery(resetBudget: false)
        }
        refreshDirectoryDisplays(configured: dataDirResolver())
        if let recoveryRequest {
            scheduleHeartbeatRecoveryClassification(recoveryRequest)
        }
    }

    private func matchingExitStatus(
        under directory: URL, generation: RecorderGeneration, notBefore attempt: Date? = nil
    ) -> StatusRecord? {
        guard !generation.command.isEmpty, let status = readStatus(under: directory),
              status.pid == generation.pid,
              status.start_time == generation.startEpoch,
              attempt.map({ status.start_time >= $0.timeIntervalSince1970 }) ?? true
        else { return nil }
        return status
    }

    private func scheduleHeartbeatRecoveryClassification(
        _ request: HeartbeatRecoveryRequest
    ) {
        heartbeatRecoveryRequest = request
        heartbeatRecoveryReady = false
        automaticRecoveryActive = true
        state = .starting
        flushNote = "Capture ended; checking recovery status…"
        heartbeatRecoveryClassification?.cancel()
        heartbeatRecoveryClassification = ops.schedule(
            after: Self.heartbeatRecoveryClassificationDelay
        ) { [weak self] in
            guard let self, self.automaticRecoveryActive,
                  self.heartbeatRecoveryRequest?.token == request.token
            else { return }
            self.heartbeatRecoveryClassification = nil
            let status = self.matchingExitStatus(
                under: request.directory, generation: request.failedGeneration)
            guard status?.exit_reason == Self.heartbeatStallExitReason else {
                self.automaticRecoveryActive = false
                self.heartbeatRecoveryRequest = nil
                self.heartbeatRecoveryReady = false
                self.seminarMode = false
                self.flushNote = nil
                self.state = .failed(
                    reason: status?.exit_reason ?? request.failureReason,
                    detail: status?.last_error ?? request.failureDetail)
                return
            }
            self.heartbeatRecoveryBudgetConsumed = true
            self.heartbeatRecoveryReady = true
            self.startClassifiedHeartbeatRecoveryIfReady()
        }
    }

    private func startClassifiedHeartbeatRecoveryIfReady() {
        guard automaticRecoveryActive, heartbeatRecoveryReady,
              let request = heartbeatRecoveryRequest else { return }
        if hasLiveRecorderPublication(in: request.directory) {
            settleAutomaticRecoveryFailure(
                reason: "automatic-restart-superseded", detail: nil,
                note: "Automatic capture recovery skipped: another recorder is already running")
            activeDataDir = request.directory
            refreshDirectoryDisplays(configured: dataDirResolver())
            refresh()
            return
        }
        guard proc == nil, mostRecentRunLogSink == nil else { return }
        guard cliAvailable else {
            settleAutomaticRecoveryFailure(
                reason: "automatic-restart-cli-unavailable", detail: nil,
                note: "Automatic capture recovery failed: the onoats CLI is unavailable")
            return
        }
        heartbeatRecoveryReady = false
        beginStart(
            directory: request.directory, seminar: request.seminarMode, automatic: true)
    }

    private func confirmAutomaticRecovery(_ generation: RecorderGeneration) {
        guard automaticRecoveryActive, heartbeatRecoveryBudgetConsumed,
              heartbeatRecoveryGeneration == nil else { return }
        heartbeatRecoveryGeneration = generation
        flushNote = "Capture recovered automatically in a new recording"
        let token = heartbeatRecoveryRequest?.token ?? heartbeatRecoveryToken
        heartbeatRecoveryStability?.cancel()
        heartbeatRecoveryStabilityToken &+= 1
        let stabilityToken = heartbeatRecoveryStabilityToken
        heartbeatRecoveryStability = ops.schedule(
            after: Self.heartbeatRecoveryStabilityWindow
        ) { [weak self] in
            guard let self, self.automaticRecoveryActive,
                  self.heartbeatRecoveryRequest?.token == token,
                  self.heartbeatRecoveryStabilityToken == stabilityToken,
                  self.heartbeatRecoveryGeneration == generation,
                  self.ownedRecorderGeneration == generation,
                  self.proc?.isRunning == true
            else { return }
            guard self.hasExactPublication(generation) else {
                self.suspendAutomaticRecoveryStability()
                return
            }
            self.heartbeatRecoveryStability = nil
            self.heartbeatRecoveryRequest = nil
            self.heartbeatRecoveryGeneration = nil
            self.heartbeatRecoveryBudgetConsumed = false
            self.automaticRecoveryActive = false
        }
    }

    private func suspendAutomaticRecoveryStability() {
        guard automaticRecoveryActive, heartbeatRecoveryGeneration != nil else { return }
        heartbeatRecoveryStability?.cancel()
        heartbeatRecoveryStability = nil
        heartbeatRecoveryStabilityToken &+= 1
        heartbeatRecoveryGeneration = nil
        flushNote = "Capture recovery is waiting for recorder authority"
    }

    private func hasExactPublication(_ generation: RecorderGeneration) -> Bool {
        guard let directory = activeDataDir, let handle = proc, handle.isRunning,
              handle.pid == generation.pid, let pid = readPid(under: directory),
              pid.pid == generation.pid, pid.cmdline == generation.command,
              pid.startEpoch == generation.startEpoch
        else { return false }
        return processAlive(pid.pid, storedCmdline: pid.cmdline, startEpoch: pid.startEpoch)
    }

    private func hasLiveRecorderPublication(in directory: URL) -> Bool {
        guard let pid = readPid(under: directory) else { return false }
        return processAlive(pid.pid, storedCmdline: pid.cmdline, startEpoch: pid.startEpoch)
    }

    private func settleAutomaticRecoveryFailure(
        reason: String, detail: String?, note: String
    ) {
        heartbeatRecoveryToken &+= 1
        heartbeatRecoveryClassification?.cancel()
        heartbeatRecoveryClassification = nil
        heartbeatRecoveryStability?.cancel()
        heartbeatRecoveryStability = nil
        heartbeatRecoveryStabilityToken &+= 1
        heartbeatRecoveryRequest = nil
        heartbeatRecoveryGeneration = nil
        heartbeatRecoveryReady = false
        automaticRecoveryActive = false
        flushNote = note
        state = .failed(reason: reason, detail: detail)
    }

    private func invalidateHeartbeatRecovery(resetBudget: Bool) {
        heartbeatRecoveryToken &+= 1
        heartbeatRecoveryClassification?.cancel()
        heartbeatRecoveryClassification = nil
        heartbeatRecoveryStability?.cancel()
        heartbeatRecoveryStability = nil
        heartbeatRecoveryStabilityToken &+= 1
        heartbeatRecoveryRequest = nil
        heartbeatRecoveryGeneration = nil
        heartbeatRecoveryReady = false
        automaticRecoveryActive = false
        if resetBudget { heartbeatRecoveryBudgetConsumed = false }
    }

    private var ownedRecorderPidWasPublished = false

    private func currentAttemptPublicationEvidence(
        handle: ProcessHandle, directory: URL?
    ) -> Bool {
        guard let directory, let attempt = spawnedAt,
              let generation = ownedRecorderGeneration,
              generation.pid == handle.pid, !generation.command.isEmpty,
              let status = readStatus(under: directory)
        else { return false }
        return status.pid == generation.pid
            && status.start_time == generation.startEpoch
            && status.start_time >= attempt.timeIntervalSince1970
            && !status.stt_label.isEmpty
    }

    private func reserveRunLog(startingAt initialEpoch: Int64) throws -> RunLogSink {
        var epoch = initialEpoch
        while true {
            let candidate = logsDirectory.appendingPathComponent(
                "\(Self.runLogPrefix)\(epoch)\(Self.runLogSuffix)")
            if let sink = try ops.reserveRunLogSink(at: candidate) { return sink }
            guard epoch < Int64.max else { throw CocoaError(.fileWriteFileExists) }
            epoch += 1
        }
    }

    private func runLogEpoch(_ url: URL) -> Int64? {
        let name = url.lastPathComponent
        guard name.hasPrefix(Self.runLogPrefix), name.hasSuffix(Self.runLogSuffix) else {
            return nil
        }
        let start = name.index(name.startIndex, offsetBy: Self.runLogPrefix.count)
        let end = name.index(name.endIndex, offsetBy: -Self.runLogSuffix.count)
        return Int64(name[start..<end])
    }

    private func sortedRunLogsNewestFirst() -> [URL] {
        ops.contentsOfDirectory(at: logsDirectory)
            .compactMap { url -> (URL, Int64)? in
                guard ops.isRegularFile(at: url), let epoch = runLogEpoch(url) else {
                    return nil
                }
                return (url, epoch)
            }
            .sorted {
                if $0.1 != $1.1 { return $0.1 > $1.1 }
                return $0.0.lastPathComponent > $1.0.lastPathComponent
            }
            .map(\.0)
    }

    private func pruneRunLogs() {
        let active = mostRecentRunLogURL?.standardizedFileURL
        var remainingHistorical = Self.maxRunLogs - (active == nil ? 0 : 1)
        for url in sortedRunLogsNewestFirst() {
            if url.standardizedFileURL == active { continue }
            if remainingHistorical > 0 {
                remainingHistorical -= 1
            } else {
                try? ops.deleteRegularFile(at: url)
            }
        }
    }

    /// Resolves the one canonical Open Log target without opening it. When this
    /// process has attempted a run, its in-memory path remains authoritative:
    /// deletion falls back to the folder and never silently selects an older
    /// run. A fresh launch may select the newest surviving run log.
    func resolvedOpenLogURL() -> URL {
        if let remembered = mostRecentRunLogURL {
            return ops.isRegularFile(at: remembered) ? remembered : logsDirectory
        }
        if runLogReservationAttempted { return logsDirectory }
        return sortedRunLogsNewestFirst().first ?? logsDirectory
    }

    func openLog() {
        ops.open(resolvedOpenLogURL())
    }

    func showLogsFolder() { ops.open(logsDirectory) }

    private func runLogTailContainsInvalidCategoryTag() -> Bool {
        guard let sink = mostRecentRunLogSink,
              let text = sink.readTail(maxBytes: Self.categoryErrorTailBytes) else {
            return false
        }
        return text.components(separatedBy: .newlines).contains(Self.invalidCategoryErrorTag)
    }

    private func releaseRunLogSinkIfIdle() {
        guard runLogFinishing, auxiliary.isEmpty, let sink = mostRecentRunLogSink else {
            return
        }
        sink.closeOwner()
        mostRecentRunLogSink = nil
        runLogFinishing = false
        startClassifiedHeartbeatRecoveryIfReady()
    }

    func setSTTService(_ service: String) {
        do {
            try ConfigStore.writeValue(section: "stt", key: "service", value: service)
            configWriteFailure = nil
        } catch {
            configWriteFailure = "Could not save the speech-to-text service: \(error)"
        }
        refresh()
    }

    func chooseDataDir() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.directoryURL = nextDataDir
        panel.message = "Choose the onoats data directory (config.toml [storage].data_dir)"
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            try ConfigStore.writeValue(section: "storage", key: "data_dir", value: url.path)
        } catch {
            let alert = NSAlert()
            alert.messageText = "Could not save data directory"
            alert.informativeText = "\(error)"
            alert.runModal()
        }
        refresh()
    }

    func openConfig() { NSWorkspace.shared.open(ConfigStore.configURL) }
    func setMicDevice(_ device: AudioInputDevice) {
        // Show the pick at once; the monitor pins it against stale reads and the
        // next snapshot after the set reports the real default (so a failed set
        // reverts the picker). Without a monitor nothing sets the system default.
        defaultInputID = device.id
        micDevice = device.name
        setPickerOptions(inputDevices)
        audioMonitor?.setDefaultInput(device)
    }
}

@available(*, unavailable)
extension RecorderModel.MainActorRefreshReader: Sendable {}
