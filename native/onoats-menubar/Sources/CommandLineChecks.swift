// What the app asks the `onoats` it runs before it offers Start: `--version`, and
// `model status` when the recorder would use Whisper. The checks run off the main actor;
// the recorder model reads only the results. Each result belongs to what it was asked
// about, so a poll that finds another CLI, service or model asks again.
import Foundation

/// What decides which speech-to-text model the recorder loads.
struct SttSelection: Equatable, Sendable {
    /// `STT_SERVICE`, else `[stt].service`, else `whisper`.
    var service: String
    /// The configured model name. Read for Whisper only, and empty when none is set.
    var model = ""
    var configPath = ""

    static func current(
        read: ([String]) -> String?,
        configPath: String = ConfigStore.configURL.path,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> SttSelection {
        let service = SttCommands.effectiveService(
            file: read(["stt", "service"]), environment: environment)
        var model = ""
        if service == "whisper" {
            model = (environment["STT_MODEL"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if model.isEmpty { model = SttLanguages.fileModel(service: service, read: read) }
        }
        return SttSelection(service: service, model: model, configPath: configPath)
    }
}

enum InstalledVersion: Equatable {
    case found(String)
    /// The command failed, took too long or printed something else. A CLI before 1.9.0
    /// has no `--version`.
    case unreadable
}

enum WhisperModelStatus: Equatable {
    case downloaded, missing
    /// Nothing that can be relied on; it never stops a Start.
    case unknown

    /// `onoats model status --json`: one line on standard output.
    static func parse(_ result: SessionResult) -> WhisperModelStatus {
        guard result.status == 0, !result.timedOut, !result.standardOutputTruncated,
            result.standardOutput.last == 0x0A,
            !result.standardOutput.dropLast().contains(0x0A),
            let object = try? JSONSerialization.jsonObject(with: result.standardOutput)
                as? [String: Any],
            (object["schema"] as? Int) == 1, (object["service"] as? String) == "whisper",
            object["repo_id"] is String, let cached = object["cached"] as? Bool
        else { return .unknown }
        return cached ? .downloaded : .missing
    }
}

/// One question to the CLI: its last answer, what that answer was about, and the ask that
/// is running. Only the latest ask may answer.
private struct KeyedCheck<Key: Equatable, Value: Equatable> {
    private(set) var settled: (key: Key, value: Value)?
    private var running: (key: Key, token: Int)?
    private var lastToken = 0
    var isRunning: Bool { running != nil }

    func value(for key: Key) -> Value? { settled?.key == key ? settled?.value : nil }

    /// The token of a new ask, or nil when `key` is answered or being asked. `again` asks
    /// anyway; the last answer stays until the new one is here.
    mutating func begin(_ key: Key, again: Bool) -> Int? {
        guard again || (settled?.key != key && running?.key != key) else {
            // An ask about another key must not replace the answer that counts now.
            if running?.key != key { running = nil }
            return nil
        }
        lastToken += 1
        running = (key, lastToken)
        return lastToken
    }

    /// Whether this ask was still the latest. nil: it has no answer, so the next poll asks.
    mutating func end(_ token: Int, _ value: Value?) -> Bool {
        guard let ask = running, ask.token == token else { return false }
        running = nil
        if let value { settled = (ask.key, value) }
        return value != nil
    }

    mutating func discard() { (settled, running) = (nil, nil) }
}

@MainActor
final class CommandLineChecks: ObservableObject {
    /// The first release with `onoats model`. The pre-tag test runs an app and a wheel
    /// that still say 1.8.0, so only its build asks a 1.8.0.
    #if DEBUG_INSTALLER
    nonisolated static let modelCommandVersion = "1.8.0"
    #else
    nonisolated static let modelCommandVersion = "1.9.0"
    #endif

    /// Runs one command; the completion may come before it returns.
    typealias Runner = @MainActor (_ arguments: [String], _ timeout: TimeInterval, @escaping SttCommands.Completion) -> Void

    private struct ModelKey: Equatable {
        let cli: OnoatsCLI
        let selection: SttSelection
    }

    @Published private var version = KeyedCheck<OnoatsCLI, InstalledVersion>()
    @Published private var model = KeyedCheck<ModelKey, WhisperModelStatus>()
    private var cli: OnoatsCLI?
    private var selection: SttSelection?
    private var addonInstalled = false
    /// After a version check that ran out of time or did not start: how many polls until the
    /// next try, and the wait after that one. A command that finished is asked only once.
    private var retryIn: Int?
    private var retryWait = CommandLineChecks.firstRetryWait
    nonisolated static let firstRetryWait = 10
    nonisolated static let maxRetryWait = 300
    private let run: Runner
    private let timeout: TimeInterval
    /// Called after an answer, so a waiting Start is decided again.
    var onSettled: (@MainActor () -> Void)?

    init(timeout: TimeInterval = RuntimeInstaller.versionProbeTimeout, run: @escaping Runner) {
        self.timeout = timeout
        self.run = run
    }

    // MARK: Answers

    /// The version of the CLI the app runs now, nil until it is known.
    var installedVersion: InstalledVersion? { cli.flatMap { version.value(for: $0) } }

    /// The last version check got no answer in time, which says little about the CLI.
    var versionTimedOut: Bool { retryIn != nil }

    /// The last answer, also when it was about another CLI: a Start that is already
    /// waiting keeps it until the new one is here.
    var lastVersion: (cli: OnoatsCLI, version: InstalledVersion)? {
        version.settled.map { ($0.key, $0.value) }
    }

    /// nil when it does not apply or is not known yet.
    var modelStatus: WhisperModelStatus? { modelKey.flatMap { model.value(for: $0) } }

    /// The app may ask for the model, so it can also offer the download.
    var modelApplies: Bool { modelKey != nil }

    private var modelKey: ModelKey? {
        guard let cli, let selection, selection.service == "whisper", addonInstalled,
            case .found(let found)? = installedVersion,
            RuntimeVersion.isAtLeast(Self.modelCommandVersion, found)
        else { return nil }
        return ModelKey(cli: cli, selection: selection)
    }

    // MARK: Asking

    /// What the latest poll found. Asks only about what has no answer yet.
    /// `addonInstalled`: the CLI can run Whisper, as far as the app knows.
    func update(cli: OnoatsCLI?, selection: SttSelection, addonInstalled: Bool) {
        self.cli = cli
        self.selection = selection
        self.addonInstalled = addonInstalled
        let waiting = retryIn
        ask(again: false)
        guard let left = waiting, retryIn == left, !version.isRunning else { return }
        // A retry stays due until it has an answer: Quit or another CLI can end it without one.
        if left > 1 { retryIn = left - 1 } else { askVersion(again: true) }
    }

    /// Ask again although nothing the app knows of changed: Settings opened, an install or
    /// a download ended. The old answers count until the new ones are here.
    func recheck() { ask(again: true) }

    private func ask(again: Bool) {
        askVersion(again: again)
        askModel(again: again)
    }

    private func askVersion(again: Bool) {
        guard let cli, let token = version.begin(cli, again: again) else { return }
        if !again { retryWait = Self.firstRetryWait }
        run(["--version"], timeout) { [weak self] result in
            let answer = Self.answer(result) {
                RuntimeVersion.parse($0).map(InstalledVersion.found) ?? .unreadable
            }
            guard let self, self.version.end(token, answer) else { return }
            self.noteRetry(result)
            self.askModel(again: false)
            self.onSettled?()
        }
    }

    /// A busy Mac can need longer than the limit for the first start of a healthy runtime.
    private func noteRetry(_ result: Result<SessionResult, Error>) {
        if case .success(let ended) = result, !ended.timedOut {
            (retryIn, retryWait) = (nil, Self.firstRetryWait)
        } else {
            retryIn = retryWait
            retryWait = min(retryWait * 2, Self.maxRetryWait)
        }
    }

    private func askModel(again: Bool) {
        guard let key = modelKey else {
            if model.settled != nil { model.discard() }
            return
        }
        if let settled = model.settled, settled.key != key { model.discard() }
        guard let token = model.begin(key, again: again) else { return }
        run(["model", "status", "--json"], timeout) { [weak self] result in
            let answer = Self.answer(result, WhisperModelStatus.parse)
            guard let self, self.model.end(token, answer) else { return }
            self.onSettled?()
        }
    }

    /// nil when Quit refused or ended the command, which says nothing about the CLI.
    private static func answer<Value>(
        _ result: Result<SessionResult, Error>, _ parse: (SessionResult) -> Value
    ) -> Value? {
        switch result {
        case .success(let ended): return parse(ended)
        case .failure(let error) where error is SttAppQuitting: return nil
        case .failure:
            return parse(SessionResult(
                status: 127, outputTail: Data(), outputTruncated: false, wasSignaled: false,
                timedOut: false))
        }
    }
}

// MARK: Why Start is off

/// What the app itself refuses a Start for, before the recorder runs. An `onoats` that
/// the user chose is only refused while its version is not read yet.
enum StartRefusal: Equatable {
    case updating
    case installing
    /// The permissions step has the microphone.
    case testing
    case notInstalled
    case outdated
    case needsAddon(RuntimeAddon)
    case checking
    case wrongVersion(InstalledVersion)
    case modelMissing

    var message: String {
        switch self {
        case .updating: return "An Onoats app update is waiting for the app to quit."
        case .installing: return "Onoats is being installed."
        case .testing: return "Onoats is testing the microphone."
        case .notInstalled: return "Onoats is not set up yet."
        case .outdated: return "The app was updated. Update its runtime to record."
        case .needsAddon(.whisper): return "Local Whisper is not installed yet."
        case .checking: return "Checking the installation…"
        case .wrongVersion(.found(let version)):
            return "The app's runtime is version \(version), which does not fit this app. Reinstall it."
        case .wrongVersion(.unreadable): return "The app's runtime does not start. Reinstall it."
        case .modelMissing: return "Download the model first."
        }
    }
}

// MARK: Model download

/// `onoats model download`, with Cancel. The next download starts over.
@MainActor
final class ModelDownload: ObservableObject {
    @Published private(set) var state: CommitState = .idle
    @Published private(set) var startedAt: Date?
    private let commands: SttCommands
    private let now: () -> Date
    /// The model on disk may have changed.
    private let onEnd: @MainActor () -> Void
    private var cancelFlag: CancelFlag?

    init(
        commands: SttCommands, now: @escaping () -> Date = Date.init,
        onEnd: @escaping @MainActor () -> Void
    ) {
        self.commands = commands
        self.now = now
        self.onEnd = onEnd
    }

    func start() {
        guard !state.isBusy else { return }
        let flag = CancelFlag()
        cancelFlag = flag
        state = .saving
        startedAt = now()
        commands.run(["model", "download"], timeout: nil, onStart: { flag.attach($0) }) {
            [weak self] result in
            guard let self else { return }
            self.cancelFlag = nil
            self.startedAt = nil
            switch result {
            case .success(let ended) where ended.status == 0: self.state = .saved
            case _ where flag.isCancelled: self.state = .failed("Download cancelled.")
            case .success(let ended): self.state = SttCommands.failure(ended, secret: nil)
            case .failure(let error): self.state = .failed(SttCommands.spawnFailure(error))
            }
            self.onEnd()
        }
    }

    func cancel() { cancelFlag?.cancel() }
}
