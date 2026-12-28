// The speech-to-text choices' logic, without views: one typed choice goes to a
// commit sink, which returns a state. Settings uses "write now" (the pick goes to
// `config.toml` through `ConfigStore` at once) plus "command" (the Deepgram key and
// the diarizer download run `onoats` subcommands); first run uses "hold" (the pick
// stays in memory until the config-writes step). `SttChoicesModel` is the state the
// views show.
//
// Secrets: the Deepgram key lives in `SecretText`, whose text never appears in a
// description, and reaches the CLI on standard input only. It is not stored in the
// app's defaults, not written to a log or to the run log, and not put in an
// argument or the environment. Anything the CLI prints is scrubbed of the key
// before the app shows it.
import Foundation

/// A secret that cannot be printed by accident.
struct SecretText: Equatable, CustomStringConvertible, CustomDebugStringConvertible, @unchecked Sendable {
    private let text: String
    init(_ text: String) { self.text = text }
    var isEmpty: Bool { text.isEmpty }
    func reveal() -> String { text }
    var description: String { "<secret>" }
    var debugDescription: String { "<secret>" }
}

/// One user choice. Each case maps to its own keys, and no case writes another's.
enum SttChoice: Equatable {
    case service(String)
    /// `[stt].ws_host` and `[stt].ws_port`.
    case webSocketModel(host: String, port: Int)
    /// `[stt].language`.
    case language(String)
    /// `[stt].diarization`, after the model is on disk.
    case speakerLabels(Bool)
    /// Only the model: something else than this pick turned the labels on.
    case speakerLabelModel
    /// `DEEPGRAM_API_KEY` in `secrets.env`, through `onoats deepgram-key set`.
    case deepgramKey(SecretText, skipCheck: Bool)
    case deepgramKeyRemoval

    var kind: String {
        switch self {
        case .service: return "service"
        case .webSocketModel: return "websocket-model"
        case .language: return "language"
        case .speakerLabels, .speakerLabelModel: return "speaker-labels"
        case .deepgramKey, .deepgramKeyRemoval: return "deepgram-key"
        }
    }
}

enum CommitState: Equatable {
    case idle
    case saving
    case saved
    /// Kept in memory for the config-writes step (first run).
    case held
    /// The key was written without being checked with Deepgram.
    case savedNotChecked
    /// Deepgram answered 401.
    case rejected(String)
    /// The key could not be checked; `set --skip-check` is offered.
    case notChecked(String)
    case failed(String)
    /// The installed `onoats` does not have the command (exit 2).
    case cliTooOld

    var isBusy: Bool { self == .saving }
}

/// The commit sink: one choice in, a state out. `completion` may be called more
/// than once (saving, then the final state) and always on the main actor.
@MainActor
protocol SttCommitSink: AnyObject {
    @discardableResult
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle?
}

/// What a long commit (the diarizer download) offers: Cancel.
final class SttCommitHandle: @unchecked Sendable {
    let cancel: @Sendable () -> Void
    init(cancel: @escaping @Sendable () -> Void) { self.cancel = cancel }
}

// MARK: Write now

/// Settings: the pick goes through `ConfigStore` at once.
@MainActor
final class WriteNowSink: SttCommitSink {
    /// Every edit of one choice, committed together.
    typealias Writer = (_ edits: [ConfigEdit]) throws -> Void
    private let write: Writer

    init(write: @escaping Writer = { try ConfigStore.writeValues($0) }) {
        self.write = write
    }

    @discardableResult
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle? {
        completion(.saving)
        do {
            switch choice {
            case .service(let value):
                try write([ConfigEdit(section: "stt", key: "service", value: value)])
            case .webSocketModel(let host, let port):
                // One commit: a host without its port would point at another model.
                try write([
                    ConfigEdit(section: "stt", key: "ws_host", value: host),
                    ConfigEdit(section: "stt", key: "ws_port", value: String(port)),
                ])
            case .language(let value):
                try write([ConfigEdit(section: "stt", key: "language", value: value)])
            case .speakerLabels(let on):
                try write([ConfigEdit(section: "stt", key: "diarization", value: on ? "true" : "false")])
            case .deepgramKey, .deepgramKeyRemoval:
                completion(.failed("The key is saved by the command sink"))
                return nil
            case .speakerLabelModel:
                break
            }
            completion(.saved)
        } catch {
            completion(.failed("Could not save: \(error)"))
        }
        return nil
    }
}

// MARK: Hold

/// First run: nothing is written until the config-writes step reads `held`.
@MainActor
final class HoldSink: SttCommitSink {
    /// The latest choice of each kind, in the order first made.
    private(set) var held: [SttChoice] = []

    @discardableResult
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle? {
        if let index = held.firstIndex(where: { $0.kind == choice.kind }) {
            held[index] = choice
        } else {
            held.append(choice)
        }
        completion(.held)
        return nil
    }

    func discard() { held.removeAll() }
}

// MARK: Commands

/// A started command the sink can wait for and cancel.
protocol SttRunningCommand: AnyObject, Sendable {
    func wait() -> SessionResult
    func cancel()
}

protocol SttCommandRunning: Sendable {
    func start(_ spec: SessionSpec) throws -> any SttRunningCommand
}

/// Production: every command goes through the one process runner and its registry.
struct SessionCommandRunner: SttCommandRunning {
    private final class Running: SttRunningCommand, @unchecked Sendable {
        let child: SessionChild
        init(_ child: SessionChild) { self.child = child }
        func wait() -> SessionResult { child.wait() }
        /// Never blocks the caller: `terminate` waits for the group to go.
        func cancel() {
            let child = child
            DispatchQueue.global(qos: .userInitiated).async { child.terminate(grace: 2) }
        }
    }

    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        Running(try SessionProcess.start(spec))
    }
}

/// One command behind the app's admission gate, from the spawn to the reap. It
/// blocks, so call it off the main actor.
enum AdmittedCommand {
    static func run(
        _ spec: SessionSpec, runner: any SttCommandRunning, admission: AdmissionGate,
        generation: Int, timeout: TimeInterval?,
        onStart: (@Sendable (SttRunningCommand) -> Void)? = nil
    ) -> Result<SessionResult, Error> {
        // The admission remains pending until start publishes the child in
        // the registry or fails. Quit checks pending spawns before the registry.
        guard admission.beginSpawn(generation) else { return .failure(SttAppQuitting()) }
        let command: any SttRunningCommand
        do { command = try runner.start(spec) } catch {
            admission.finishSpawn(generation)
            return .failure(error)
        }
        if admission.finishSpawn(generation) { command.cancel() }
        onStart?(command)
        var timer: DispatchWorkItem?
        let limit = TimeoutFlag()
        if let timeout {
            let item = DispatchWorkItem {
                limit.fire()
                command.cancel()
            }
            timer = item
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: item)
        }
        var ended = command.wait()
        timer?.cancel()
        // `cancel` only signals the group, so the result says "signaled"; the
        // flag is what lets `failure` say the command took too long. A command
        // that ended by itself, even a failing one, is not a timeout.
        if limit.fired && ended.wasSignaled { ended.timedOut = true }
        // Quit ended it, so its result says nothing about the command, also when Quit gave
        // up later and the app goes on.
        if ended.wasSignaled, !ended.timedOut, admission.openGeneration != generation {
            return .failure(SttAppQuitting())
        }
        return .success(ended)
    }
}

/// How the app runs `onoats` subcommands for Settings.
@MainActor
final class SttCommands {
    typealias Completion = @Sendable @MainActor (Result<SessionResult, Error>) -> Void
    static let keyCommandTimeout: TimeInterval = 45
    static let statusTimeout: TimeInterval = 20
    /// Exit codes of `onoats deepgram-key set`.
    static let exitRejected: Int32 = 3
    static let exitNotChecked: Int32 = 4
    static let exitUsage: Int32 = 2
    /// HTTP_PROXY also matters for the HTTPS-only key check: urllib sees it
    /// when deciding whether to skip the macOS system proxy settings.
    static let proxyNames = [
        "http_proxy", "HTTP_PROXY",
        "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY",
        "wss_proxy", "WSS_PROXY", "socks_proxy", "SOCKS_PROXY",
    ]
    private static let cacheNames = ["HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME"]

    private let runner: any SttCommandRunning
    private let cliPath: @MainActor () -> String?
    private let home: String
    private let source: [String: String]
    private let background: BackgroundRunner
    private let hop: MainActorHop
    private let admission: AdmissionGate

    init(
        runner: any SttCommandRunning = SessionCommandRunner(),
        cliPath: @escaping @MainActor () -> String?,
        home: String = NSHomeDirectory(),
        environment: [String: String] = ProcessInfo.processInfo.environment,
        background: BackgroundRunner = .concurrent,
        hop: MainActorHop = .mainQueue,
        admission: AdmissionGate = AdmissionGate()
    ) {
        self.admission = admission
        self.runner = runner
        self.cliPath = cliPath
        self.home = home
        self.source = environment
        self.background = background
        self.hop = hop
    }

    /// The service the recorder will use (`OnoatsConfig.stt_service`): `STT_SERVICE`
    /// outranks the file, and neither means Whisper.
    nonisolated static func effectiveService(
        file: String?, environment: [String: String]
    ) -> String {
        for value in [environment["STT_SERVICE"], file] {
            let name = (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if !name.isEmpty { return name }
        }
        return "whisper"
    }

    /// Keep the key helper's environment small. Only the model commands need
    /// the Hugging Face cache variables, so a download lands where the recorder looks,
    /// and the Xet override. `model` also gets what chooses the recorder's model.
    private func environment(for command: String?) -> [String: String] {
        var env = [
            "HOME": source["HOME"] ?? home,
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
        ]
        for name in Self.proxyNames {
            if let value = source[name], !value.contains("\0") { env[name] = value }
        }
        if command == "diarizer" || command == "model" {
            for name in Self.cacheNames {
                if let value = source[name], !value.contains("\0") {
                    // Model helpers run from HOME, while the recorder inherits
                    // the app's working directory.
                    if value.hasPrefix("/") || value.hasPrefix("~") || value.hasPrefix("$") {
                        env[name] = value
                    } else {
                        env[name] = URL(fileURLWithPath: value, isDirectory: true).path
                    }
                }
            }
            // The spike found hf_xet rejects a custom root certificate and
            // stalls; huggingface_hub's own hosts work (plan, requirement 6).
            env["HF_HUB_DISABLE_XET"] = "1"
        }
        if command == "model" {
            for (name, value) in source where !value.contains("\0")
                && (name == "STT_SERVICE" || name == "STT_MODEL" || name.hasPrefix("ONOATS_")) {
                env[name] = value
            }
        }
        if command != "diarizer" {
            env["XDG_CONFIG_HOME"] = ConfigStore.configBase(environment: source, home: home).path
        }
        return env
    }

    /// nil when the app has no `onoats` to run.
    func spec(
        _ arguments: [String], input: Data? = nil, output: SessionOutput = .merged
    ) -> SessionSpec? {
        guard let path = cliPath() else { return nil }
        return SessionSpec(
            executable: URL(fileURLWithPath: path), arguments: arguments,
            environment: environment(for: arguments.first),
            workingDirectory: URL(fileURLWithPath: home),
            standardInput: input, inheritedDescriptors: [], maxOutputBytes: 4096, output: output)
    }

    /// Run one command off the main actor and hand its result to the main actor.
    /// `onStart` receives a Cancel for the running command.
    @discardableResult
    func run(
        _ arguments: [String], input: Data? = nil, output: SessionOutput = .merged,
        timeout: TimeInterval?,
        onStart: (@Sendable (SttRunningCommand) -> Void)? = nil,
        completion: @escaping Completion
    ) -> Bool {
        guard let generation = admission.openGeneration else {
            completion(.failure(SttAppQuitting()))
            return false
        }
        guard let spec = spec(arguments, input: input, output: output) else {
            completion(.failure(SttNoCommandLine()))
            return false
        }
        let runner = runner
        let hop = hop
        let admission = admission
        background.submit {
            let result = AdmittedCommand.run(
                spec, runner: runner, admission: admission, generation: generation,
                timeout: timeout, onStart: onStart)
            hop.submit { completion(result) }
        }
        return true
    }

    // MARK: Deepgram key

    /// The key never leaves `input`: standard input is `<key>\n`.
    func setDeepgramKey(
        _ key: SecretText, skipCheck: Bool,
        completion: @escaping @MainActor (CommitState) -> Void
    ) {
        let secret = key.reveal()
        let input = Data((secret + "\n").utf8)
        let arguments = ["deepgram-key", "set"] + (skipCheck ? ["--skip-check"] : [])
        run(arguments, input: input, timeout: Self.keyCommandTimeout) { result in
            completion(Self.keyState(result, secret: secret, skipCheck: skipCheck))
        }
    }

    func removeDeepgramKey(completion: @escaping @MainActor (CommitState) -> Void) {
        run(["deepgram-key", "remove"], timeout: Self.statusTimeout) { result in
            switch result {
            case .failure(let error):
                completion(.failed(Self.spawnFailure(error)))
            case .success(let r):
                completion(r.status == 0 ? .saved : Self.failure(r, secret: nil))
            }
        }
    }

    /// `saved` / `none`, or nil when it could not be read.
    func deepgramKeyIsSaved(completion: @escaping @MainActor (Bool?, Bool) -> Void) {
        let executable = cliPath()
        run(["deepgram-key", "status"], timeout: Self.statusTimeout) { [weak self] result in
            guard self?.cliPath() == executable else { return }
            guard case .success(let r) = result else { return completion(nil, false) }
            if r.status == Self.exitUsage { return completion(nil, true) }
            let text = Self.lastLine(r.outputTail)
            completion(r.status == 0 ? (text == "saved" ? true : text == "none" ? false : nil) : nil, false)
        }
    }

    static func keyState(
        _ result: Result<SessionResult, Error>, secret: String, skipCheck: Bool
    ) -> CommitState {
        switch result {
        case .failure(let error):
            return .failed(spawnFailure(error))
        case .success(let r):
            switch r.status {
            case 0: return skipCheck ? .savedNotChecked : .saved
            case exitRejected:
                return .rejected("Deepgram refused this key. Check it and try again.")
            case exitNotChecked:
                return .notChecked(
                    "The key could not be checked with Deepgram. "
                        + (oneLine(r, secret: secret).map { "\($0) " } ?? "")
                        + "You can save it without a check.")
            case exitUsage: return .cliTooOld
            default: return failure(r, secret: secret)
            }
        }
    }

    static func failure(_ r: SessionResult, secret: String?) -> CommitState {
        if r.timedOut { return .failed("The command took too long and was stopped.") }
        if r.status == exitUsage { return .cliTooOld }
        return .failed(oneLine(r, secret: secret) ?? "The command failed (exit \(r.status)).")
    }

    static func spawnFailure(_ error: Error) -> String {
        if error is SttAppQuitting { return "The app is quitting." }
        if error is SttNoCommandLine { return "Onoats is not installed yet." }
        return "Could not run onoats: \(error)"
    }

    /// The first printable line of the command's output with `secret` removed and
    /// control characters dropped, or nil. Anything the CLI prints is data.
    static func oneLine(_ r: SessionResult, secret: String?) -> String? {
        var text = String(decoding: r.outputTail, as: UTF8.self)
        if let secret, !secret.isEmpty {
            text = text.replacingOccurrences(of: secret, with: "[hidden]")
            let trimmed = secret.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { text = text.replacingOccurrences(of: trimmed, with: "[hidden]") }
        }
        let line = text.split(whereSeparator: \.isNewline).first.map(String.init) ?? ""
        let clean = String(line.unicodeScalars.filter { $0.value >= 32 && $0.value != 127 })
            .trimmingCharacters(in: .whitespaces)
        if clean.isEmpty { return nil }
        return String(clean.prefix(160))
    }

    // MARK: Diarizer

    /// `onoats diarizer status --json`: the model is on disk and the package that
    /// runs it is installed, nil if unreadable.
    func diarizerStatus(
        completion: @escaping @MainActor (DiarizerStatus?, _ cliTooOld: Bool) -> Void
    ) {
        run(["diarizer", "status", "--json"], timeout: Self.statusTimeout) { result in
            guard case .success(let r) = result else { return completion(nil, false) }
            if r.status == Self.exitUsage { return completion(nil, true) }
            completion(r.status == 0 ? Self.parseDiarizerStatus(r.outputTail) : nil, false)
        }
    }

    /// `{"schema":1,"repo_id":"…","cached":true,"extra_installed":true}` on one line.
    /// `extra_installed` is additive: an older CLI omits it, which reads as unknown.
    static func parseDiarizerStatus(_ data: Data) -> DiarizerStatus? {
        guard
            let object = try? JSONSerialization.jsonObject(with: Data(lastLine(data).utf8))
                as? [String: Any],
            (object["schema"] as? Int) == 1, let cached = object["cached"] as? Bool
        else { return nil }
        return DiarizerStatus(cached: cached, extraInstalled: object["extra_installed"] as? Bool)
    }

    /// The last non-empty line of a command's output. Standard output and error
    /// share one pipe, so a warning printed ahead of the answer (a log line from an
    /// import, say) must not hide it.
    static func lastLine(_ data: Data) -> String {
        String(decoding: data, as: UTF8.self)
            .split(whereSeparator: \.isNewline)
            .last.map { $0.trimmingCharacters(in: .whitespaces) } ?? ""
    }
}

// MARK: Command sink

/// Settings: the Deepgram key and the diarizer switch run commands; every other
/// choice goes to the writer.
@MainActor
final class CommandSink: SttCommitSink {
    private let writer: any SttCommitSink
    private let commands: SttCommands

    init(writer: any SttCommitSink, commands: SttCommands) {
        self.writer = writer
        self.commands = commands
    }

    @discardableResult
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle? {
        switch choice {
        case .deepgramKey(let key, let skipCheck):
            completion(.saving)
            commands.setDeepgramKey(key, skipCheck: skipCheck, completion: completion)
            return nil
        case .deepgramKeyRemoval:
            completion(.saving)
            commands.removeDeepgramKey(completion: completion)
            return nil
        case .speakerLabels(true):
            return enableSpeakerLabels(.speakerLabels(true), completion: completion)
        case .speakerLabelModel:
            return enableSpeakerLabels(.speakerLabelModel, completion: completion)
        default:
            return writer.commit(choice, completion: completion)
        }
    }

    /// status -> download (when not cached; cancellable) -> status -> write `true`
    /// only when the model reads cached. A failed or cancelled download writes
    /// nothing.
    private func enableSpeakerLabels(
        _ choice: SttChoice,
        completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle {
        completion(.saving)
        let flag = CancelFlag()
        let writer = writer
        let commands = commands
        let finish: @MainActor (Bool) -> Void = { cached in
            // Cancel is offered from the first status check on, so a Cancel that
            // lands while a status is read (the model already cached, or just
            // downloaded) must not write `true` either.
            if flag.isCancelled { return completion(.failed("Download cancelled.")) }
            if cached {
                writer.commit(choice, completion: completion)
            } else {
                completion(.failed("The speaker-label model is not on this Mac."))
            }
        }
        commands.diarizerStatus { status, tooOld in
            if tooOld { return completion(.cliTooOld) }
            guard let status else {
                return completion(.failed("Could not read whether the speaker-label model is downloaded."))
            }
            // The model is useless to an install without the package that runs it,
            // and the recorder would refuse every Start. Say so now, before a
            // download and before anything is written.
            if status.extraInstalled == false {
                return completion(.failed(
                    "This install of onoats lacks the speaker-label package."))
            }
            if status.cached { return finish(true) }
            if flag.isCancelled { return completion(.failed("Download cancelled.")) }
            commands.run(
                ["diarizer", "download"], timeout: nil,
                onStart: { flag.attach($0) }
            ) { result in
                if flag.isCancelled { return completion(.failed("Download cancelled.")) }
                switch result {
                case .failure(let error):
                    return completion(.failed(SttCommands.spawnFailure(error)))
                case .success(let r):
                    if r.status != 0 {
                        return completion(SttCommands.failure(r, secret: nil))
                    }
                }
                commands.diarizerStatus { after, _ in
                    finish(after?.cached == true)
                }
            }
        }
        return SttCommitHandle { flag.cancel() }
    }
}

/// What `onoats diarizer status --json` says.
struct DiarizerStatus: Equatable, Sendable {
    let cached: Bool
    /// nil when the CLI predates the field.
    let extraInstalled: Bool?
}

/// Set by the time limit's timer, read once the command's result is in.
private final class TimeoutFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var didFire = false

    var fired: Bool {
        lock.lock()
        defer { lock.unlock() }
        return didFire
    }

    func fire() {
        lock.lock()
        didFire = true
        lock.unlock()
    }
}

/// Cancel for a command that may not have started yet.
final class CancelFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var cancelled = false
    private var command: (any SttRunningCommand)?

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    func attach(_ command: any SttRunningCommand) {
        lock.lock()
        self.command = command
        let already = cancelled
        lock.unlock()
        if already { command.cancel() }
    }

    func cancel() {
        lock.lock()
        cancelled = true
        let command = command
        lock.unlock()
        command?.cancel()
    }
}
