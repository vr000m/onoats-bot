// The setup flow behind the window in `FirstRunView.swift`: a first install with its
// choices, an update, an add-on and a reinstall. This object outlives the window, so
// closing it loses neither the answers nor a running install.
//
// Nothing is written before the install is verified. The choices live in a `HoldSink`;
// `RuntimeInstaller` writes them just before it publishes the runtime. The Deepgram key
// and the speaker-label model need an installed `onoats`, so they follow the install,
// through the same model that Settings uses.
import Combine
import Foundation

@MainActor
final class SetupModel: ObservableObject {
    enum Page: Equatable {
        /// What will happen, and Continue. Also where a refusal or a failed check shows.
        case start
        case storage, speech
        /// The question, the progress and a failure: `RuntimeInstaller.state` says which.
        case runtime
        /// The key and the models, once `onoats` is installed.
        case finish
        /// The last step of a first install; Settings opens it again.
        case permissions
        case done
    }

    let model: RecorderModel
    @Published private(set) var page = Page.start
    @Published private(set) var kind = RuntimeInstallRequest.Kind.firstInstall
    /// The choices of a first install, nil once they were written.
    @Published private(set) var choices: SttChoicesModel?
    @Published private(set) var parts: SttChoiceParts = []
    @Published var folder: URL
    @Published private(set) var asksFolder = false
    /// What the last page shows.
    @Published private(set) var finishing: SttChoiceParts = []
    @Published private(set) var offersModel = false
    /// Why the settings file stops the setup.
    @Published private(set) var configProblem: String?
    /// The install ended behind a closed window, and what follows it was not seen yet.
    @Published private(set) var hasUnseenStep = false
    private var isClosed = true

    private var hold = HoldSink()
    /// Set when Settings asked for the install. Back and Continue keep both; Settings
    /// hears every end, so a cancelled install can still be followed by a finished one.
    private var preset: RuntimeInstallRequest?
    private var onEnd: (@MainActor (RuntimeInstallOutcome) -> Void)?
    /// A check of the Mac that ends after a cancel must not move the flow on.
    private var attempt = 0
    private let environment: [String: String]
    private let home: URL
    private let preferredLanguages: [String]
    private let fetchToolbar: @Sendable () -> ToolbarListResult
    private let showWindow: @MainActor () -> Void

    private var installer: RuntimeInstaller { model.installer }

    init(
        model: RecorderModel,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        home: URL = URL(fileURLWithPath: NSHomeDirectory(), isDirectory: true),
        preferredLanguages: [String] = Locale.preferredLanguages,
        fetchToolbar: @escaping @Sendable () -> ToolbarListResult = { ToolbarModels.fetch() },
        present: @escaping @MainActor () -> Void
    ) {
        self.model = model
        self.environment = environment
        self.home = home
        self.preferredLanguages = preferredLanguages
        self.fetchToolbar = fetchToolbar
        showWindow = present
        folder = Self.suggestedFolder(home: home)
        model.runInstall = { [weak self] request, onEnd in
            // Not `??`: nil from `install` means that it began.
            guard let self else { return SttCommands.spawnFailure(SttAppQuitting()) }
            return self.install(request, onEnd: onEnd)
        }
        model.dropInstall = { [weak self] in self?.dropPreset() }
        // By itself only on a Mac without a runtime. An update waits for a click.
        if model.neededInstall == .firstInstall { open() }
    }

    // MARK: Opening

    /// An install is being prepared or runs, so opening the window again only shows it.
    var isActive: Bool { [.storage, .speech, .runtime].contains(page) }

    func open() {
        // `cliPath` was set, or another copy of the app installed the runtime.
        let needed = model.neededInstall
        let isStale = isStale
        if isStale { cancel() }
        // Back on the first page the answers are still there.
        let hasAnswers = page == .start && preset == nil && choices != nil && needed == .firstInstall
        // What follows an install waits for nothing, so a new need goes first.
        let isFollowing = [.finish, .permissions].contains(page) && (needed == nil || model.permissions.isRunning)
        if !(isActive || hasAnswers || isFollowing) || isStale {
            end(.cancelled)
            (preset, onEnd) = (nil, nil)
            if let needed {
                begin(needed)
            } else {
                page = .done
            }
        }
        present()
    }

    /// Settings, another copy of the app or a later check took away the need for what is on
    /// screen. A pick in Settings is its own need.
    private var isStale: Bool {
        guard isActive, preset == nil, !installer.isInstalling else { return false }
        return model.neededInstall != kind
    }

    private func present() {
        (isClosed, hasUnseenStep) = (false, false)
        showWindow()
    }

    /// The permissions step again, from Settings.
    func openPermissions() {
        let isStale = isStale
        if isStale { cancel() }
        if !isActive || isStale {
            end(.cancelled)
            (preset, onEnd) = (nil, nil)
            page = .permissions
            model.permissions.askAfterPass()
        }
        present()
    }

    /// An install that Settings asked for. Returns why it cannot begin, or nil. A question
    /// or a failure that another add-on or an update left behind gives way to it.
    private func install(
        _ request: RuntimeInstallRequest, onEnd: @escaping @MainActor (RuntimeInstallOutcome) -> Void
    ) -> String? {
        if isActive, page != .runtime || kind == .firstInstall || installer.isInstalling {
            present()
            return "Finish the setup that is open first."
        }
        if let refusal = installer.refusal { return refusal }
        // Not told of its end: Settings already shows this pick in its place.
        preset = request
        self.onEnd = onEnd
        begin(request.kind)
        present()
        return nil
    }

    /// Settings saved another service, so the install for the earlier pick must not follow.
    private func dropPreset() {
        guard preset != nil, isActive || page == .start, !installer.isInstalling else { return }
        cancel()
        (preset, onEnd) = (nil, nil)
        page = .done
    }

    /// The window was closed. A first install waits for "Continue Setup"; a pick in
    /// Settings would wait for ever, so its question counts as answered with no.
    func windowClosed() {
        isClosed = true
        if page == .permissions { model.permissions.stop() }
        if preset != nil, page == .start || page == .runtime, !installer.isInstalling { cancel() }
    }

    private func begin(_ kind: RuntimeInstallRequest.Kind) {
        self.kind = kind
        model.permissions.stop()
        attempt += 1
        page = .start
        configProblem = nil
        if kind == .firstInstall {
            prepareChoices()
            noteConfigProblem()
        } else {
            next()
        }
    }

    /// With a file that the app cannot read or change, the install would fail at its end,
    /// after the downloads. And its settings can look as if they were not there.
    ///
    /// `answered`: with what the user picked, just before the consent question. The first
    /// check cannot know that, and must let a complete read-only file pass.
    private func noteConfigProblem(answered: Bool = false) {
        var keys = preset?.config.flatMap(\.edits).map { (section: $0.section, key: $0.key) } ?? []
        if preset == nil, kind == .firstInstall {
            if asksFolder { keys.append(("storage", "data_dir")) }
            if parts.contains(.service) { keys.append(("stt", "service")) }
            if parts.contains(.language) { keys.append(("stt", "language")) }
            if answered {
                keys += heldConfig.flatMap(\.edits).map { (section: $0.section, key: $0.key) }
                if parts.contains(.labels), usesLabels { keys.append(("stt", "diarization")) }
            }
            // The installer leaves a key alone that was set meanwhile.
            keys.removeAll { isSet($0.section, $0.key) }
        }
        configProblem = ConfigStore.refusal(toSet: keys).map {
            "The settings file \(ConfigStore.configURL.path) cannot be changed. \($0) "
                + "Repair it or move it away, then try again."
        }
    }

    // MARK: Choices of a first install

    private func isSet(_ path: String...) -> Bool {
        if case .absent = ConfigStore.readValuePresence(path: path) { return false }
        return true
    }
    private func isInEnvironment(_ name: String) -> Bool { !(environment[name] ?? "").isEmpty }

    /// Each choice is offered only when its own key is unset. The key field is the
    /// exception: only the CLI can say whether a key exists, and an empty field keeps it.
    private func prepareChoices() {
        hold = HoldSink()
        var parts: SttChoiceParts = [.key]
        if !isSet("stt", "service"), !isInEnvironment("STT_SERVICE") { parts.insert(.service) }
        if !["ws_host", "ws_port", "ws_uri", "ws_socket"].contains(where: { isSet("stt", $0) }),
            !["STT_WS_URI", "STT_WS_SOCKET", "STT_WS_HOST", "STT_WS_PORT"].contains(where: isInEnvironment) {
            parts.insert(.endpoint)
        }
        if !isSet("stt", "language"), !["STT_LANGUAGE", "STT_WS_LANGUAGE"].contains(where: isInEnvironment) {
            parts.insert(.language)
        }
        if !isSet("stt", "diarization"), !isInEnvironment("ONOATS_DIARIZATION") { parts.insert(.labels) }
        self.parts = parts
        asksFolder = !isSet("storage", "data_dir")
        folder = Self.suggestedFolder(home: home)
        let choices = SttChoicesModel(
            sink: hold, commands: model.sttCommands, fetchToolbar: fetchToolbar, environment: environment,
            preferredLanguages: preferredLanguages)
        if parts.contains(.language) {
            choices.presetLanguage()
            choices.onServiceSaved = { [weak choices] in choices?.presetLanguage() }
        }
        self.choices = choices
    }

    /// A folder that shows in Finder, unless the CLI's own default already holds sessions.
    static func suggestedFolder(home: URL) -> URL {
        let existing = home.appendingPathComponent(".local/share/onoats", isDirectory: true)
        let holdsSessions = ["sessions", "transcripts"].contains { name in
            let files = FileManager.default.enumerator(
                at: existing.appendingPathComponent(name), includingPropertiesForKeys: nil,
                options: [.skipsHiddenFiles])
            return files?.contains { ["jsonl", "md"].contains(($0 as? URL)?.pathExtension) } == true
        }
        return holdsSessions ? existing : home.appendingPathComponent("onoats-transcripts", isDirectory: true)
    }

    /// The service the recorder will use.
    var service: String {
        guard kind == .firstInstall, let choices else {
            return model.sttSelection?.service ?? "whisper"
        }
        return choices.effectiveService
    }

    private var asksSpeech: Bool {
        !parts.isDisjoint(with: [.service, .language, .labels]) || service == "deepgram"
            || (service == "websocket" && parts.contains(.endpoint))
    }

    /// Speaker labels are on, or will be after this install.
    var usesLabels: Bool {
        if kind == .firstInstall, parts.contains(.labels) { return choices?.speakerLabels == true }
        if isInEnvironment("ONOATS_DIARIZATION") { return SttChoicesModel.isTrue(environment["ONOATS_DIARIZATION"]) }
        return SttChoicesModel.isTrue(ConfigStore.readValue(section: "stt", key: "diarization"))
    }

    // MARK: Moving on

    private var questions: [Page] {
        guard kind == .firstInstall else { return [] }
        return (asksFolder ? [.storage] : []) + (asksSpeech ? [.speech] : [])
    }

    /// Continue: from the start page over a check of the Mac to the questions, then to
    /// the consent question. Nothing is downloaded before that one is answered.
    func next() {
        // A recorder holds up only what leads to an install.
        guard installer.refusal == nil || [.finish, .permissions].contains(page) else { return }
        switch page {
        case .start:
            if preset == nil, model.neededInstall != kind {
                // Settings or another copy of the app changed what is needed.
                if let needed = model.neededInstall { begin(needed) } else { page = .done }
                return
            }
            // An update and a reinstall write no settings.
            if [.firstInstall, .addon].contains(kind) {
                let hadProblem = configProblem != nil
                if hadProblem, kind == .firstInstall { prepareChoices() }
                noteConfigProblem()
                guard configProblem == nil else { return }
            }
            attempt += 1
            let attempt = attempt
            installer.preflight { [weak self] in
                guard let self, self.page == .start, self.attempt == attempt else { return }
                self.move(after: nil)
            }
        case .storage:
            move(after: .storage)
        case .speech:
            guard finishSpeechChoices() else { return }
            move(after: .speech)
        case .runtime, .done:
            break
        case .finish:
            let live = model.sttChoices
            if finishing.contains(.key), !live.keyField.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                // Typed and not saved. The page stays, to show whether Deepgram takes it.
                return live.saveKey()
            }
            page = afterFinish
        case .permissions:
            // Skip too: the capturer must not outlive the step.
            model.permissions.stop()
            leavePermissions()
        }
    }

    /// Settings opens that step on a Mac that still needs an install too.
    private func leavePermissions() {
        guard let needed = model.neededInstall else {
            page = .done
            return
        }
        if needed == .firstInstall, kind == .firstInstall, choices != nil {
            page = .start  // with the answers from before
        } else {
            begin(needed)
        }
    }

    private var afterFinish: Page { kind == .firstInstall ? .permissions : .done }

    private func move(after current: Page?) {
        let index = current.flatMap(questions.firstIndex).map { $0 + 1 } ?? 0
        if questions.indices.contains(index) {
            page = questions[index]
        } else {
            if kind == .firstInstall {
                noteConfigProblem(answered: true)
                guard configProblem == nil else { return }
            }
            page = .runtime
            installer.askConsent(request) { [weak self] in self?.ended($0) }
        }
    }

    func back() {
        guard let index = questions.firstIndex(of: page) else { return }
        page = index == 0 ? .start : questions[index - 1]
    }

    /// Text that was typed but not saved counts too. False: the page shows an error.
    private func finishSpeechChoices() -> Bool {
        guard let choices else { return true }
        if service == "deepgram", !choices.keyField.isEmpty { choices.saveKey() }
        if service == "websocket", parts.contains(.endpoint), !choices.toolbarHasModels,
            !(choices.manualHost.isEmpty && choices.manualPort.isEmpty) {
            choices.saveManualAddress()
            return choices.manualError == nil
        }
        return true
    }

    /// Leave the question, stop the install, or put a failure away.
    func cancel() {
        attempt += 1
        if installer.canCancel { return installer.cancel() }
        guard !installer.isInstalling else { return }
        installer.dismissFailure()
        returnToQuestions()
        end(.cancelled)
    }

    /// The first page stays: its check of the Mac comes before every question.
    private func returnToQuestions() {
        guard page == .runtime else { return }
        page = questions.last ?? .start
    }

    // MARK: The install

    private var request: RuntimeInstallRequest {
        preset ?? RuntimeInstallRequest(
            kind: kind, service: service, installed: model.runtimeStatus.installed, config: heldConfig)
    }

    private var heldConfig: [RuntimeConfigChange] {
        guard kind == .firstInstall, let choices else { return [] }
        var changes: [RuntimeConfigChange] = []
        func add(_ edits: ConfigEdit...) { changes.append(RuntimeConfigChange(edits: edits)) }
        if asksFolder { add(ConfigEdit(section: "storage", key: "data_dir", value: folder.path)) }
        // Whisper is written too, although it is what an unset key means.
        if parts.contains(.service) { add(ConfigEdit(section: "stt", key: "service", value: choices.service)) }
        for choice in hold.held {
            switch choice {
            case .webSocketModel(let host, let port) where service == "websocket":
                add(ConfigEdit(section: "stt", key: "ws_host", value: host),
                    ConfigEdit(section: "stt", key: "ws_port", value: String(port)))
            case .language(let code):
                add(ConfigEdit(section: "stt", key: "language", value: code))
            default:
                break
            }
        }
        return changes
    }

    private func ended(_ outcome: RuntimeInstallOutcome) {
        switch outcome {
        case .cancelled: returnToQuestions()
        case .failed: break  // `RuntimeInstaller.state` says why, with a Retry
        case .published: finishInstall()
        }
        end(outcome)
    }

    private func end(_ outcome: RuntimeInstallOutcome) {
        let handler = onEnd
        if case .published = outcome { (onEnd, preset) = (nil, nil) }
        handler?(outcome)
    }

    /// The new `onoats` is in use, so what needs its commands can follow. None of this can
    /// undo the install.
    private func finishInstall() {
        let service = service
        // Also when the setting was there already: the recorder needs the model at Start.
        let labels = kind == .firstInstall && usesLabels
        var key: SecretText?
        for case .deepgramKey(let typed, _) in hold.held where service == "deepgram" { key = typed }
        hold.discard()
        choices = nil
        let live = model.sttChoices
        live.refresh()
        finishing = []
        if kind == .firstInstall, service == "deepgram" { finishing.insert(.key) }
        if labels { finishing.insert(.labels) }
        offersModel = service == "whisper" && kind != .update
        if let key { live.handOver(key) }
        // Only the user's own answer is saved, not what the environment decides.
        if labels { live.setSpeakerLabels(true, saves: parts.contains(.labels)) }
        page = finishing.isEmpty && !offersModel ? afterFinish : .finish
        hasUnseenStep = isClosed && kind == .firstInstall
    }

    // MARK: What the consent says

    static let deepgramHost = "api.deepgram.com"

    /// Every host and size that the install and the choices bring with them.
    var consent: [String] {
        let request = request
        var lines = [
            "Onoats installs its recorder on this Mac, in ~/\(RuntimeStore.rootRelative). It takes "
                + "\(request.installSize), and up to 1.3 GB more for downloads that a later install uses again.",
            "The downloads come from \(RuntimeInstaller.consentHosts.joined(separator: ", ")). "
                + "These hosts can redirect to others.",
        ]
        var models: [String] = []
        if request.service == "whisper" { models.append("Whisper, about 1.6 GB") }
        if usesLabels { models.append("speaker labels, 199 MB") }
        if !models.isEmpty {
            lines.append(
                "Models that are not on this Mac yet are downloaded after the install. They come from Hugging Face "
                    + "(\(RuntimeInstaller.modelHosts.joined(separator: ", "))) into its usual folder: "
                    + models.joined(separator: "; ") + ".")
        }
        if request.service == "whisper" {
            lines.append(
                "Whisper runs on this Mac. Your audio is not sent anywhere. Once the model is here, "
                    + "starting a recording contacts no server.")
        }
        if request.service == "deepgram" {
            lines.append("Your Deepgram key is checked with, and your audio is sent to, \(Self.deepgramHost).")
        }
        return lines
    }
}

extension RuntimeInstallRequest {
    /// The new version directory and the interpreter, in GB of 10^9 bytes as Finder
    /// shows them (0.63 and 1.35, measured in the spike and on 2026-12-28).
    var installSize: String { addons.contains(.whisper) ? "about 1.4 GB" : "about 0.6 GB" }
}
