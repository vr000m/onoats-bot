import AppKit
import Combine
import CoreAudio
import SwiftUI

struct SettingsPanelView: View {
    @ObservedObject var model: RecorderModel
    @ObservedObject var launch: LaunchState
    @Binding var appearance: PanelAppearance
    /// Opens the permissions step in the setup window.
    var testPermissions: (() -> Void)? = nil
    let goBack: () -> Void

    private enum Destination { case settings, diagnostics }
    private enum FocusTarget: Hashable {
        case back, appearance, login, loginItems, microphone, stt, dataDirectory, updateSwitch, checkUpdate
        case config, preview, diagnostics, openLog, logs, quit
    }

    @State private var destination: Destination = .settings
    @FocusState private var focus: FocusTarget?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            if destination == .settings { settings } else { diagnostics }
        }
        .padding(16)
        .groupBoxStyle(PanelGroupStyle())
        .controlSize(.small)
        .onAppear {
            focus = .back
            model.refreshAudioDevices()
            model.recheckCommandLine()
            launch.refreshLoginItem()
        }
        .background {
            PanelWindowActivity(onShow: launch.refreshLoginItem)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    private var header: some View {
        HStack(spacing: 9) {
            Button(action: backAction) { PanelIcon(name: "chevron.left") }
                .buttonStyle(.plain)
                .focused($focus, equals: .back)
                .accessibilityLabel(destination == .settings ? "Back to recording" : "Back to settings")
                .help(destination == .settings ? "Back to recording controls" : "Back to settings")
            Text(destination == .settings ? "Settings" : "Diagnostics")
                .font(.title3.weight(.semibold))
                .accessibilityAddTraits(.isHeader)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var settings: some View {
        VStack(alignment: .leading, spacing: 7) {
            general

            GroupBox("Audio") {
                panelRow("Microphone (Me)") {
                    if model.audioDevicesLoaded {
                        Picker("Microphone (Me)", selection: micSelection) {
                            ForEach(model.inputDevices) { device in
                                Text(device.name).tag(device.id)
                            }
                        }
                        .pickerStyle(.menu)
                        .labelsHidden()
                        .frame(maxWidth: 172, alignment: .trailing)
                        .focused($focus, equals: .microphone)
                    } else {
                        Text("Reading devices…")
                            .foregroundStyle(.secondary)
                    }
                }
                Divider()
                panelRow("System output (Them)") {
                    Text(model.outputDevice)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.trailing)
                }
                if let micWarning = model.micAccessWarning {
                    Label(micWarning, systemImage: "exclamationmark.triangle")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
                caption("Microphone changes set the macOS system default input")
                if let testPermissions {
                    Button("Test Microphone and Mac Sound…", action: testPermissions)
                        .disabled(model.permissions.refusal != nil)
                }
            }

            GroupBox("Speech to text") {
                SttChoicesView(choices: model.sttChoices, cliAvailable: model.cliAvailable)
                // Also after a pick of another service, or nothing could stop the download.
                if model.checks.modelApplies || model.modelDownload.state.isBusy {
                    Divider()
                    WhisperModelView(checks: model.checks, download: model.modelDownload)
                }
                appliesNextStart
                Divider()
                Button("Open config.toml", systemImage: "arrow.up.right") { model.openConfig() }
                    .labelStyle(TrailingIconLabelStyle())
                    .buttonStyle(.plain)
                    .focused($focus, equals: .config)
                    .help("Open endpoint settings in config.toml")
                if let failure = model.configWriteFailure {
                    Text(failure)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            GroupBox("Storage and privacy") {
                panelRow("Data Directory") {
                    Button("Change…") { model.chooseDataDir() }
                        .focused($focus, equals: .dataDirectory)
                        .accessibilityLabel("Change Data Directory")
                }
                Text(model.nextDataDirDisplay)
                    .font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                appliesNextStart
                Divider()
                panelRow("Show latest transcript preview", labelHiddenFromAccessibility: true) {
                    Toggle("Show latest transcript preview", isOn: Binding(
                        get: { model.transcriptPreviewEnabled },
                        set: { model.setTranscriptPreviewEnabled($0) }
                    ))
                    .toggleStyle(.switch)
                    .labelsHidden()
                    .focused($focus, equals: .preview)
                    .accessibilityHint("Off by default. Affects display only.")
                }
                caption("Transcript preview visibility updates immediately")
            }

            Button("Diagnostics", systemImage: "chevron.right") {
                destination = .diagnostics
                focus = .openLog
            }
            .labelStyle(TrailingIconLabelStyle())
            .buttonStyle(.plain)
            .focused($focus, equals: .diagnostics)
            .padding(.vertical, 3)

            Divider()
            HStack {
                Text(appVersionLabel(info: Bundle.main.infoDictionary))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                Spacer()
                Button(launch.isQuitPending ? "Waiting for Open at Login…" : quitLabel) {
                    model.quitApp(after: { launch.quitWhenReady($0) }, giveUp: { launch.cancelQuit() })
                }
                    .buttonStyle(.plain)
                    .focused($focus, equals: .quit)
                    .keyboardShortcut("q")
                    .disabled(launch.isQuitPending || model.isQuitting)
            }
        }
    }

    private var general: some View {
        GroupBox("General") {
            panelRow("Appearance") {
                Picker("Appearance", selection: $appearance) {
                    ForEach(PanelAppearance.allCases) { option in
                        Text(option.rawValue).tag(option)
                    }
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .focused($focus, equals: .appearance)
            }
            Divider()
            if let registered = launch.registration?.isRegistered {
                panelRow("Open at Login", labelHiddenFromAccessibility: true) {
                    Toggle("Open at Login", isOn: Binding(
                        get: { launch.registration?.isRegistered ?? registered },
                        set: { enabled in
                            if !model.isQuitting { launch.setOpenAtLogin(enabled) }
                        }
                    ))
                    .toggleStyle(.switch)
                    .labelsHidden()
                    .focused($focus, equals: .login)
                    .disabled(launch.loginItemBusy || model.isQuitting)
                }
            } else {
                panelRow("Open at Login") {
                    Text(launch.loginItemBusy ? "Checking…" : "Unavailable")
                        .foregroundStyle(.secondary)
                }
            }
            caption("Opens Onoats in the menu bar.")
            if let warning = launch.registration?.warning {
                Text(warning)
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if launch.registration?.requiresApproval == true {
                Button("Approve in Login Items…") { launch.openLoginItems() }
                    .focused($focus, equals: .loginItems)
            }
            if model.updates.isConfigured || model.updates.moveNotice != nil
                || model.updates.duplicateNotice != nil {
                Divider()
                appUpdates
            }
        }
    }

    private var appUpdates: some View {
        let updates = model.updates
        return VStack(alignment: .leading, spacing: 5) {
            if updates.isConfigured {
                panelRow("Check for app updates automatically", labelHiddenFromAccessibility: true) {
                    Toggle("Check for app updates automatically", isOn: Binding(
                        get: { updates.automaticChecks },
                        set: { updates.setAutomaticChecks($0) }
                    ))
                    .toggleStyle(.switch)
                    .labelsHidden()
                    .focused($focus, equals: .updateSwitch)
                    .disabled(updates.moveNotice != nil)
                }
                if let version = updates.offeredVersion {
                    caption("Onoats \(version) is available.")
                }
                Button(updates.offeredVersion == nil ? "Check for Updates…" : "View Update…") {
                    updates.checkForUpdates()
                }
                    .focused($focus, equals: .checkUpdate)
                    .disabled(!updates.canCheck)
                if let checked = updates.lastCheck {
                    caption("Last checked \(checked.formatted(date: .abbreviated, time: .shortened))")
                } else {
                    caption("App updates haven’t been checked yet.")
                }
            }
            if let move = updates.moveNotice { caption(move) }
            if let duplicate = updates.duplicateNotice { caption(duplicate) }
            if let blocker = model.updateRestartBlocker { caption(blocker) }
        }
    }

    private var diagnostics: some View {
        VStack(alignment: .leading, spacing: 7) {
            GroupBox("Logs") {
                if let started = model.mostRecentRunStartedAt {
                    caption("Most recent app-owned run: \(started.formatted(date: .abbreviated, time: .standard))")
                } else {
                    caption("No app-owned run in this launch")
                }
                HStack(spacing: 7) {
                    Button("Open Log") { model.openLog() }
                        .focused($focus, equals: .openLog)
                    Button("Show Logs Folder") { model.showLogsFolder() }
                        .focused($focus, equals: .logs)
                }
            }

            GroupBox("Command line") {
                diagnosticRow("CLI path", model.cliPath ?? "None")
                if let path = model.cliPath {
                    HStack {
                        Spacer(minLength: 0)
                        Button("Copy Path") { Self.copyForShell(path) }
                            .help("Copies the path in quotes, ready for Terminal")
                    }
                }
                Divider()
                diagnosticRow("Status", model.cliAvailable ? "Available" : "Missing or not executable")
                if model.cli?.kind != .explicit {
                    Divider()
                    diagnosticRow("App runtime", model.runtimeSummary)
                } else if !model.cliAvailable {
                    Text("Install the CLI with `make -C native install-cli`, or correct the cliPath preference.")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            GroupBox("Directories") {
                diagnosticRow("Active", model.activeDataDirDisplay ?? "None")
                Divider()
                diagnosticRow("Next recording", model.nextDataDirDisplay)
            }
        }
    }

    private func panelRow<Content: View>(
        _ title: String, labelHiddenFromAccessibility: Bool = false,
        @ViewBuilder content: () -> Content
    ) -> some View {
        HStack(spacing: 8) {
            Text(title)
                .layoutPriority(1)
                .accessibilityHidden(labelHiddenFromAccessibility)
            Spacer(minLength: 0)
            content()
        }
        .frame(minHeight: 21)
    }

    /// The app's own path has a space in it.
    private static func copyForShell(_ path: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(
            "'" + path.replacingOccurrences(of: "'", with: "'\\''") + "'", forType: .string)
    }

    private func diagnosticRow(_ label: String, _ value: String) -> some View {
        panelRow(label) {
            Text(value)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.trailing)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        .font(.caption)
    }

    private func caption(_ text: String) -> some View {
        Text(text)
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    /// Shown only while a recorder is up: with none, a change already holds for
    /// the next Start and the line would read as a pending change.
    @ViewBuilder private var appliesNextStart: some View {
        if model.state.showsRecorder {
            caption("Changes apply on next Start")
        }
    }

    private func backAction() {
        if destination == .diagnostics {
            destination = .settings
            focus = .diagnostics
        } else {
            goBack()
        }
    }

    private var quitLabel: String {
        if !model.updates.mayInstallOnExit, case .running(ours: true) = model.state {
            return "Stop & Quit Onoats"
        }
        return "Quit Onoats"
    }

    private var micSelection: Binding<AudioObjectID> {
        Binding(
            get: { model.defaultInputID },
            set: { id in
                if let device = model.inputDevices.first(where: { $0.id == id }) {
                    model.setMicDevice(device)
                }
            })
    }
}

/// MenuBarExtra can hide and reveal its window without remounting Settings.
private struct PanelWindowActivity: NSViewRepresentable {
    let onShow: @MainActor () -> Void

    func makeNSView(context: Context) -> Observer { Observer() }

    func updateNSView(_ view: Observer, context: Context) {
        view.onShow = onShow
    }

    final class Observer: NSView {
        var onShow: (@MainActor () -> Void)?
        private var activity: AnyCancellable?

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            activity = nil
            guard let window else { return }
            let center = NotificationCenter.default
            let revealed = center.publisher(
                for: NSWindow.didChangeOcclusionStateNotification, object: window
            ).filter { [weak window] _ in window?.occlusionState.contains(.visible) == true }
            activity = center.publisher(for: NSWindow.didBecomeKeyNotification, object: window)
                .merge(with: revealed)
                .receive(on: RunLoop.main)
                .sink { [weak self] _ in self?.onShow?() }
        }
    }
}

private struct TrailingIconLabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack {
            configuration.title.fontWeight(.medium)
            Spacer()
            configuration.icon.font(.caption).foregroundStyle(.secondary)
        }
        .contentShape(Rectangle())
    }
}
