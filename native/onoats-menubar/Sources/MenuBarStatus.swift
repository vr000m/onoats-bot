import AppKit

/// The status item reflects the same recorder state as the open panel.
struct MenuBarStatus {
    private enum Glyph: String {
        case idle = "Idle"
        case busy = "Busy"
        case recording = "Recording"
        case warning = "Warning"
        case failed = "Failed"
    }

    private let glyph: Glyph
    private let stateLabel: String

    init(state: RecorderState, stopRequested: Bool, hasWarning: Bool, isRecovering: Bool) {
        switch state {
        case .stopped:
            (glyph, stateLabel) = (.idle, "no active recording")
        case .starting:
            (glyph, stateLabel) = (.busy, isRecovering ? "recovering recording" : "starting recording")
        case .running:
            if stopRequested {
                (glyph, stateLabel) = (.busy, "stopping recording")
            } else if hasWarning {
                (glyph, stateLabel) = (.warning, "recording with a warning")
            } else {
                (glyph, stateLabel) = (.recording, "recording")
            }
        case .stopping:
            (glyph, stateLabel) = (.busy, "stopping recording")
        case .failed:
            (glyph, stateLabel) = (.failed, "recording failed")
        }
    }

    var imageName: String { "OnoatsMenuBarTemplate\(glyph.rawValue)" }
    var accessibilityLabel: String { "Onoats, \(stateLabel)" }

    func image() -> NSImage {
        let resource = Bundle.main.image(forResource: imageName)
        let image = resource?.copy() as? NSImage
            ?? NSImage(systemSymbolName: "waveform.circle", accessibilityDescription: nil)
            ?? NSImage(size: NSSize(width: 18, height: 18))
        // MenuBarExtra forwards the NSImage to AppKit. Attach the description
        // there as well as on the SwiftUI label, including shared busy glyphs.
        image.accessibilityDescription = accessibilityLabel
        image.isTemplate = true
        return image
    }
}
