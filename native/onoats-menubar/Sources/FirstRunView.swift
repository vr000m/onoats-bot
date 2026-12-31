// The setup window. `SetupModel` holds everything that must outlive it.
//
// An AppKit window and not a SwiftUI `Window` scene: before macOS 15 such a scene opens
// at every launch, and only a view that is on screen can open it.
import AppKit
import SwiftUI

@MainActor
final class SetupWindow: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private weak var setup: SetupModel?
    let guide = PermissionGuide()

    func windowWillClose(_ notification: Notification) {
        setup?.windowClosed()
        guide.close()
    }

    /// Shows the window in front, making it the first time.
    func show(_ setup: @autoclosure () -> SetupModel) {
        let window = window ?? make(setup())
        self.window = window
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    func close() { window?.close() }

    private func make(_ setup: SetupModel) -> NSWindow {
        let host = contentSizedHost(FirstRunView(setup: setup, model: setup.model, guide: guide) { [weak self] in
            self?.close()
        })
        let window = NSWindow(contentViewController: host)
        window.title = "Onoats Setup"
        window.styleMask = [.titled, .closable, .miniaturizable]
        window.isReleasedWhenClosed = false
        window.delegate = self
        self.setup = setup
        window.center()
        return window
    }
}

struct FirstRunView: View {
    @ObservedObject var setup: SetupModel
    /// Forwards the changes of its installer and checks.
    @ObservedObject var model: RecorderModel
    let guide: PermissionGuide
    let close: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(title).font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
            content
            if asks, let refusal = installer.refusal { warning(refusal) }
            Divider()
            HStack { buttons }
        }
        .padding(20)
        .frame(width: 460, alignment: .leading)
    }

    private var installer: RuntimeInstaller { model.installer }

    /// Before the install, a running recorder explains the disabled button.
    private var asks: Bool {
        ![.finish, .permissions, .done].contains(setup.page) && !installer.isInstalling
    }

    private var title: String {
        switch setup.page {
        case .start, .runtime:
            switch setup.kind {
            case .firstInstall: return "Set up Onoats"
            case .update: return "Update the runtime"
            case .addon: return "Install Whisper"
            case .reinstall: return "Reinstall the runtime"
            }
        case .storage: return "Where to keep recordings"
        case .speech: return "Speech to text"
        case .finish: return "Almost done"
        case .permissions: return "Microphone and sound"
        case .done: return "Onoats is ready"
        }
    }

    // MARK: Pages

    @ViewBuilder private var content: some View {
        switch setup.page {
        case .start: start
        case .storage: storage
        case .speech:
            if let choices = setup.choices {
                SttChoicesView(choices: choices, parts: setup.parts)
            }
            if let problem = setup.configProblem { warning(problem) }
        case .runtime: runtime
        case .finish: finish
        case .permissions:
            PermissionsView(permissions: model.permissions, micWarning: model.micAccessWarning, guide: guide)
        case .done: text("Click the Onoats icon in the menu bar to record.")
        }
    }

    @ViewBuilder private var start: some View {
        text(introduction)
        if setup.kind == .firstInstall, model.updates.isConfigured {
            caption("When enabled, app updates are checked daily while the updater is idle. "
                + "You can turn off automatic checks in Settings. Update checks and downloads use "
                + UpdateModel.hosts.joined(separator: ", ") + ".")
        }
        problem
    }

    private var introduction: String {
        switch setup.kind {
        case .firstInstall:
            return "Onoats records your microphone and the sound of your Mac and turns both into text. "
                + "It needs a few choices from you, then it installs its recorder."
        case .update:
            return "This version of the app needs a new version of its recorder. Your settings and recordings stay."
        case .addon:
            return "Whisper turns speech into text on this Mac. It needs an extra install."
        case .reinstall:
            return "The recorder does not fit this app or does not start. A new copy replaces it. "
                + "Your settings and recordings stay."
        }
    }

    @ViewBuilder private var storage: some View {
        text("Onoats keeps recordings and transcripts in this folder:")
        HStack {
            Text((setup.folder.path as NSString).abbreviatingWithTildeInPath)
                .font(.system(.callout, design: .monospaced))
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            Button("Change…") {
                if let folder = RecorderModel.askForDataDir(startingAt: setup.folder) { setup.folder = folder }
            }
        }
        caption("macOS can ask for permission if the folder is in Documents, Desktop, Downloads or iCloud Drive, or on another disk.")
    }

    @ViewBuilder private var runtime: some View {
        switch installer.state {
        case .needsConsent:
            ForEach(setup.consent, id: \.self) { text($0) }
        case .installing(let step):
            HStack(spacing: 10) {
                ProgressView().controlSize(.small)
                Text(step.message)
            }
            caption("This can take some minutes. You can close this window meanwhile.")
        default:
            problem
        }
    }

    @ViewBuilder private var problem: some View {
        if let problem = setup.configProblem { warning(problem) }
        switch installer.state {
        case .failed(let reason), .unsupported(let reason): warning(reason)
        default: EmptyView()
        }
    }

    @ViewBuilder private var finish: some View {
        text("The recorder is installed. If you close this window, a download goes on.")
        if !setup.finishing.isEmpty {
            SttChoicesView(choices: model.sttChoices, parts: setup.finishing)
        }
        if setup.offersModel {
            if model.checks.modelApplies {
                WhisperModelView(checks: model.checks, download: model.modelDownload)
                if model.checks.modelStatus != .downloaded {
                    caption("Whisper needs its model, about 1.6 GB, before you can record.")
                }
            } else {
                caption("Checking the Whisper model…")
            }
        }
    }

    // MARK: Buttons

    @ViewBuilder private var buttons: some View {
        switch setup.page {
        case .start:
            Spacer()
            Button("Not Now") {
                setup.cancel()
                close()
            }
            if case .unsupported = installer.state {
                EmptyView()
            } else {
                Button("Continue") { setup.next() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(installer.refusal != nil)
            }
        case .storage, .speech:
            Button("Back") { setup.back() }
            Spacer()
            Button("Continue") { setup.next() }
                .keyboardShortcut(.defaultAction)
                .disabled(installer.refusal != nil)
        case .runtime:
            switch installer.state {
            case .needsConsent:
                Button("Back") { setup.cancel() }
                Spacer()
                Button("Install") { installer.consent() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(installer.refusal != nil)
            case .installing:
                Spacer()
                Button("Cancel") { setup.cancel() }.disabled(!installer.canCancel)
            default:
                Button("Back") { setup.cancel() }
                Spacer()
                Button("Retry") { installer.retry() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(installer.refusal != nil)
            }
        case .finish:
            Spacer()
            Button("Continue") { setup.next() }.keyboardShortcut(.defaultAction)
        case .permissions:
            PermissionsButtons(permissions: model.permissions) { setup.next() }
        case .done:
            Spacer()
            Button("Close") { close() }.keyboardShortcut(.defaultAction)
        }
    }

    // MARK: Pieces

    private func text(_ text: String) -> some View {
        Text(text).fixedSize(horizontal: false, vertical: true)
    }
    private func caption(_ text: String) -> some View {
        Text(text).font(.caption).foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }
    private func warning(_ text: String) -> some View {
        Label(text, systemImage: "exclamationmark.triangle")
            .foregroundStyle(.orange)
            .fixedSize(horizontal: false, vertical: true)
    }
}

extension RuntimeInstallStep {
    var message: String {
        switch self {
        case .preparing, .checkingHelper: return "Preparing…"
        case .makingEnvironment: return "Downloading Python…"
        case .installingPackages: return "Downloading and installing packages…"
        case .installingOnoats: return "Installing the recorder…"
        case .verifying: return "Checking the install…"
        case .publishing: return "Finishing…"
        case .cancelling: return "Cancelling…"
        }
    }
}

/// What the panel offers when the app's own runtime needs something.
struct SetupAction: Equatable {
    let title: String
    /// Settings has the model's download; every other step is in the setup window.
    var opensSettings = false

    @MainActor
    init?(_ setup: SetupModel) {
        let model = setup.model
        switch model.startRefusal {
        case .installing: self.init(title: "Show Progress")
        case .testing: self.init(title: "Show the Test")
        case .notInstalled: self.init(title: setup.isActive ? "Continue Setup" : "Set Up Onoats")
        case .outdated: self.init(title: "Update the Runtime")
        case .needsAddon(.whisper): self.init(title: "Install Whisper")
        case .wrongVersion: self.init(title: "Reinstall")
        case .modelMissing: self.init(title: "Open Settings", opensSettings: true)
        case .checking, .updating: return nil
        case nil where setup.hasUnseenStep: self.init(title: "Continue Setup")
        case nil:
            guard model.deepgramKeyMissing else { return nil }
            self.init(title: "Open Settings", opensSettings: true)
        }
    }

    init(title: String, opensSettings: Bool = false) {
        (self.title, self.opensSettings) = (title, opensSettings)
    }
}

/// `installer.state` in words, for Diagnostics.
extension RuntimeInstallerState {
    var summary: String {
        switch self {
        case .unsupported: return "This Mac is not supported"
        case .notInstalled: return "Not installed"
        case .outdated: return "Made for another version of the app"
        case .needsAddon(.whisper): return "Whisper is not installed"
        case .ready: return "Ready"
        case .needsConsent: return "Waiting for your answer in the setup window"
        case .installing: return "Installing"
        case .failed(let reason): return "Failed: \(reason)"
        }
    }
}
