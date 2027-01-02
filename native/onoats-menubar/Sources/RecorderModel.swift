// Recorder state for the menu bar. PID identity is the sole liveness
// authority; lifecycle status and UI telemetry only decorate that verdict.
import AppKit
import Combine
import CoreAudio
import Darwin
import Foundation
import SwiftUI

enum RecorderState: Equatable {
    case stopped
    case starting
    case running(ours: Bool)
    case stopping
    case failed(reason: String, detail: String?)

    /// The lifecycle has a recorder (starting, running or stopping), so a user
    /// Start is refused. The menu renders `RecorderModel.displayState`, which
    /// also reads Starting while a Start waits for a mic change.
    var showsRecorder: Bool {
        switch self {
        case .stopped, .failed: return false
        case .starting, .running, .stopping: return true
        }
    }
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

    /// A waiting Start is spent once the state has a recorder, so that
    /// recorder exiting before the Start decides cannot revive the click.
    @Published private(set) var state: RecorderState = .stopped {
        didSet { if state.showsRecorder { retirePendingStart() } }
    }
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
    /// The CLI and the state of the app's own runtime, both from the same read. Every
    /// spawn and every check before it uses this one record.
    @Published private(set) var cli: OnoatsCLI?
    @Published private(set) var runtimeStatus: RuntimeStatus = .notInstalled
    /// The service and model the recorder would use, from the last refresh.
    private(set) var sttSelection: SttSelection?
    /// Whether Deepgram has a key, nil when that is not known.
    @Published private var deepgramKeySaved: Bool?
    @Published private var labelsWaiting = false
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

    let updates = UpdateModel()
    private let ops: SystemOps
    private let hop: MainActorHop
    private let defaults: UserDefaults
    private let dataDirResolver: @Sendable () -> URL
    private let recorderDirectoryResolver: @Sendable () -> RecorderDirectory
    private let appVersion: String
    private let installerEnvironment: [String: String]
    private var forwarded: Set<AnyCancellable> = []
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
    /// A clicked Start, until `advancePendingStart` launches or retires it.
    /// Everything it launches with is fixed at the click.
    private struct PendingStart {
        let token: UInt64
        let directory: URL
        let seminar: Bool
        /// `micChangeWait` after the first wait. A one-shot's callback can
        /// already be queued when it is cancelled, so every callback carries
        /// `token`.
        var deadline: PollHandle?
        var deadlinePassed = false
        var wake: UUID?
    }
    @Published private var pendingStart: PendingStart?
    private var pendingStartToken: UInt64 = 0
    /// True while a Start waits for a mic change.
    var startDeferred: Bool { pendingStart != nil }
    /// How long `start()` waits for a pending mic change before recording anyway.
    var micChangeWait: TimeInterval = 3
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
    /// The recording panel's copy of the warning. While a recorder shows, the
    /// panel offers no Start, so "recording will fail to start" would contradict
    /// the recorder it displays; Settings keeps `micAccessWarning`.
    var panelMicAccessWarning: String? {
        Self.panelMicAccessWarning(micAccessWarning, state: state)
    }
    static func panelMicAccessWarning(_ warning: String?, state: RecorderState) -> String? {
        state.showsRecorder ? nil : warning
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

    var cliPath: String? { cli?.path }
    var cliAvailable: Bool {
        cli.map { ops.isExecutable(at: URL(fileURLWithPath: $0.path)) } ?? false
    }
    /// Why the app itself does not offer Start, beyond the recorder's own state. The app's
    /// own runtime must fit the app and the service; a CLI that the user chose is theirs
    /// to keep up to date. A Start that already waits keeps the last answers until newer
    /// ones are here, so that asking again cannot retire it.
    private func startRefusal(waiting: Bool) -> StartRefusal? {
        if updateRestart != nil { return .updating }
        if installer.isInstalling { return .installing }
        if permissions.isRunning { return .testing }
        return runtimeRefusal(waiting: waiting)
    }

    /// The part of `startRefusal` that lasts until something is installed or downloaded.
    private func runtimeRefusal(waiting: Bool) -> StartRefusal? {
        guard let cli else { return .notInstalled }
        if cli.kind == .managed {
            switch runtimeStatus {
            case .notInstalled: return .notInstalled
            case .outdated: return .outdated
            case .needsAddon(let addon, _): return .needsAddon(addon)
            case .ready: break
            }
        }
        let known = waiting
            ? checks.lastVersion : checks.installedVersion.map { (cli: cli, version: $0) }
        guard let known else { return .checking }
        if known.cli.kind == .managed, known.version != .found(appVersion) {
            return .wrongVersion(known.version)
        }
        if cli.kind == .managed, checks.modelStatus == .missing { return .modelMissing }
        return nil
    }
    var startRefusal: StartRefusal? { startRefusal(waiting: false) }

    /// Diagnostics. The folder's name and markers alone cannot tell that it does not work.
    var runtimeSummary: String {
        if case .wrongVersion = startRefusal, let refusal = startRefusal { return refusal.message }
        return installer.state?.summary ?? "Not read yet"
    }

    /// The install that would let Start work, if that is what it needs. The permissions
    /// test does not hide it: its capturer can take 2 s to end after a Skip.
    var neededInstall: RuntimeInstallRequest.Kind? {
        switch installer.isInstalling ? .installing : runtimeRefusal(waiting: false) {
        case .notInstalled: return .firstInstall
        case .outdated: return .update
        case .needsAddon: return .addon
        case .wrongVersion: return .reinstall
        case .installing, .testing, .updating, .checking, .modelMissing, nil: return nil
        }
    }

    /// Show the setup window with this install, for a choice in Settings. Returns why it
    /// cannot begin, or nil. Set by `SetupModel`.
    var runInstall: (@MainActor (RuntimeInstallRequest, @escaping AddonSink.End) -> String?)?
    /// Forget an install that `runInstall` got and that has not begun or has failed.
    var dropInstall: (@MainActor () -> Void)?

    /// What a pick of `service` in Settings has to install first. A CLI that the user chose
    /// has no add-ons to manage.
    private func addonRequest(for service: String) -> RuntimeInstallRequest? {
        guard cli?.kind == .managed, let installed = runtimeStatus.installed,
              let addon = RuntimeAddon.needed(by: service), !installed.addons.contains(addon)
        else { return nil }
        return RuntimeInstallRequest(kind: .addon, service: service, installed: installed)
    }

    /// What the panel says about a CLI that Start does not depend on.
    var startNotices: [String] {
        var notices: [String] = []
        if let cli, cli.kind == .explicit, cliAvailable {
            switch checks.installedVersion {
            case .found(let version)? where version != appVersion:
                notices.append("The onoats at \(cli.path) is version \(version); this app is \(appVersion).")
            case .unreadable?:
                notices.append("The onoats at \(cli.path) did not report its version. It may be too old for this app.")
            default: break
            }
            if checks.modelStatus == .missing {
                notices.append("The Whisper model is not downloaded. The next recording downloads it before it starts.")
            }
        }
        if deepgramKeyMissing { notices.append("Deepgram has no key. Add one in Settings.") }
        if labelsWaiting {
            notices.append("Speaker labels turn on once their model is downloaded. A recording that starts now has none.")
        }
        return notices
    }

    /// The recorder's own check decides at Start; this only says it early.
    var deepgramKeyMissing: Bool {
        cli != nil && sttSelection?.service == "deepgram" && deepgramKeySaved == false
    }
    var capturerPath: String { Bundle.main.bundlePath + "/Contents/MacOS/onoats-capturer" }
    var dataDir: URL { nextDataDir }
    var logsDirectory: URL {
        URL(fileURLWithPath: NSHomeDirectory() + "/Library/Logs/Onoats", isDirectory: true)
    }

    /// The phase the panel and the menu-bar icon show: `state`, except that a
    /// Start waiting for a mic change already reads as Starting.
    var displayState: RecorderState {
        !state.showsRecorder && startDeferred ? .starting : state
    }

    var isOwnedSession: Bool {
        if case .running(ours: true) = state { return true }
        return proc != nil
    }

    /// Our Start is waiting for something it named (a model download, a permission
    /// prompt), which can take minutes. The panel then offers Cancel (`stop()`).
    var canCancelStart: Bool {
        state == .starting && proc?.isRunning == true && !automaticRecoveryActive
            && prestartDetail != nil
    }

    var canOpenLogForCurrentSurface: Bool {
        if isOwnedSession { return true }
        if case .failed = state { return lastFailureWasAppOwned }
        return false
    }

    private struct RecorderDirectory: Sendable {
        enum Source: Sendable {
            case configured
            case implicitDefault(home: URL)
            case unverified
        }

        let url: URL
        var source: Source = .configured

        var verifiedURL: URL? {
            if case .unverified = source { return nil }
            return url
        }
    }

    nonisolated private static func resolveRecorderDirectory() -> RecorderDirectory {
        let home = URL(fileURLWithPath: NSHomeDirectory(), isDirectory: true)
        let fallback = RecorderRestartLocks.defaultDirectory(in: home)
        let result: ConfigStore.ReadResult
        switch ConfigStore.readConfigText() {
        case .absent: result = .absent
        case .unreadable: result = .malformed
        case .text(let text):
            result = ConfigStore.readValuePresence(path: ["storage", "data_dir"], in: text)
        }
        switch result {
        case .value(let value):
            return RecorderDirectory(url: URL(fileURLWithPath: (value as NSString).expandingTildeInPath))
        case .absent:
            return RecorderDirectory(url: fallback, source: .implicitDefault(home: home))
        case .malformed:
            return RecorderDirectory(url: fallback, source: .unverified)
        }
    }

    /// Builds the device monitor around the model's publish callback; tests pass
    /// one with a fake read/set and `observeSystem: false`.
    typealias AudioMonitorFactory =
        (@escaping @Sendable (AudioDeviceSnapshot) -> Void) -> AudioDeviceMonitor

    init(
        systemOps: SystemOps? = nil,
        userDefaults: UserDefaults = .standard,
        resolveDataDir: (@Sendable () -> URL)? = nil,
        appVersion: String = Bundle.main.infoDictionary?["CFBundleShortVersionString"]
            as? String ?? "",
        startPolling: Bool = true,
        makeAudioMonitor: AudioMonitorFactory? = nil,
        installerEnvironment: [String: String] = ProcessInfo.processInfo.environment
    ) {
        self.installerEnvironment = installerEnvironment
        ops = systemOps ?? NativeSystemOps()
        hop = ops.mainActorHop
        defaults = userDefaults
        self.appVersion = appVersion
        let resolve: @Sendable () -> RecorderDirectory
        if let resolveDataDir {
            resolve = { RecorderDirectory(url: resolveDataDir()) }
        } else {
            resolve = { Self.resolveRecorderDirectory() }
        }
        recorderDirectoryResolver = resolve
        dataDirResolver = { resolve().url }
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
        checks.onSettled = { [weak self] in self?.reconsiderPendingStart() }
        // The views observe the model only.
        checks.objectWillChange
            .merge(with: installer.objectWillChange, permissions.runningWillChange)
            .sink { [weak self] in self?.objectWillChange.send() }
            .store(in: &forwarded)
        updates.objectWillChange
            .sink { [weak self] in self?.objectWillChange.send() }
            .store(in: &forwarded)
        updates.restartRequested = { [weak self] in self?.retryUpdateRestart() }
        refresh()
        if startPolling {
            statusPoll = ops.schedule(every: 1.0) { [weak self] in
                self?.refreshInBackground()
                self?.retryUpdateRestart()
            }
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
        return result.alive
    }

    /// Whether the recorded PID is still the recorder, and the verdict to keep.
    /// Pure of model state so the lifecycle poll can run it off the main actor.
    nonisolated fileprivate static func probeAlive(
        _ pid: Int32, storedCmdline: String, startEpoch: Double,
        prior: IdentityVerdict?, reader: some RefreshReading
    ) -> (alive: Bool, verdict: IdentityVerdict?, unproven: Bool) {
        guard !storedCmdline.isEmpty, startEpoch.isFinite, startEpoch > 0 else {
            return (false, prior, false)
        }
        guard reader.isAlive(pid) else { return (false, nil, false) }
        // A PID may be recycled while a cached fingerprint is still fresh.
        // Revalidate the live command on every lifecycle refresh; the PID file's
        // positive epoch still keys downstream status and telemetry authority.
        let generation = IdentityVerdict(
            pid: pid, cmdline: storedCmdline, startEpoch: startEpoch, alive: true)
        switch reader.command(of: pid) {
        case .command(let live):
            let matches = live == storedCmdline
            return (matches, IdentityVerdict(
                pid: pid, cmdline: storedCmdline, startEpoch: startEpoch, alive: matches), false)
        case .absent:
            return (false, nil, false)
        case .unknown:
            // A stalled probe proves nothing: keep the last proven verdict for
            // this exact generation (so a slow `ps` cannot flip a live recorder
            // to Stopped and invite a second Start). With no prior proof the
            // refresh fails closed.
            if let prior, prior.sameGeneration(as: generation) {
                return (prior.alive, prior, false)
            }
            return (false, prior, true)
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
        func runtime(appVersion: String, service: String) -> RuntimeStatus {
            MainActor.assumeIsolated {
                ops.runtimeStatus(appVersion: appVersion, service: service)
            }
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
        let selection: SttSelection
        let cli: OnoatsCLI?
        let runtime: RuntimeStatus
        let configured: URL
        let directory: URL
        let status: StatusRecordRead
        let pid: RecorderPidRecord?
        var alive: Bool
        var verdict: IdentityVerdict?
        /// A process has the recorded PID, but `ps` did not say what it is. It shows as no
        /// recorder; a delete must not rely on that.
        let unproven: Bool
    }

    /// The blocking half of a refresh: config, runtime, status and PID file reads and
    /// the `ps` identity probe. Takes copies of the model state it needs and touches
    /// none, so it can run on a background queue.
    nonisolated fileprivate static func gatherRefresh(
        resolveDataDir: @Sendable () -> URL, activeDataDir: URL?, prior: IdentityVerdict?,
        explicitCLI: String?, appVersion: String, reader: some RefreshReading
    ) -> RefreshFacts {
        let config = ConfigStore.snapshot()
        let stt = config(["stt", "service"]) ?? "whisper"
        let selection = SttSelection.current(read: config)
        let runtime = reader.runtime(appVersion: appVersion, service: selection.service)
        let cli = OnoatsCLI.resolve(
            explicit: explicitCLI, runtime: runtime, home: NSHomeDirectory())
        let configured = resolveDataDir()
        let directory = activeDataDir ?? configured
        let read = { (url: URL, maxBytes: Int) in reader.read(url, maxBytes: maxBytes) }
        let status = RecorderRecordReader.status(
            under: directory, expectedSchema: statusSchemaVersion, read: read)
        let pid = RecorderRecordReader.pid(under: directory, read: read)
        var verdict = prior
        var alive = false
        var unproven = false
        if let pid {
            (alive, verdict, unproven) = probeAlive(
                pid.pid, storedCmdline: pid.cmdline, startEpoch: pid.startEpoch,
                prior: prior, reader: reader)
        }
        return RefreshFacts(
            sttService: stt, selection: selection, cli: cli, runtime: runtime, configured: configured, directory: directory,
            status: status, pid: pid, alive: alive, verdict: verdict, unproven: unproven)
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
    /// bounds the workers a dead volume can hold. A stuck read keeps its slot
    /// after its generation is obsolete, so four stuck at once stop every
    /// poll until one returns (an accepted bound; see AGENTS.md).
    private var pollGathers: Set<Int> = []
    static let maxPollGathers = 4

    private func invalidateBackgroundRefresh() { refreshGeneration &+= 1 }

    /// The 1 s lifecycle poll: the blocking reads run off the main actor and are
    /// applied on it.
    func refreshInBackground() {
        let generation = refreshGeneration
        guard !pollGathers.contains(generation), pollGathers.count < Self.maxPollGathers
        else { return }
        pollGathers.insert(generation)
        let reader = ops.backgroundReader
        let resolve = dataDirResolver
        let activeDir = activeDataDir
        let prior = identityVerdict
        let explicit = defaults.string(forKey: OnoatsCLI.defaultsKey)
        let appVersion = appVersion
        let hop = hop
        ops.backgroundRunner.submit { [weak self] in
            let facts = Self.gatherRefresh(
                resolveDataDir: resolve, activeDataDir: activeDir, prior: prior,
                explicitCLI: explicit, appVersion: appVersion, reader: reader)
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
            facts.alive = false
            facts.verdict = nil
        }
        applyRefresh(facts)
    }

    func refresh() {
        invalidateBackgroundRefresh()
        applyRefresh(Self.gatherRefresh(
            resolveDataDir: dataDirResolver, activeDataDir: activeDataDir,
            prior: identityVerdict, explicitCLI: defaults.string(forKey: OnoatsCLI.defaultsKey),
            appVersion: appVersion, reader: MainActorRefreshReader(ops: ops)))
    }

    private func applyRefresh(_ facts: RefreshFacts) {
        recorderUnproven = facts.unproven
        // Last, because the installer asks what this refresh found.
        defer {
            installer.noteStatus(facts.runtime)
            permissions.noteRecorder()
        }
        sttService = facts.sttService
        if runtimeStatus != facts.runtime { runtimeStatus = facts.runtime }
        applyCommandLine(facts)
        let configured = facts.configured
        let directory = facts.directory
        refreshDirectoryDisplays(configured: configured)
        let status = adoptStatus(facts.status)
        identityVerdict = facts.verdict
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

    /// Which CLI, service and model the next Start would use, and the checks they need.
    private func applyCommandLine(_ facts: RefreshFacts) {
        let previous = (cli: cli, selection: sttSelection)
        if cli != facts.cli { cli = facts.cli }
        sttSelection = facts.selection
        // The waiting click was made for another service or model.
        if let old = previous.selection, old != facts.selection { retirePendingStart() }
        checks.update(
            cli: cli, selection: facts.selection,
            addonInstalled: cli?.kind == .explicit
                || runtimeStatus.installed?.addons.contains(.whisper) == true)
        if previous.cli != cli || previous.selection?.service != facts.selection.service {
            deepgramKeySaved = nil
            readDeepgramKeyStatus()
        }
    }

    private func readDeepgramKeyStatus() {
        guard cli != nil, sttSelection?.service == "deepgram" else { return }
        sttChoices.refreshKeyStatus()
    }

    /// Settings opened, or an install or a download ended.
    func recheckCommandLine() {
        checks.recheck()
        readDeepgramKeyStatus()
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
    /// which never asked a new recorder to stop, and while the menu shows a
    /// recorder (the panel offers Start only when it shows none).
    private func userStartAllowed(waiting: Bool) -> Bool {
        canSpawnRecorder && startRefusal(waiting: waiting) == nil && !automaticRecoveryActive
            && quitRequestedAt == nil && !state.showsRecorder
    }
    var canStart: Bool { userStartAllowed(waiting: false) && pendingStart == nil }

    func start() {
        guard canStart else { return }
        invalidateHeartbeatRecovery(resetBudget: true)
        pendingStartToken &+= 1
        let directory = dataDirResolver()
        refreshDirectoryDisplays(configured: directory)
        pendingStart = PendingStart(
            token: pendingStartToken, directory: directory, seminar: seminarMode)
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

    /// A check of the CLI answered while a Start waits for the microphone. If the answer
    /// refuses it, the click is spent and the panel says why.
    private func reconsiderPendingStart() {
        if pendingStart != nil, !userStartAllowed(waiting: true) { retirePendingStart() }
    }

    /// The one decision point for a Start: on the click, a wake and the
    /// deadline. It reads no recorder record or process, so it decides from
    /// what the model shows (kept by the 1 s poll): a
    /// recorder the poll adopted meanwhile already retired it (`state`); one
    /// that appeared since the last poll is refused by the CLI's directory
    /// lock. The capturer binds the system default input at launch, so a pick
    /// macOS does not report yet must land first, or the session records the
    /// old device while the picker shows the new one.
    private func advancePendingStart() {
        guard let pending = pendingStart else { return }
        guard userStartAllowed(waiting: true) else {
            retirePendingStart()
            return
        }
        guard let decision = micDecision(deadlinePassed: pending.deadlinePassed) else {
            if pending.deadline == nil {
                let token = pending.token
                pendingStart?.deadline = ops.schedule(after: micChangeWait) { [weak self] in
                    self?.pendingStartDeadlinePassed(token: token)
                }
            }
            armPendingStartWake(token: pending.token)
            return
        }
        retirePendingStart()
        launch(directory: pending.directory, seminar: pending.seminar, decision)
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
        pending.deadline?.cancel()
        if let key = pending.wake { audioMonitor?.cancelWake(key) }
        pendingStart = nil
    }

    /// Ask for a fresh device read (Settings opened); never blocks.
    func refreshAudioDevices() { audioMonitor?.requestRefresh() }

    private func beginStart(directory pinned: URL, seminar: Bool, automatic: Bool) {
        guard canSpawnRecorder, let cliPath else { return }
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
        // `pinned` may predate a poll that read a newer configured directory.
        refreshDirectoryDisplays(configured: nextDataDir)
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

    private typealias PrepareQuit = @MainActor (@escaping @MainActor () -> Void) -> Void

    private struct GuardedQuit {
        let ready: PrepareQuit
        let giveUp: @MainActor () -> Void
    }

    private struct UpdateLockFolders: Equatable {
        let configured: URL
        let active: URL?

        var paths: [URL] { [configured, active].compactMap { $0 } }
        var key: Set<String> { Set(paths.map(\.path)) }
    }

    private var updateLockFolders: UpdateLockFolders {
        UpdateLockFolders(configured: nextDataDir, active: activeDataDir)
    }

    private final class UpdateRestartAttempt {
        let id = UUID()
        let locks = RecorderRestartLocks()
        let folders: UpdateLockFolders
        var acquired = false
        var exitStarted = false
        var timeout: PollHandle?
        var timeoutID = UUID()
        var quit: GuardedQuit?

        init(folders: UpdateLockFolders) { self.folders = folders }
    }

    @Published private var updateRestart: UpdateRestartAttempt?
    @Published private var updateLockBlocker: String?
    // A stalled worker keeps its folder set's slot until its reply arrives.
    static let maxUpdateLockChecks = 4
    private var updateLockChecksInFlight: Set<Set<String>> = []

    var updateRestartBlocker: String? {
        guard updates.mayInstallOnExit else { return nil }
        return recorderUpdateBlocker ?? updateLockBlocker
    }

    private var recorderUpdateBlocker: String? {
        if state.showsRecorder || proc != nil { return "Let the recording finish before updating Onoats." }
        if recorderUnproven != false { return "Onoats couldn’t verify that the recorder is idle." }
        if pendingStart != nil { return "A recording is waiting to start." }
        if automaticRecoveryActive { return "Onoats is recovering the recording." }
        if installer.isInstalling { return "Recorder setup is in progress." }
        if modelDownload.state.isBusy || sttChoices.modelState.isBusy || sttChoices.labelsState.isBusy {
            return "A recorder model is downloading."
        }
        if permissions.isRunning { return "The microphone test is running." }
        if !auxiliary.isEmpty || mostRecentRunLogSink != nil || spawnAdmission.hasPendingSpawns
            || !SessionRegistry.shared.isEmpty || sttChoices.keyState.isBusy {
            return "Onoats is finishing recorder work."
        }
        return nil
    }

    func retryUpdateRestart() {
        guard updates.hasPostponedRelaunch, !isQuitting, !isAwaitingQuit, updateRestart == nil
        else { return }
        _ = reserveUpdateRestart(quit: nil)
    }

    private func reserveUpdateRestart(quit: GuardedQuit?) -> Bool {
        if let attempt = updateRestart {
            if let quit, attempt.quit == nil {
                objectWillChange.send()
                attempt.quit = quit
                armUpdateTimeout(attempt)
                if attempt.acquired { startGuardedQuit(attempt, ready: quit.ready) }
            }
            return true
        }
        let folders = updateLockFolders
        guard updateLockChecksInFlight.count < Self.maxUpdateLockChecks,
              !updateLockChecksInFlight.contains(folders.key)
        else { return false }
        guard recorderUpdateBlocker == nil, spawnAdmission.closeIfIdle() else { return false }
        updateLockBlocker = nil
        let attempt = UpdateRestartAttempt(folders: folders)
        attempt.quit = quit
        updateRestart = attempt
        armUpdateTimeout(attempt)
        checkUpdateLocks(attempt, acquiring: true)
        return true
    }

    private func armUpdateTimeout(_ attempt: UpdateRestartAttempt) {
        attempt.timeout?.cancel()
        let id = UUID()
        attempt.timeoutID = id
        attempt.timeout = ops.schedule(after: 15) { [weak self] in
            guard let self, let attempt = self.updateRestart, attempt.timeoutID == id
            else { return }
            let timedOut = "Quit timed out waiting for the app update. Try quitting again."
            self.declineUpdateRestart(attempt, reason: timedOut)
        }
    }

    private func declineUpdateRestart(_ attempt: UpdateRestartAttempt, reason: String? = nil) {
        guard updateRestart === attempt else { return }
        let giveUp = attempt.quit?.giveUp
        attempt.timeout?.cancel()
        attempt.locks.release()
        updateRestart = nil
        spawnAdmission.reopen()
        updateLockBlocker = reason
        if let giveUp {
            giveUp()
            answerQuit(false)
        }
    }

    private func checkUpdateLocks(_ attempt: UpdateRestartAttempt, acquiring: Bool) {
        let folders = attempt.folders
        let slot = folders.key
        let inserted = updateLockChecksInFlight.insert(slot).inserted
        assert(inserted)
        let id = attempt.id
        let locks = attempt.locks
        let resolve = recorderDirectoryResolver
        let reader = ops.backgroundReader
        let hop = hop
        ops.backgroundRunner.submit { [weak self] in
            let unknownFolder = RecorderRestartLocks.unverifiedFolderMessage
            let configured = resolve()
            let blocker: String?
            if configured.verifiedURL == nil {
                blocker = unknownFolder
            } else if configured.url.path != folders.configured.path {
                blocker = "The recorder folders changed. Try quitting again."
            } else if acquiring, case .implicitDefault(let home) = configured.source,
                      !RecorderRestartLocks.createImplicitDefault(in: home) {
                blocker = "The default recorder folder is unavailable."
            } else {
                let refreshPaths: () -> [URL]? = {
                    guard let url = resolve().verifiedURL else { return nil }
                    return [url, folders.active].compactMap { $0 }
                }
                let paths = folders.paths
                let legacyBlocker = { (directory: URL) in
                    Self.legacyUpdateBlocker(in: directory, reader: reader)
                }
                blocker = acquiring
                    ? locks.acquire(paths, refreshPaths: refreshPaths, legacyBlocker: legacyBlocker)
                    : locks.revalidate(paths, refreshPaths: refreshPaths, legacyBlocker: legacyBlocker)
            }
            let latest = blocker == nil ? resolve().verifiedURL : nil
            let failure = blocker ?? (latest == nil ? unknownFolder : nil)
            let configuredChanged = latest.map { configured.url.path != $0.path } ?? false
            hop.submit { [weak self] in
                guard let self else { return }
                self.updateLockChecksInFlight.remove(slot)
                guard let attempt = self.updateRestart, attempt.id == id else { return }
                let changed = configuredChanged || folders != self.updateLockFolders
                if let reason = failure ?? (changed ? "The recorder folders changed. Try quitting again." : nil) {
                    self.declineUpdateRestart(attempt, reason: reason)
                } else if self.recorderUpdateBlocker != nil {
                    self.declineUpdateRestart(attempt)
                } else if acquiring {
                    attempt.acquired = true
                    if let quit = attempt.quit {
                        self.startGuardedQuit(attempt, ready: quit.ready)
                    } else if self.updates.hasPostponedRelaunch {
                        self.updates.continueRelaunch()
                    } else {
                        self.declineUpdateRestart(attempt)
                    }
                } else {
                    attempt.timeout?.cancel()
                    self.answerQuit(true)
                }
            }
        }
    }

    nonisolated private static func legacyUpdateBlocker(
        in directory: URL, reader: RefreshReader
    ) -> String? {
        let unknown = "Onoats couldn’t verify that the recorder is idle."
        let path = directory.appendingPathComponent(".active/onoats.pid")
        var record = stat()
        let result = lstat(path.path, &record)
        let exists = result == 0
        guard exists ? (record.st_mode & S_IFMT == S_IFREG) : (errno == ENOENT)
        else { return unknown }
        guard let pid = RecorderRecordReader.pid(under: directory, read: reader.read)
        else { return exists ? unknown : nil }
        guard reader.isAlive(pid.pid) else { return nil }
        guard !pid.cmdline.isEmpty, pid.startEpoch.isFinite, pid.startEpoch > 0 else { return unknown }
        let observed = probeAlive(
            pid.pid, storedCmdline: pid.cmdline, startEpoch: pid.startEpoch,
            prior: nil, reader: reader)
        if observed.unproven { return unknown }
        return observed.alive ? "Let the recording finish before updating Onoats." : nil
    }

    private func guardedQuit(
        after ready: @escaping @MainActor (@escaping @MainActor () -> Void) -> Void,
        giveUp: @escaping @MainActor () -> Void
    ) {
        guard !reserveUpdateRestart(quit: GuardedQuit(ready: ready, giveUp: giveUp)) else { return }
        answerQuit(false)
    }

    private func startGuardedQuit(
        _ attempt: UpdateRestartAttempt, ready: PrepareQuit
    ) {
        let id = attempt.id
        ready { [weak self] in
            guard let self, let attempt = self.updateRestart, attempt.id == id, !attempt.exitStarted
            else { return }
            attempt.exitStarted = true
            self.checkUpdateLocks(attempt, acquiring: false)
        }
    }

    var isQuitting: Bool { quitRequestedAt != nil || updateRestart?.quit != nil }
    /// Set once the app may exit, so that the exit itself does not start another Quit.
    private var mayExit = false
    /// macOS waits for this answer (a log-out, Command-Q, AppleScript).
    private var quitReply: (@MainActor (Bool) -> Void)?

    /// macOS asks whether the app may exit. True: now. False: `reply` gets the answer when
    /// the same Quit as in Settings is over.
    func mayTerminate(
        quit: @escaping @MainActor (@escaping @MainActor () -> Void) -> Void = { $0() },
        giveUp: @escaping @MainActor () -> Void = {},
        reply: @escaping @MainActor (Bool) -> Void
    ) -> Bool {
        if mayExit { return true }
        var isAsking = true
        var answer: Bool?
        quitReply = { ok in if isAsking { answer = ok } else { reply(ok) } }
        quitApp(after: quit, giveUp: giveUp)
        isAsking = false
        if answer == false {
            // AppKit must receive a negative reply after .terminateLater returns.
            DispatchQueue.main.async { reply(false) }
        }
        return answer == true
    }

    /// Quit once `ready` calls back. It can wait for a login item, which has no limit of its
    /// own: after 15 s `giveUp` drops the wait, and the app stays.
    func quitApp(
        after ready: @escaping @MainActor (@escaping @MainActor () -> Void) -> Void,
        giveUp: @escaping @MainActor () -> Void
    ) {
        // The wait that is on already ends in the same Quit.
        guard !isAwaitingQuit, !isQuitting else { return }
        if updates.mayInstallOnExit {
            guardedQuit(after: ready, giveUp: giveUp)
            return
        }
        isAwaitingQuit = true
        ready { [weak self] in
            guard let self, self.isAwaitingQuit else { return }
            self.endQuitWait()
            self.quitApp()
        }
        guard isAwaitingQuit else { return }
        quitLimit = ops.schedule(after: 15) { [weak self] in
            guard let self, self.isAwaitingQuit else { return }
            self.endQuitWait()
            giveUp()
            self.flushNote = "Quit timed out waiting for the Open at Login change."
            self.answerQuit(false)
        }
    }
    private var isAwaitingQuit = false
    private var quitLimit: PollHandle?

    private func endQuitWait() {
        isAwaitingQuit = false
        quitLimit?.cancel()
        quitLimit = nil
    }

    private func answerQuit(_ ok: Bool) {
        mayExit = ok
        if let reply = quitReply {
            quitReply = nil
            reply(ok)
        } else if ok {
            if ops.terminateApplication() { return }
            mayExit = false
            let reason = "Close the open dialog, then quit again."
            if let attempt = updateRestart { declineUpdateRestart(attempt) }
            else { spawnAdmission.reopen() }
            flushNote = reason
        }
    }

    func quitApp() {
        guard !isQuitting else { return }
        if updates.mayInstallOnExit {
            guardedQuit(after: { $0() }, giveUp: {})
            return
        }
        quitRequestedAt = ops.now()
        retirePendingStart()
        // Close admission before taking the snapshot. A spawn still in flight
        // ends itself after registering, and Quit waits for it as well.
        spawnAdmission.close()
        for child in SessionRegistry.shared.snapshot() {
            ops.backgroundRunner.submit { child.terminate(grace: 2) }
        }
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
        if proc?.isRunning != true && !auxiliary.values.contains(where: { $0.isRunning })
            && !spawnAdmission.hasPendingSpawns && SessionRegistry.shared.isEmpty
            && !installer.isPublishing {
            quitPoll?.cancel()
            quitPoll = nil
            quitRequestedAt = nil
            if updates.mayInstallOnExit {
                spawnAdmission.reopen()
                guardedQuit(after: { $0() }, giveUp: {})
            } else {
                answerQuit(true)
            }
        } else if ops.now().timeIntervalSince(requested) >= 15 {
            // Killing the supervisor would bypass its capturer-group teardown.
            // Keep the app/handles alive and surface a bounded failure instead.
            quitPoll?.cancel()
            quitPoll = nil
            quitRequestedAt = nil
            spawnAdmission.reopen()
            flushNote = "Quit timed out waiting for recorder cleanup. Check the run log and retry."
            answerQuit(false)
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
        guard let cliPath else {
            if clearExternalStopOnFailure { clearExternalStopRequest() }
            flushNote = "\(failureAction) failed: Onoats is not installed yet"
            return
        }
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
            if let directory, let attempt {
                if let knownGeneration {
                    if knownGeneration.pid == handle.pid {
                        acceptedStatus = matchingExitStatus(
                            under: directory, generation: knownGeneration,
                            notBefore: attempt)
                    }
                } else {
                    // No PID file yet, so no generation. Diagnostic only: recovery
                    // below still needs a generation.
                    acceptedStatus = prestartExitStatus(
                        under: directory, pid: handle.pid, notBefore: attempt)
                }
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

    /// The stopped record of a Start that ended before its recorder published a PID,
    /// matched by the rule `prestartDetail` uses for its running record.
    private func prestartExitStatus(
        under directory: URL, pid: Int32, notBefore attempt: Date
    ) -> StatusRecord? {
        guard let status = readStatus(under: directory),
              status.pid == pid, !status.running,
              status.start_time >= attempt.timeIntervalSince1970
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
        // Settings can have changed since the recording began. The replacement would then stop
        // at once, or wait for a model instead of recording.
        // A version check that a busy Mac held up is no reason: this runtime just recorded.
        if let refusal = startRefusal(waiting: true), refusal != .checking,
           !(refusal == .wrongVersion(.unreadable) && checks.versionTimedOut) {
            settleAutomaticRecoveryFailure(
                reason: "automatic-restart-refused", detail: nil,
                note: "Automatic capture recovery failed: \(refusal.message)")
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

    /// The one gate before every helper process of the app (`SessionProcess`): the
    /// `onoats` commands, the runtime installer and the permissions test.
    let spawnAdmission = AdmissionGate()

    /// The runner of `onoats` subcommands for Settings; tests replace it before the
    /// first read of `sttChoices`.
    var sttCommandRunner: any SttCommandRunning = SessionCommandRunner()

    /// Settings' speech-to-text choices: each pick is written through `ConfigStore`
    /// at once, and the Deepgram key and the diarizer download run `onoats`
    /// subcommands (the key on standard input only).
    private(set) lazy var sttCommands = SttCommands(
        runner: sttCommandRunner, cliPath: { [unowned self] in self.cliPath },
        background: ops.backgroundRunner, hop: ops.mainActorHop, admission: spawnAdmission)

    private(set) lazy var sttChoices: SttChoicesModel = {
        let choices = SttChoicesModel(
            sink: AddonSink(
                next: CommandSink(writer: WriteNowSink(), commands: sttCommands),
                busy: { [weak self] in
                    self?.installer.isInstalling == true ? StartRefusal.installing.message : nil
                },
                drop: { [weak self] in self?.dropInstall?() },
                request: { [weak self] in self?.addonRequest(for: $0) },
                install: { [weak self] request, onEnd in
                    guard let run = self?.runInstall else { return "The setup window is not available." }
                    return run(request, onEnd)
                }),
            commands: sttCommands, background: ops.backgroundRunner, hop: ops.mainActorHop)
        // A saved service shows in the panel's STT row at once.
        choices.onServiceSaved = { [weak self] in self?.refresh() }
        choices.onKeyStatus = { [weak self, weak choices] in
            guard let choices else { return }
            self?.deepgramKeySaved = choices.keyFromEnvironment ? true : choices.keySaved
        }
        choices.onLabelsWaiting = { [weak self] in self?.labelsWaiting = $0 }
        return choices
    }()

    /// `--version` and the model status of the CLI the app runs.
    private(set) lazy var checks: CommandLineChecks = {
        let ops = ops
        return CommandLineChecks { [unowned self] arguments, timeout, completion in
            ops.runCheck(
                arguments, timeout: timeout, through: { self.sttCommands }, completion: completion)
        }
    }()

    /// nil before the first refresh, and while `ps` cannot say what the recorded PID is.
    private var recorderUnproven: Bool?
    /// No recorder of ours or anyone else's, and none about to start: the one condition
    /// for an install and for deleting an old runtime.
    private var isRecorderFree: Bool? {
        guard let recorderUnproven, !recorderUnproven else { return nil }
        return proc == nil && !state.showsRecorder && pendingStart == nil
            && !automaticRecoveryActive && auxiliary.isEmpty && updateRestart == nil
    }

    /// Installs, updates and repairs the app's own runtime.
    private(set) lazy var installer = RuntimeInstaller(
        store: ops.runtimeStore, appVersion: appVersion,
        host: .init(
            isRecorderFree: { [weak self] in self?.isRecorderFree },
            isCommandRunning: { [weak self] in
                self?.spawnAdmission.hasPendingSpawns != false || !SessionRegistry.shared.isEmpty
            },
            runtimeChanged: { [weak self] _ in
                // Inline, so a poll that read the old runtime is dropped.
                self?.refresh()
                self?.recheckCommandLine()
            }),
        admission: spawnAdmission, environment: installerEnvironment, hop: ops.mainActorHop,
        files: ops.runtimeRunner)

    /// Runs the capturer's level-only mode for the permissions step.
    private(set) lazy var permissions = PermissionsModel(
        host: .init(
            isRecorderFree: { [weak self] in self?.isRecorderFree },
            isInstalling: { [weak self] in self?.installer.isInstalling == true },
            capturerPath: { [unowned self] in self.capturerPath },
            schedule: { [unowned self] in self.ops.schedule(after: $0, $1) },
            playSound: { NSSound(named: "Ping")?.play() }),
        admission: spawnAdmission,
        runner: { [weak self] in self?.sttCommandRunner ?? SessionCommandRunner() },
        hop: ops.mainActorHop)

    private(set) lazy var modelDownload = ModelDownload(
        commands: sttCommands, onEnd: { [weak self] in self?.checks.recheck() })

    /// The recorder's control socket is at this place in the recording folder, and macOS
    /// limits the length of a socket's whole path (104 bytes with the final NUL).
    nonisolated static let controlSocketPath = "/.active/onoats-control.sock"
    nonisolated static let maxSocketPathBytes = 104

    /// Why recordings cannot go in this folder, or nil.
    nonisolated static func dataDirProblem(_ url: URL, store: RuntimeStore = .standard) -> String? {
        if store.holds(url) {
            return "Onoats keeps its recorder in this one and deletes files there when it updates."
        }
        let files = FileManager.default
        if files.fileExists(atPath: url.path), !files.isWritableFile(atPath: url.path) {
            return "Onoats cannot write in this one. It, or the disk it is on, is read-only."
        }
        let spare = maxSocketPathBytes - 1 - (url.path + controlSocketPath).utf8.count
        guard spare < 0 else { return nil }
        return "The path of this one is \(-spare) characters too long for the recorder. "
            + "Choose a folder with a shorter name or fewer folders above it."
    }

    static func askForDataDir(startingAt directory: URL) -> URL? {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.directoryURL = directory
        panel.message = "Choose the onoats data directory (config.toml [storage].data_dir)"
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return nil }
        if let problem = dataDirProblem(url) {
            let alert = NSAlert()
            alert.messageText = "Choose another folder"
            alert.informativeText = problem
            alert.runModal()
            return nil
        }
        return url
    }

    func chooseDataDir() {
        guard let url = Self.askForDataDir(startingAt: nextDataDir) else { return }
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
