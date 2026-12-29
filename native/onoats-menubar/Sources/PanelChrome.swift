import AppKit
import SwiftUI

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

/// The window and inset groups use one set of neutral surfaces in each appearance.
struct PanelChrome: ViewModifier {
    let appearance: PanelAppearance
    @Environment(\.colorScheme) private var inheritedColorScheme

    func body(content: Content) -> some View {
        // The menu-bar host can supply its own scheme. Apply the override to
        // the open panel's view hierarchy and inherit the host's value in System.
        let colorScheme = appearance.colorScheme ?? inheritedColorScheme
        return content
            .background(colorScheme == .dark
                ? Color(red: 0.149, green: 0.161, blue: 0.184)
                : Color(red: 0.969, green: 0.973, blue: 0.980))
            .environment(\.colorScheme, colorScheme)
    }
}

struct PanelGroupStyle: GroupBoxStyle {
    @Environment(\.colorScheme) private var colorScheme

    func makeBody(configuration: Configuration) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            configuration.label
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
                .accessibilityAddTraits(.isHeader)
            configuration.content
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            colorScheme == .dark
                ? Color(red: 0.192, green: 0.208, blue: 0.239)
                : Color(red: 0.929, green: 0.941, blue: 0.961),
            in: RoundedRectangle(cornerRadius: 8))
    }
}

struct PanelIcon: View {
    let name: String

    var body: some View {
        Image(systemName: name)
            .font(.system(size: 13, weight: .medium))
            .frame(width: 28, height: 28)
            .foregroundStyle(.primary)
            .background(.quaternary, in: RoundedRectangle(cornerRadius: 7))
            .accessibilityHidden(true)
    }
}

struct PanelActionStyle: ButtonStyle {
    enum Action { case start, stop }

    let action: Action
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.isFocused) private var isFocused

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.callout.weight(.semibold))
            .padding(.horizontal, 12)
            .frame(minHeight: 32)
            .foregroundStyle(isEnabled ? ink : Color.secondary)
            .background(isEnabled ? fill : Color.primary.opacity(0.08),
                        in: RoundedRectangle(cornerRadius: 7))
            .overlay {
                if isEnabled && isFocused {
                    RoundedRectangle(cornerRadius: 8)
                        .strokeBorder(Color.accentColor, lineWidth: 2)
                        .padding(-3)
                        .accessibilityHidden(true)
                }
            }
            .contentShape(RoundedRectangle(cornerRadius: 7))
            .opacity(configuration.isPressed ? 0.78 : 1)
    }

    private var fill: Color {
        switch (action, colorScheme) {
        case (.start, .dark): return Color(red: 0.60, green: 0.75, blue: 1)
        case (.start, _): return Color(red: 0.16, green: 0.39, blue: 0.74)
        case (.stop, .dark): return Color(red: 0.31, green: 0.19, blue: 0.22)
        case (.stop, _): return Color(red: 0.96, green: 0.90, blue: 0.90)
        }
    }

    private var ink: Color {
        switch (action, colorScheme) {
        case (.start, .dark): return Color(red: 0.08, green: 0.15, blue: 0.23)
        case (.start, _): return .white
        case (.stop, .dark): return Color(red: 1, green: 0.71, blue: 0.74)
        case (.stop, _): return Color(red: 0.61, green: 0.19, blue: 0.23)
        }
    }
}

/// Hosts a view whose window takes the view's own size.
///
/// AppKit must not size the window from the view (`sizingOptions`): it then resizes the
/// window inside a layout pass, SwiftUI answers with a request for another pass, and
/// AppKit throws (macOS 27, seen when the setup window opened). So the view reports its
/// size, and the window is resized on the next turn of the main queue.
@MainActor
func contentSizedHost<Content: View>(_ content: Content) -> NSViewController {
    weak var view: NSView?
    let host = NSHostingController(rootView: content.fixedSize().background(GeometryReader { area in
        let size = area.size
        Color.clear
            .onAppear { DispatchQueue.main.async { view?.window?.fitContent(size) } }
            .onChange(of: size) { _, new in DispatchQueue.main.async { view?.window?.fitContent(new) } }
    }))
    host.sizingOptions = []
    view = host.view
    host.view.setFrameSize(NSWindow.wholePoints(host.sizeThatFits(in: NSSize(width: 10_000, height: 10_000))))
    return host
}

private extension NSWindow {
    static func wholePoints(_ size: NSSize) -> NSSize {
        NSSize(width: size.width.rounded(.up), height: size.height.rounded(.up))
    }

    /// The title bar stays where it is.
    func fitContent(_ content: NSSize) {
        let size = frameRect(forContentRect: NSRect(origin: .zero, size: Self.wholePoints(content))).size
        guard size != frame.size else { return }
        setFrame(NSRect(origin: NSPoint(x: frame.minX, y: frame.maxY - size.height), size: size), display: true)
    }
}

/// One view at its own height, up to a limit. A `ScrollView` takes all the height it is
/// offered, so in the panel a one-line notice stood in a box for eight. This asks for the
/// content's height in the layout pass itself, so no second pass resizes the panel.
struct CappedHeight: Layout {
    let limit: CGFloat

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard let content = subviews.first else { return .zero }
        let size = content.sizeThatFits(ProposedViewSize(width: proposal.width, height: nil))
        return CGSize(width: proposal.width ?? size.width, height: min(size.height, limit))
    }

    func placeSubviews(
        in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()
    ) {
        subviews.first?.place(at: bounds.origin, proposal: ProposedViewSize(bounds.size))
    }
}
