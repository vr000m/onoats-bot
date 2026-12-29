// The permissions step: ask, test, and a small panel beside System Settings that says which
// switch to turn on. `PermissionsModel` runs the test.
import AppKit
import SwiftUI

struct PermissionsView: View {
    @ObservedObject var permissions: PermissionsModel
    /// Set when a policy or the user turned the microphone off.
    let micWarning: String?
    /// The window's, which closes it too: closing a window runs no `onDisappear`.
    let guide: PermissionGuide

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            switch permissions.phase {
            case .ask:
                text("Onoats needs your permission twice: for the microphone, and for the sound of your Mac, "
                    + "which is the other side of a call. macOS asks you for both.")
                text("Then Onoats listens for a few seconds and plays a short sound. Say something meanwhile. "
                    + "Nothing is saved.")
            case .waiting:
                HStack(spacing: 10) {
                    ProgressView().controlSize(.small)
                    Text("Waiting for your answer…")
                }
                text("macOS can show two questions. Allow both. If you see none, the microphone is still starting.")
            case .testing:
                text("Say something…")
                meters
            case .done:
                meters
                if permissions.passed {
                    Label("Both sides work.", systemImage: "checkmark.circle").foregroundStyle(.green)
                } else {
                    advice
                }
            case .failed(let reason):
                warning(reason)
            }
            if !permissions.isRunning, let refusal = permissions.refusal { warning(refusal) }
        }
        .onChange(of: permissions.isRunning) { _, isRunning in if isRunning { guide.close() } }
        .onDisappear { guide.close() }
    }

    private var meters: some View {
        Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
            meter("Microphone", permissions.mic)
            meter("Mac sound", permissions.system)
        }
    }

    private func meter(_ name: String, _ side: PermissionsModel.Side) -> some View {
        GridRow {
            Text(name)
            // The square root shows speech, which is far below full scale.
            ProgressView(value: permissions.phase == .testing ? side.level.squareRoot() : 0)
                .accessibilityLabel(name)
            Text(verdict(side))
                .font(.caption)
                .foregroundStyle(side.verdict == .heard ? Color.green : .secondary)
        }
    }

    private func verdict(_ side: PermissionsModel.Side) -> String {
        switch side.verdict {
        case .heard: return "Heard"
        case .silent: return permissions.phase == .testing ? "Listening" : "Silent"
        case .refused: return "Not allowed"
        case .failed: return "Did not start"
        }
    }

    @ViewBuilder private var advice: some View {
        switch permissions.mic.verdict {
        case .heard: EmptyView()
        case .refused:
            // The app's own reading can lag behind an answer given a moment ago.
            warning(micWarning ?? RecorderModel.micAccessWarningText)
            settings(.microphone)
        case .silent:
            warning("Onoats did not hear your microphone. Speak during the test, and check which microphone is chosen in Settings.")
            settings(.microphone)
        case .failed: warning("The microphone did not start. Check that one is connected.")
        }
        switch permissions.system.verdict {
        case .heard, .refused: EmptyView()
        case .silent:
            warning("Onoats did not hear the sound of your Mac.")
            settings(.systemAudio)
        case .failed: warning("The capture of your Mac's sound did not start.")
        }
        if permissions.misses > 1 {
            text("Still nothing after you changed a switch? Quit Onoats, open it again and repeat the test in Settings.")
        }
    }

    private func settings(_ side: PermissionGuide.Side) -> some View {
        Button("Open System Settings") { guide.show(side) { permissions.start() } }
    }
    private func text(_ text: String) -> some View {
        Text(text).fixedSize(horizontal: false, vertical: true)
    }
    private func warning(_ text: String) -> some View {
        Label(text, systemImage: "exclamationmark.triangle")
            .foregroundStyle(.orange)
            .fixedSize(horizontal: false, vertical: true)
    }
}

/// The window's buttons for the step.
struct PermissionsButtons: View {
    @ObservedObject var permissions: PermissionsModel
    let next: () -> Void

    var body: some View {
        if permissions.passed {
            Spacer()
            Button("Continue", action: next).keyboardShortcut(.defaultAction)
        } else {
            Button("Skip", action: next)
            Spacer()
            Button(permissions.phase == .ask ? "Allow access" : "Test again") { permissions.start() }
                .keyboardShortcut(.defaultAction)
                .disabled(permissions.isRunning || permissions.refusal != nil)
        }
    }
}

/// The small panel that stays on top beside System Settings.
@MainActor
final class PermissionGuide {
    enum Side { case microphone, systemAudio }
    private var panel: NSPanel?
    var openPage: (URL) -> Void = { NSWorkspace.shared.open($0) }
    var isShown: Bool { panel?.isVisible == true }

    func show(_ side: Side, testAgain: @escaping () -> Void) {
        close()
        let page = side == .microphone ? PermissionsModel.microphonePage : PermissionsModel.systemAudioPage
        if let url = URL(string: page) { openPage(url) }
        let host = contentSizedHost(PermissionGuideView(side: side) { [weak self] in
            self?.close()
            testAgain()
        })
        let panel = NSPanel(contentViewController: host)
        panel.styleMask = [.titled, .closable, .utilityWindow, .nonactivatingPanel]
        panel.title = "Onoats"
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.layoutIfNeeded()
        if let area = NSScreen.main?.visibleFrame {
            panel.setFrameTopLeftPoint(NSPoint(x: area.maxX - panel.frame.width - 20, y: area.maxY - 20))
        }
        panel.orderFrontRegardless()
        self.panel = panel
    }

    func close() {
        panel?.close()
        panel = nil
    }
}

struct PermissionGuideView: View {
    let side: PermissionGuide.Side
    let testAgain: () -> Void

    private var icon: some View {
        Image(nsImage: NSWorkspace.shared.icon(forFile: Bundle.main.bundlePath))
            .resizable().frame(width: 40, height: 40)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 10) {
                if side == .systemAudio {
                    icon.onDrag { NSItemProvider(object: Bundle.main.bundleURL as NSURL) }
                        .help("Drag this into the list")
                } else {
                    icon
                }
                Text(instruction).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Spacer()
                Button("Test again", action: testAgain).keyboardShortcut(.defaultAction)
            }
        }
        .padding(14)
        .frame(width: 300)
    }

    /// Seen on macOS 27: a changed switch makes macOS offer this, and the test is gone after it.
    private static let reopen =
        " If macOS asks, choose “Quit & Reopen”, then test again from Onoats’ Settings."

    private var instruction: String {
        switch side {
        case .microphone:
            return "Turn on Onoats in this list. If you see two rows, take the one with this icon."
                + Self.reopen
        case .systemAudio:
            return "Under “System Audio Recording Only”, turn on Onoats. If you see two rows, take the one "
                + "with this icon. If there is none, drag this icon into the list." + Self.reopen
        }
    }
}
