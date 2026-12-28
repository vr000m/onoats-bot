// The speech-to-text choices: service, WebSocket model, Deepgram key, language and
// speaker labels. Settings shows them now; the first-run screens reuse the same
// view with the hold sink. Every action goes through `SttChoicesModel`, and so
// through its commit sink: the view writes nothing itself.
import SwiftUI

/// The choices a view offers. Setup leaves out what `config.toml` already says.
struct SttChoiceParts: OptionSet {
    let rawValue: Int
    static let service = SttChoiceParts(rawValue: 1)
    static let endpoint = SttChoiceParts(rawValue: 2)
    static let key = SttChoiceParts(rawValue: 4)
    static let language = SttChoiceParts(rawValue: 8)
    static let labels = SttChoiceParts(rawValue: 16)
    static let all: SttChoiceParts = [.service, .endpoint, .key, .language, .labels]
}

struct SttChoicesView: View {
    @ObservedObject var choices: SttChoicesModel
    var parts = SttChoiceParts.all
    /// True when the installed `onoats` can run the commands of this step.
    var cliAvailable: Bool = true

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            if parts.contains(.service) { servicePicker }
            // Without the picker, what the recorder will use counts.
            switch parts.contains(.service) ? choices.service : choices.effectiveService {
            case "websocket" where parts.contains(.endpoint): webSocketModel
            case "deepgram" where parts.contains(.key): deepgramKey
            default: EmptyView()
            }
            if parts.contains(.language) {
                if !parts.isDisjoint(with: [.service, .endpoint, .key]) { Divider() }
                languageMenu
            }
            if parts.contains(.labels) {
                if parts != .labels { Divider() }
                speakerLabels
            }
        }
        .onAppear { choices.refresh() }
    }

    // MARK: Service

    private var servicePicker: some View {
        VStack(alignment: .leading, spacing: 3) {
            row("Configured service") {
                Picker("Configured service", selection: Binding(
                    get: { choices.service }, set: { choices.pickService($0) })
                ) {
                    Text("Local Whisper").tag("whisper")
                    Text("WebSocket server").tag("websocket")
                    Text("Deepgram").tag("deepgram")
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .disabled(choices.serviceState.isBusy)
            }
            if choices.serviceState == .saving {
                caption("Whisper needs an extra install (about 0.6 GB). Go on in the setup window.")
            } else {
                stateLine(choices.serviceState)
            }
        }
    }

    // MARK: WebSocket model

    @ViewBuilder
    private var webSocketModel: some View {
        VStack(alignment: .leading, spacing: 4) {
            row("Model") {
                Button("Refresh") { choices.refreshToolbar() }
                    .buttonStyle(.link)
                    .disabled(choices.toolbar == .loading)
            }
            switch choices.toolbar {
            case .idle, .loading:
                caption("Asking the toolbar…")
            case .models(let models) where models.isEmpty:
                caption("The toolbar lists no speech-to-text models.")
                manualAddress
            case .models(let models):
                ForEach(models) { model in
                    modelRow(model)
                }
            case .unavailable:
                caption("The Pipecat Service Toolbar is not running, so its models cannot be listed.")
                manualAddress
                if let url = URL(string: SttChoicesModel.toolbarURL) {
                    Link("Get the toolbar", destination: url).font(.caption)
                }
            }
            stateLine(choices.modelState)
            ForEach(choices.webSocketNotes, id: \.self) { note in
                Text(note).font(.caption).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func modelRow(_ model: ToolbarModel) -> some View {
        HStack(spacing: 6) {
            Button {
                choices.pick(model)
            } label: {
                Image(systemName: choices.pickedModel == model.id
                    ? "largecircle.fill.circle" : "circle")
            }
            .buttonStyle(.plain)
            .disabled(!model.isPickable)
            .accessibilityLabel("Use \(model.id)")
            VStack(alignment: .leading, spacing: 0) {
                Text(model.id)
                if !model.isPickable {
                    Text(model.state == "ready"
                        ? "no address to connect to"
                        : "\(model.state) — start it in the toolbar")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    Text(model.state).font(.caption).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 0)
        }
        .opacity(model.isPickable ? 1 : 0.55)
    }

    private var manualAddress: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                TextField("Host", text: $choices.manualHost)
                    .textFieldStyle(.roundedBorder)
                TextField("Port", text: $choices.manualPort)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 70)
                Button("Save") { choices.saveManualAddress() }
            }
            if let error = choices.manualError {
                Text(error).font(.caption).foregroundStyle(.red)
            }
        }
    }

    // MARK: Deepgram key

    @ViewBuilder
    private var deepgramKey: some View {
        VStack(alignment: .leading, spacing: 4) {
            if choices.keyCommandTooOld {
                Text("The installed onoats is too old to save a key. Update it, then try again.")
                    .font(.caption).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
                Button("Retry") { choices.refreshKeyStatus() }.buttonStyle(.link)
            } else {
                if choices.keyFromEnvironment {
                    caption("DEEPGRAM_API_KEY is set in the environment and is used instead of a saved key.")
                }
                if choices.keySaved == true {
                    row("API key") {
                        HStack(spacing: 8) {
                            Text(savedKeyText)
                                .foregroundStyle(.secondary)
                            Button("Remove") { choices.removeKey() }.buttonStyle(.link)
                                .disabled(choices.keyState.isBusy)
                        }
                    }
                }
                HStack(spacing: 6) {
                    SecureField(choices.keySaved == true ? "Replace key" : "Deepgram API key",
                        text: $choices.keyField)
                        .textFieldStyle(.roundedBorder)
                        .disabled(choices.keyState.isBusy)
                        .onSubmit { choices.saveKey() }
                    Button("Save") { choices.saveKey() }
                        .disabled(choices.keyField.isEmpty || choices.keyState.isBusy)
                }
                stateLine(choices.keyState)
                if case .notChecked = choices.keyState {
                    HStack(spacing: 8) {
                        Button("Save anyway") { choices.saveKeyWithoutCheck() }
                        Button("Try again") { choices.checkKeyAgain() }
                        Button("Skip") { choices.discardPendingKey() }
                    }
                }
            }
        }
    }

    private var savedKeyText: String {
        switch choices.keyState {
        case .savedNotChecked: return "Key saved but not checked"
        case .held: return "Key entered"
        default: return "Key saved"
        }
    }

    // MARK: Language

    private var languageMenu: some View {
        VStack(alignment: .leading, spacing: 3) {
            row("Language") {
                Picker("Language", selection: Binding(
                    get: { choices.languageSelection }, set: { choices.pickLanguage($0) })
                ) {
                    ForEach(choices.languageChoices) { entry in
                        Text(entry.note.map { "\(entry.label) — \($0)" } ?? entry.label)
                            .tag(entry.code)
                    }
                }
                .pickerStyle(.menu)
                .labelsHidden()
            }
            if choices.effectiveService == "websocket" {
                caption("The WebSocket server chooses its own languages; here it detects the language.")
            }
            if let note = choices.languageNote { caption(note) }
            stateLine(choices.languageState)
        }
    }

    // MARK: Speaker labels

    private var speakerLabels: some View {
        VStack(alignment: .leading, spacing: 3) {
            row("Speaker labels") {
                Toggle("Speaker labels", isOn: Binding(
                    get: { choices.labelsFromEnvironment ?? choices.speakerLabels },
                    set: { choices.setSpeakerLabels($0) }
                ))
                .toggleStyle(.switch)
                .labelsHidden()
                .disabled(choices.labelsState.isBusy || !cliAvailable || choices.labelsFromEnvironment != nil)
            }
            if let on = choices.labelsFromEnvironment {
                caption("ONOATS_DIARIZATION turns speaker labels \(on ? "on" : "off"), whatever is set here.")
                if on, cliAvailable, !choices.labelsState.isBusy {
                    // Always there, because the model can go while the app runs.
                    Button("Check or Download the Model") { choices.setSpeakerLabels(true, saves: false) }
                        .buttonStyle(.link)
                }
            }
            caption("Labels the other people in a call (Them: S1, S2). Turning this on downloads a 199 MB model once.")
            if choices.effectiveService == "whisper" {
                caption("Speaker labels require MLX Whisper. With CPU Whisper, the recorder refuses to start while labels are on.")
            } else if choices.effectiveService == "deepgram" {
                caption("With Deepgram, speech from the other side is sent one sentence at a time while labels are on.")
            }
            if choices.labelsState == .saving, let started = choices.downloadStartedAt {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    TimelineView(.periodic(from: started, by: 1)) { context in
                        Text("Preparing… \(Int(context.date.timeIntervalSince(started))) s")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if choices.canCancelDownload {
                        Button("Cancel") { choices.cancelSpeakerLabelDownload() }
                            .buttonStyle(.link)
                    }
                }
            } else {
                stateLine(choices.labelsState)
            }
        }
    }

    // MARK: Pieces

    private func row<Content: View>(
        _ title: String, @ViewBuilder content: () -> Content
    ) -> some View {
        HStack(spacing: 8) {
            Text(title).layoutPriority(1)
            Spacer(minLength: 0)
            content()
        }
        .frame(minHeight: 21)
    }

    private func caption(_ text: String) -> some View {
        Text(text).font(.caption).foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private func stateLine(_ state: CommitState) -> some View {
        switch state {
        case .idle, .saving, .held: EmptyView()
        case .saved: caption("Saved")
        case .savedNotChecked: caption("Saved but not checked")
        case .rejected(let text), .notChecked(let text), .failed(let text):
            Text(text).font(.caption).foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        case .cliTooOld:
            Text("The installed onoats is too old for this. Update it, then try again.")
                .font(.caption).foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// Whether the Whisper model is on this Mac, with its download. The next download of a
/// cancelled one starts over.
struct WhisperModelView: View {
    @ObservedObject var checks: CommandLineChecks
    @ObservedObject var download: ModelDownload

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 8) {
                Text(status)
                Spacer(minLength: 0)
                if !download.state.isBusy, checks.modelStatus == .missing {
                    Button("Download") { download.start() }
                }
            }
            .frame(minHeight: 21)
            if let started = download.startedAt {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    TimelineView(.periodic(from: started, by: 1)) { context in
                        Text("Downloading… \(max(0, Int(context.date.timeIntervalSince(started)))) s")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Button("Cancel") { download.cancel() }.buttonStyle(.link)
                }
            } else if case .failed(let reason) = download.state, checks.modelStatus != .downloaded {
                Text(reason).font(.caption).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var status: String {
        guard checks.modelApplies else { return "Whisper model" }
        switch checks.modelStatus {
        case .downloaded?: return "Model: downloaded"
        case .missing?: return "Model: not downloaded"
        case .unknown?: return "Model: could not be checked"
        case nil: return "Model: checking…"
        }
    }
}
