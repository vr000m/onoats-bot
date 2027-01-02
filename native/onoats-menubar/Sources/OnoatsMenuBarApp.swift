// Onoats menu-bar launcher (Phase 5b) — LSUIElement MenuBarExtra wrapping the
// `onoats` CLI. GUI launch makes Onoats.app the TCC responsible process, which
// is the entire reason this app exists (terminal launches attribute the mic +
// system-audio grants to the terminal and cost ~2-3 s of tap-creation dropout).
import SwiftUI

/// Every way to end the app runs the Quit of Settings: a log-out, Command-Q in the setup
/// window and AppleScript come here without it.
@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    static var model: RecorderModel?
    static var launch: LaunchState?
    private var updater: SparkleUpdater?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let model = Self.model { updater = SparkleUpdater(model: model.updates) }
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let model = Self.model, let launch = Self.launch else { return .terminateNow }
        let now = model.mayTerminate(quit: { launch.quitWhenReady($0) }, giveUp: { launch.cancelQuit() }) {
            sender.reply(toApplicationShouldTerminate: $0)
        }
        return now ? .terminateNow : .terminateLater
    }
}

@main
struct OnoatsMenuBarApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var model: RecorderModel
    @StateObject private var launch: LaunchState
    @StateObject private var setup: SetupModel

    init() {
        let model = RecorderModel()
        let launch = LaunchState()
        (AppDelegate.model, AppDelegate.launch) = (model, launch)
        _launch = StateObject(wrappedValue: launch)
        _model = StateObject(wrappedValue: model)
        _setup = StateObject(wrappedValue: Self.makeSetup(model))
    }

    private static func makeSetup(_ model: RecorderModel) -> SetupModel {
        let window = SetupWindow()
        weak var setup: SetupModel?
        // On the next turn, because the first call comes from inside `SetupModel.init`,
        // before the app has finished launching.
        let made = SetupModel(model: model) {
            DispatchQueue.main.async {
                if let setup { window.show(setup) }
            }
        }
        setup = made
        return made
    }

    var body: some Scene {
        MenuBarExtra {
            ControlPanelRoot(model: model, launch: launch, setup: setup)
        } label: {
            let status = MenuBarStatus(
                state: model.displayState, stopRequested: model.stopRequested,
                hasWarning: model.warning != nil, isRecovering: model.automaticRecoveryActive)
            Image(nsImage: status.image())
                .accessibilityLabel(status.accessibilityLabel)
        }
        .menuBarExtraStyle(.window)
    }
}

private enum PanelDestination {
    case recording
    case settings
}

struct ControlPanelRoot: View {
    @ObservedObject var model: RecorderModel
    @ObservedObject var launch: LaunchState
    @ObservedObject var setup: SetupModel
    @AppStorage("panelAppearance") private var appearance = PanelAppearance.system
    @Environment(\.dismiss) private var dismiss
    @State private var destination: PanelDestination = .recording

    var body: some View {
        Group {
            switch destination {
            case .recording:
                RecordingPanelView(model: model, launch: launch, setup: setup) {
                    destination = .settings
                }
            case .settings:
                SettingsPanelView(
                    model: model, launch: launch, appearance: $appearance,
                    testPermissions: { setup.openPermissions() }
                ) {
                    destination = .recording
                }
            }
        }
        .frame(width: 360)
        .modifier(PanelChrome(appearance: appearance))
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
