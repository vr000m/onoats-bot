import SwiftUI

/// The window and inset groups use one set of neutral surfaces in each appearance.
struct PanelChrome: ViewModifier {
    @Environment(\.colorScheme) private var colorScheme

    func body(content: Content) -> some View {
        content
            .background(colorScheme == .dark
                ? Color(red: 0.149, green: 0.161, blue: 0.184)
                : Color(red: 0.969, green: 0.973, blue: 0.980))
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
