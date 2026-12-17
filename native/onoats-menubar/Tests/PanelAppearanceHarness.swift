import AppKit
import SwiftUI

@MainActor
private final class AppearanceState: ObservableObject {
    @Published var selection: PanelAppearance = .system
    @Published var inherited: ColorScheme = .light
    var observed: ColorScheme?
}

private struct AppearanceProbe: View {
    @Environment(\.colorScheme) private var scheme
    let state: AppearanceState

    var body: some View {
        Color.clear
            .onChange(of: scheme, initial: true) { _, current in
                state.observed = current
            }
    }
}

private struct HostedPanel: View {
    @ObservedObject var state: AppearanceState

    var body: some View {
        AppearanceProbe(state: state)
            .modifier(PanelChrome(appearance: state.selection))
            .environment(\.colorScheme, state.inherited)
            .frame(width: 160, height: 80)
    }
}

@main
@MainActor
struct PanelAppearanceHarness {
    static func main() async throws {
        NSApplication.shared.setActivationPolicy(.prohibited)
        let state = AppearanceState()
        let host = NSHostingView(rootView: HostedPanel(state: state))
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 160, height: 80),
            styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = host

        // Keep the same hosting window throughout. Check an opposite override
        // against each inherited scheme, then return to System.
        let cases: [(selection: PanelAppearance, inherited: ColorScheme, expected: ColorScheme)] = [
            (.system, .light, .light),
            (.dark, .light, .dark),
            (.light, .light, .light),
            (.light, .dark, .light),
            (.system, .dark, .dark),
            (.light, .dark, .light),
            (.dark, .dark, .dark),
            (.system, .dark, .dark),
            (.system, .light, .light),
        ]
        for test in cases {
            state.selection = test.selection
            state.inherited = test.inherited
            try await Task.sleep(for: .milliseconds(120))
            guard state.observed == test.expected else {
                let actual = String(describing: state.observed)
                print("Selection \(test.selection) on \(test.inherited): expected \(test.expected), observed \(actual)")
                exit(1)
            }
        }
        print("PanelAppearanceHarness: all \(cases.count) live appearance checks passed")
    }
}
