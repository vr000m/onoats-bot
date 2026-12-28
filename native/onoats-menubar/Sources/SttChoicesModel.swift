// The state behind the speech-to-text choice views (service, WebSocket model,
// Deepgram key, language, speaker labels). Settings builds it with the command
// sink (write now plus commands); first run builds it with the hold sink. Every
// choice goes through the sink; nothing here writes a file or runs a process.
import Combine
import Foundation

enum ToolbarListState: Equatable {
    case idle
    case loading
    case models([ToolbarModel])
    case unavailable(ToolbarFailure)
}

/// Lets a background closure hold the model without keeping it alive.
private final class WeakModel: @unchecked Sendable {
    weak var value: SttChoicesModel?
    init(_ value: SttChoicesModel) { self.value = value }
}

@MainActor
final class SttChoicesModel: ObservableObject {
    static let services = ["whisper", "websocket", "deepgram"]
    /// The words `onoats.config` reads as true for `[stt].diarization`.
    static let trueWords = ["1", "true", "yes", "on"]
    static let toolbarURL = "https://github.com/pipecat-ai/pipecat-service-toolbar"

    private let sink: any SttCommitSink
    private let commands: SttCommands
    private let background: BackgroundRunner
    private let hop: MainActorHop
    private let fetchToolbar: @Sendable () -> ToolbarListResult
    private let readConfig: ([String]) -> String?
    private let environment: [String: String]
    private let preferredLanguages: [String]
    private let now: () -> Date

    // Service
    @Published private(set) var service: String
    @Published private(set) var serviceState: CommitState = .idle
    /// Called after a service pick is saved, so the app's own state follows.
    var onServiceSaved: (@MainActor () -> Void)?
    /// Called when `keySaved` or `keyFromEnvironment` may have changed.
    var onKeyStatus: (@MainActor () -> Void)?

    // WebSocket model
    @Published private(set) var toolbar: ToolbarListState = .idle
    @Published private(set) var modelState: CommitState = .idle
    @Published private(set) var webSocketNotes: [String] = []
    @Published private(set) var pickedModel: String?
    @Published var manualHost = ""
    @Published var manualPort = ""
    @Published private(set) var manualError: String?
    private var heldEndpoint: (host: String, port: Int)?

    // Deepgram key
    /// Bound to a hidden field; cleared the moment the key is handed to the sink.
    @Published var keyField = ""
    @Published private(set) var keySaved: Bool?
    @Published private(set) var keyState: CommitState = .idle
    @Published private(set) var keyFromEnvironment: Bool
    @Published private(set) var keyCommandTooOld = false
    private var pendingKey: SecretText?
    private var keyStatusGeneration = 0

    // Language
    @Published private(set) var language: String
    @Published private(set) var languageState: CommitState = .idle
    /// The user's own pick, which outlasts a look at a service that lacks it.
    private var pickedLanguage: String?

    // Speaker labels
    @Published private(set) var speakerLabels: Bool
    /// The labels are chosen and still off, because their model is on its way.
    var onLabelsWaiting: ((Bool) -> Void)?
    @Published private(set) var labelsState: CommitState = .idle
    @Published private(set) var downloadStartedAt: Date?
    private var labelsHandle: SttCommitHandle?
    private var labelsToken = 0

    /// Kinds of choice (`SttChoice.kind`) a hold sink keeps in memory. They are not
    /// in `config.toml` yet, so `refresh()` must not read the file back over them.
    private var heldKinds: Set<String> = []

    init(
        sink: any SttCommitSink, commands: SttCommands,
        background: BackgroundRunner = .concurrent, hop: MainActorHop = .mainQueue,
        fetchToolbar: @escaping @Sendable () -> ToolbarListResult = { ToolbarModels.fetch() },
        readConfig: @escaping ([String]) -> String? = { ConfigStore.readValue(path: $0) },
        environment: [String: String] = ProcessInfo.processInfo.environment,
        preferredLanguages: [String] = Locale.preferredLanguages,
        now: @escaping () -> Date = Date.init
    ) {
        self.sink = sink
        self.commands = commands
        self.background = background
        self.hop = hop
        self.fetchToolbar = fetchToolbar
        self.readConfig = readConfig
        self.environment = environment
        self.preferredLanguages = preferredLanguages
        self.now = now
        service = Self.configuredService(readConfig)
        language = readConfig(["stt", "language"]) ?? "en"
        speakerLabels = Self.isTrue(readConfig(["stt", "diarization"]))
        keyFromEnvironment = !(environment["DEEPGRAM_API_KEY"] ?? "").isEmpty
    }

    /// `[stt].service` as the recorder reads it: trimmed and lower-case, `whisper` when
    /// absent (`OnoatsConfig.stt_service`).
    static func configuredService(_ read: ([String]) -> String?) -> String {
        let value = (read(["stt", "service"]) ?? "").trimmingCharacters(in: .whitespaces).lowercased()
        return value.isEmpty ? "whisper" : value
    }

    static func isTrue(_ value: String?) -> Bool {
        guard let value else { return false }
        return trueWords.contains(value.trimmingCharacters(in: .whitespaces).lowercased())
    }

    /// Re-read what is on disk, then ask the toolbar and the key command.
    func refresh() {
        // Why a pick was refused, such as a running install, may be over.
        if case .failed = serviceState { serviceState = .idle }
        if !heldKinds.contains(SttChoice.service("").kind) {
            service = Self.configuredService(readConfig)
        }
        if !heldKinds.contains(SttChoice.language("").kind) {
            language = readConfig(["stt", "language"]) ?? "en"
        }
        if labelsState != .saving, !heldKinds.contains(SttChoice.speakerLabels(false).kind) {
            speakerLabels = Self.isTrue(readConfig(["stt", "diarization"]))
        }
        webSocketNotes = computeWebSocketNotes()
        updatePickedModel()
        if service == "websocket" { refreshToolbar() }
        if service == "deepgram" { refreshKeyStatus() }
    }

    // MARK: Service

    func pickService(_ value: String) {
        guard Self.services.contains(value), value != service else { return }
        sink.commit(.service(value)) { [weak self] state in
            guard let self else { return }
            self.serviceState = state
            if state == .held { self.heldKinds.insert(SttChoice.service(value).kind) }
            if state == .saved || state == .held {
                self.service = value
                self.onServiceSaved?()
                self.refresh()
            }
        }
    }

    // MARK: WebSocket model

    func refreshToolbar() {
        guard toolbar != .loading else { return }
        toolbar = .loading
        let fetch = fetchToolbar
        let hop = hop
        let weakSelf = WeakModel(self)
        background.submit {
            let result = fetch()
            hop.submit {
                guard let self = weakSelf.value else { return }
                switch result {
                case .models(let models): self.toolbar = .models(models)
                case .unavailable(let failure): self.toolbar = .unavailable(failure)
                }
                self.updatePickedModel()
            }
        }
    }

    /// Pick a model the toolbar lists as ready. A model that is not pickable
    /// (stopped, no loopback address) writes nothing.
    func pick(_ model: ToolbarModel) {
        guard model.isPickable, let host = model.host, let port = model.port else { return }
        commitEndpoint(host: host, port: port)
    }

    /// The toolbar model whose address is the configured `ws_host` and `ws_port`, as
    /// the recorder would connect, or nil when none is (or a setting that outranks
    /// them applies, which the notes already say). Waits for the toolbar's answer
    /// and never invents a mark from a list it does not have.
    private func updatePickedModel() {
        guard case .models(let models) = toolbar, !endpointIsOutranked() else {
            pickedModel = nil
            return
        }
        let host = heldEndpoint?.host
            ?? readConfig(["stt", "ws_host"])?.trimmingCharacters(in: .whitespaces)
        let port = heldEndpoint?.port ?? readConfig(["stt", "ws_port"]).flatMap {
            Int($0.trimmingCharacters(in: .whitespaces))
        }
        pickedModel = models.first { $0.isPickable && $0.host == host && $0.port == port }?.id
    }

    /// `ws_uri`, `ws_socket` or `STT_WS_*` decide the endpoint before host and port.
    private func endpointIsOutranked() -> Bool {
        let set: ([String]) -> Bool = { !(self.readConfig($0) ?? "").isEmpty }
        let envSet: (String) -> Bool = { !(self.environment[$0] ?? "").isEmpty }
        return envSet("STT_WS_URI") || set(["stt", "ws_uri"]) || envSet("STT_WS_SOCKET")
            || set(["stt", "ws_socket"]) || envSet("STT_WS_HOST") || envSet("STT_WS_PORT")
    }

    /// With models to pick from, the page shows them and no address fields.
    var toolbarHasModels: Bool {
        if case .models(let models) = toolbar { return !models.isEmpty }
        return false
    }

    /// The address fields, shown when the toolbar does not answer or lists no models.
    func saveManualAddress() {
        let host = manualHost.trimmingCharacters(in: .whitespaces)
        guard Self.validHost(host) else {
            manualError = "Enter a host name or address, such as 127.0.0.1."
            return
        }
        guard let port = Int(manualPort.trimmingCharacters(in: .whitespaces)),
            (1...65535).contains(port)
        else {
            manualError = "Enter a port from 1 to 65535."
            return
        }
        manualError = nil
        commitEndpoint(host: host, port: port)
    }

    private func commitEndpoint(host: String, port: Int) {
        guard !modelState.isBusy else { return }
        sink.commit(.webSocketModel(host: host, port: port)) { [weak self] state in
            guard let self else { return }
            self.modelState = state
            if state == .held { self.heldEndpoint = (host, port) }
            if state == .saved { self.heldEndpoint = nil }
            self.updatePickedModel()
        }
    }

    /// A host the recorder can connect to: letters, digits, dots, hyphens, colons
    /// (IPv6) and brackets. Nothing that could break out of a quoted TOML string.
    static func validHost(_ host: String) -> Bool {
        guard !host.isEmpty, host.count <= 253 else { return false }
        let allowed = CharacterSet(
            charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:[]_")
        return host.unicodeScalars.allSatisfy(allowed.contains)
    }

    /// Settings that outrank host and port: the app shows a note for each and
    /// edits none of them.
    private func computeWebSocketNotes() -> [String] {
        var notes: [String] = []
        let set: ([String]) -> Bool = { path in
            !(self.readConfig(path) ?? "").isEmpty
        }
        let envSet: (String) -> Bool = { !(self.environment[$0] ?? "").isEmpty }
        if envSet("STT_WS_URI") || set(["stt", "ws_uri"]) {
            notes.append("A WebSocket address (ws_uri) is set and is used instead of the host and port here.")
        }
        if envSet("STT_WS_SOCKET") || set(["stt", "ws_socket"]) {
            notes.append("A socket path (ws_socket) is set and is used instead of the host and port here.")
        }
        if envSet("STT_WS_HOST") || envSet("STT_WS_PORT") {
            notes.append("STT_WS_HOST or STT_WS_PORT is set in the environment and outranks this choice.")
        }
        if set(["stt", "launchd_label"]) {
            notes.append("A launchd job (launchd_label) restarts the speech-to-text server when it stops.")
        }
        return notes
    }

    // MARK: Deepgram key

    func refreshKeyStatus() {
        keyFromEnvironment = !(environment["DEEPGRAM_API_KEY"] ?? "").isEmpty
        // A held key is newer than any answer, and first run has no command to ask.
        guard !keyState.isBusy, keyState != .held else { return }
        keyStatusGeneration += 1
        let generation = keyStatusGeneration
        commands.deepgramKeyIsSaved { [weak self] saved, tooOld in
            guard let self, generation == self.keyStatusGeneration else { return }
            // An unreadable answer is "unknown", not the last answer.
            self.keySaved = saved
            if saved != nil {
                self.keyCommandTooOld = false
                if self.keyState == .cliTooOld { self.keyState = .idle }
            } else if tooOld {
                self.keyCommandTooOld = true
            }
            self.onKeyStatus?()
        }
    }

    /// Hand the typed key to the sink and clear the field at once. The key is
    /// held (for `set --skip-check`) only until the next result.
    func saveKey() {
        let typed = keyField.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !keyState.isBusy, !typed.isEmpty else { return }
        let key = SecretText(typed)
        keyField = ""
        pendingKey = key
        commitKeyMutation(.deepgramKey(key, skipCheck: false))
    }

    /// After "could not be checked": keep the key without a check.
    func saveKeyWithoutCheck() {
        guard case .notChecked = keyState, let key = pendingKey else { return }
        commitKeyMutation(.deepgramKey(key, skipCheck: true))
    }

    func removeKey() {
        commitKeyMutation(.deepgramKeyRemoval)
    }

    func discardPendingKey() {
        guard !keyState.isBusy else { return }
        pendingKey = nil
        keyField = ""
        keyState = .idle
    }

    /// First run: save a key that was typed before `onoats` was installed.
    func handOver(_ key: SecretText) {
        guard !keyState.isBusy else { return }
        pendingKey = key
        commitKeyMutation(.deepgramKey(key, skipCheck: false))
    }

    /// After "could not be checked": check the same key again.
    func checkKeyAgain() {
        guard case .notChecked = keyState, let key = pendingKey else { return }
        commitKeyMutation(.deepgramKey(key, skipCheck: false))
    }

    private func commitKeyMutation(_ choice: SttChoice) {
        guard !keyState.isBusy else { return }
        keyStatusGeneration += 1
        keyState = .saving
        let removing = choice == .deepgramKeyRemoval
        if removing { pendingKey = nil }
        sink.commit(choice) { [weak self] state in
            guard let self else { return }
            self.keyState = state
            switch state {
            case .saved, .savedNotChecked, .held:
                self.keySaved = !removing
                self.keyCommandTooOld = false
                self.pendingKey = nil
            case .cliTooOld:
                self.keyCommandTooOld = true
                self.pendingKey = nil
            case .rejected, .failed:
                self.pendingKey = nil
            case .notChecked, .saving, .idle:
                break
            }
            self.onKeyStatus?()
            // The change dropped the answer that was on its way, and saved no key.
            if self.keySaved == nil { self.refreshKeyStatus() }
        }
    }

    // MARK: Language

    var effectiveService: String {
        SttCommands.effectiveService(file: service, environment: environment)
    }

    var languageChoices: [LanguageChoice] { languageChoices(current: language) }

    private func languageChoices(current: String?) -> [LanguageChoice] {
        // The recorder's own rule (`file_stt_model`): a shared `[stt].model` that
        // names another service's model is not this service's. `STT_MODEL` in the
        // environment outranks the file, and an app started from the Dock does not
        // see a shell's, so `languageNote` says so.
        let service = effectiveService
        var model: String?
        if service == "deepgram" || service == "whisper" {
            let fromEnvironment = (environment["STT_MODEL"] ?? "")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let named = fromEnvironment.isEmpty
                ? SttLanguages.fileModel(service: service, read: readConfig) : fromEnvironment
            model = named.isEmpty ? nil : named
        }
        return SttLanguages.choices(service: service, model: model, current: current)
    }

    var languageNote: String? {
        effectiveService == "deepgram" || effectiveService == "whisper"
            ? "The list follows the model set for this app. A CLI started from a shell can use a different STT_MODEL."
            : nil
    }

    /// The menu entry that stands for `language`: `multi` and any case of `auto` are
    /// the detection entry (the recorder reads them alike), and a code in another
    /// case is the entry that lists it. Without this the picker's selection would
    /// match no tag.
    var languageSelection: String {
        if SttLanguages.isDetection(language) { return SttLanguages.auto }
        let wanted = language.lowercased()
        return languageChoices.first { $0.code.lowercased() == wanted }?.code ?? language
    }

    /// First run: the Mac's language, else English, else detection, whichever the service
    /// has. A language the user picked goes before all three.
    func presetLanguage() {
        let choices = languageChoices(current: nil)
        let offered = choices.map(\.code)
        let preset = SttLanguages.preset(preferred: preferredLanguages, offered: choices)
            ?? (offered.contains("en") ? "en" : SttLanguages.auto)
        commitLanguage(pickedLanguage.flatMap { offered.contains($0) ? $0 : nil } ?? preset)
    }

    func pickLanguage(_ code: String) {
        guard languageChoices.contains(where: { $0.code == code }) else { return }
        pickedLanguage = code
        commitLanguage(code)
    }

    private func commitLanguage(_ code: String) {
        sink.commit(.language(code)) { [weak self] state in
            guard let self else { return }
            self.languageState = state
            if state == .held { self.heldKinds.insert(SttChoice.language(code).kind) }
            if state == .saved || state == .held { self.language = code }
        }
    }

    // MARK: Speaker labels

    /// `saves` false: fetch the model, and leave the setting as it is.
    func setSpeakerLabels(_ on: Bool, saves: Bool = true) {
        guard !labelsState.isBusy else { return }
        labelsToken += 1
        let token = labelsToken
        downloadStartedAt = on ? now() : nil
        labelsHandle = sink.commit(on && !saves ? .speakerLabelModel : .speakerLabels(on)) { [weak self] state in
            guard let self, token == self.labelsToken else { return }
            self.labelsState = state
            self.onLabelsWaiting?(state == .saving && on && saves && !self.speakerLabels)
            if case .failed(let reason) = state, on {
                if self.labelsFromEnvironment == true {
                    self.labelsState = .failed(reason + " Recording cannot start without the model.")
                } else if self.speakerLabels {
                    self.labelsState = .failed(reason + Self.labelsStillOn)
                }
            }
            switch state {
            case .saved, .held:
                if state == .held { self.heldKinds.insert(SttChoice.speakerLabels(on).kind) }
                if saves { self.speakerLabels = on }
                self.downloadStartedAt = nil
                self.labelsHandle = nil
            case .failed, .cliTooOld:
                self.downloadStartedAt = nil
                self.labelsHandle = nil
            default:
                break
            }
        }
    }

    /// What `ONOATS_DIARIZATION` decides for the recorder, whatever the setting says.
    var labelsFromEnvironment: Bool? {
        guard let value = environment["ONOATS_DIARIZATION"], !value.isEmpty else { return nil }
        return Self.isTrue(value)
    }

    /// The setting can be on already when the model is fetched after an install.
    static let labelsStillOn = " Speaker labels are still on, and recording cannot start without their model. "
        + "Turn them off, or off and on again to retry."

    /// Stop the diarizer download. Nothing is written, and the switch stays as it was.
    func cancelSpeakerLabelDownload() {
        labelsHandle?.cancel()
    }

    var canCancelDownload: Bool { labelsState == .saving && labelsHandle != nil }
}
