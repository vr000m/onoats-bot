// Onoats menu-bar launcher (Phase 5b) — LSUIElement MenuBarExtra wrapping the
// `onoats` CLI. GUI launch makes Onoats.app the TCC responsible process, which
// is the entire reason this app exists (terminal launches attribute the mic +
// system-audio grants to the terminal and cost ~2-3 s of tap-creation dropout).
import AppKit
import ServiceManagement
import SwiftUI

/// Owns login-item registration for the lifetime of the app. All Service
/// Management reads and mutations run off the main actor, one at a time.
@MainActor
final class LaunchState: ObservableObject {
    private static let systemRegistrationKey = "usesSystemLoginItemRegistration"

    @Published private(set) var registration: LoginItemManager.Registration?
    @Published private(set) var loginItemBusy = true

    var loginItemHint: String? {
        registration?.warning ?? (registration?.requiresApproval == true
            ? "Approve Onoats in System Settings → Login Items" : nil)
    }

    init() {
        let usesSystemRegistration = UserDefaults.standard.bool(forKey: Self.systemRegistrationKey)
        Task.detached { [weak self] in
            let result = LoginItemManager.sync(usesSystemRegistration: usesSystemRegistration)
            await self?.applyRegistration(result)
        }
    }

    func refreshLoginItem() {
        guard !loginItemBusy else { return }
        let warning = registration?.warning
        loginItemBusy = true
        Task.detached { [weak self] in
            let result = LoginItemManager.current(warning: warning)
            await self?.applyRegistration(result)
        }
    }

    func setOpenAtLogin(_ enabled: Bool) {
        guard !loginItemBusy else { return }
        loginItemBusy = true
        Task.detached { [weak self] in
            let result = LoginItemManager.setEnabled(enabled)
            await self?.applyRegistration(result, saveSystemOwnership: result.warning == nil)
        }
    }

    func openLoginItems() {
        SMAppService.openSystemSettingsLoginItems()
    }

    private func applyRegistration(
        _ result: LoginItemManager.Registration, saveSystemOwnership: Bool = false
    ) {
        if saveSystemOwnership {
            UserDefaults.standard.set(true, forKey: Self.systemRegistrationKey)
        }
        registration = result
        loginItemBusy = false
    }
}

@main
struct OnoatsMenuBarApp: App {
    @StateObject private var model = RecorderModel()
    @StateObject private var launch = LaunchState()

    var body: some Scene {
        MenuBarExtra {
            ControlPanelRoot(model: model, launch: launch)
        } label: {
            Image(nsImage: menuImage)
                .accessibilityLabel("Onoats")
        }
        .menuBarExtraStyle(.window)
    }

    private var menuImageName: String {
        switch model.displayState {
        // A live capture warning (all-zero input — likely a denied grant or a
        // muted mic) changes the icon so the anomaly is visible without
        // opening the menu. Warning, not failure: the session keeps running.
        case .running:
            // An external stop in flight reuses the draining glyph so the icon
            // tracks the menu's "stopping…" affordance.
            if model.stopRequested { return "OnoatsMenuBarTemplateBusy" }
            return model.warning == nil
                ? "OnoatsMenuBarTemplateRecording"
                : "OnoatsMenuBarTemplateWarning"
        case .starting, .stopping: return "OnoatsMenuBarTemplateBusy"
        case .failed: return "OnoatsMenuBarTemplateFailed"
        case .stopped: return "OnoatsMenuBarTemplateIdle"
        }
    }

    /// AppKit template rendering adapts the pre-rendered monochrome glyph to
    /// light and dark menu bars. Recorder state is carried by shape, not tint.
    private var menuImage: NSImage {
        guard let image = Bundle.main.image(forResource: menuImageName) else {
            let fallback = NSImage(
                systemSymbolName: "waveform.circle",
                accessibilityDescription: "Onoats"
            ) ?? NSImage(size: NSSize(width: 18, height: 18))
            fallback.isTemplate = true
            return fallback
        }
        image.isTemplate = true
        return image
    }
}

enum PanelAppearance: String, CaseIterable, Identifiable {
    case system = "System", light = "Light", dark = "Dark"

    var id: Self { self }

    var colorScheme: ColorScheme? {
        switch self {
        case .system: return nil
        case .light: return .light
        case .dark: return .dark
        }
    }
}

private enum PanelDestination {
    case recording
    case settings
}

struct ControlPanelRoot: View {
    @ObservedObject var model: RecorderModel
    @ObservedObject var launch: LaunchState
    @AppStorage("panelAppearance") private var appearance = PanelAppearance.system
    @Environment(\.dismiss) private var dismiss
    @State private var destination: PanelDestination = .recording

    var body: some View {
        Group {
            switch destination {
            case .recording:
                RecordingPanelView(model: model, launch: launch) {
                    destination = .settings
                }
            case .settings:
                SettingsPanelView(model: model, launch: launch, appearance: $appearance) {
                    destination = .recording
                }
            }
        }
        .frame(width: 360)
        .modifier(PanelChrome())
        .preferredColorScheme(appearance.colorScheme)
        .onExitCommand { dismiss() }
    }
}

/// Break one status-hint string into the caption lines the menu renders.
///
/// The one rendering policy for every long, delimiter-joined hint this menu
/// shows, not just the schema-v2 `warning` field. It used to live inline in
/// the `warning` branch alone, so `loginItemHint` — added later, built by
/// `LoginItemManager` with the same `" — "` clause delimiter and carrying
/// unbounded text (a user-edited `config.toml` value,
/// `error.localizedDescription`) — rendered as a single unwrapped item and
/// stretched the whole menu, which is the exact problem the `warning` split
/// exists to prevent. Two producers of the same string shape must not get
/// opposite rendering because only one call site knew the rule.
///
/// `status.set_warning_branch` can merge SEVERAL branches
/// (mic/system/stt/stt-mic/stt-system) into one string, `"; "`-joined per
/// `status.format_warning_branch`, so the outer split comes first and breaks
/// per-branch entries apart; the inner `" — "` split then breaks each entry's
/// own em-dash clauses. Native menu items render one line and never wrap, and
/// a single hint can be ~200 chars (observed live, 2026-06-11).
///
/// The `"; "` literal here is under the lockstep convention documented in
/// `status.py`'s header and checked by `tests/test_status_file.py::
/// test_swift_menu_bar_splits_on_the_documented_warning_delimiter`, which
/// reads this source. The parameter is named `warning` because that test
/// matches the split structurally, against that name.
func hintCaptionLines(_ warning: String) -> [String] {
    return warning
        .components(separatedBy: "; ")
        .flatMap { $0.components(separatedBy: " — ") }
}
