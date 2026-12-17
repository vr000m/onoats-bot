// Run from the repository root: swift assets/brand/render_menu_bar_badges.swift
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let resources = URL(fileURLWithPath: "native/onoats-menubar/Resources", isDirectory: true)
let prefix = "OnoatsMenuBarTemplate"
let center = CGPoint(x: 14.75, y: 14.875)
let diameter: CGFloat = 5.75
let black = CGColor(gray: 0, alpha: 1)

enum Badge: String, CaseIterable {
    case busy = "Busy"
    case recording = "Recording"
    case warning = "Warning"
    case failed = "Failed"

    func draw(in context: CGContext) {
        let circle = CGRect(x: center.x - diameter / 2, y: center.y - diameter / 2,
                            width: diameter, height: diameter)
        context.setFillColor(black)
        context.setStrokeColor(black)

        switch self {
        case .busy:
            let stroke: CGFloat = 1.25
            context.setLineWidth(stroke)
            context.strokeEllipse(in: circle.insetBy(dx: stroke / 2, dy: stroke / 2))
        case .recording:
            context.fillEllipse(in: circle)
        case .warning:
            context.move(to: CGPoint(x: center.x, y: 11.5))
            context.addLine(to: CGPoint(x: 17.75, y: 17.25))
            context.addLine(to: CGPoint(x: 11.25, y: 17.25))
            context.closePath()
            context.fillPath()
        case .failed:
            context.setLineWidth(1.4)
            context.setLineCap(.round)
            context.move(to: CGPoint(x: 12.75, y: 12.75))
            context.addLine(to: CGPoint(x: 16.75, y: 16.75))
            context.move(to: CGPoint(x: 16.75, y: 12.75))
            context.addLine(to: CGPoint(x: 12.75, y: 16.75))
            context.strokePath()
        }
    }
}

for scale in [1, 2] {
    let size = 18 * scale
    let suffix = scale == 1 ? ".png" : "@2x.png"
    let idleURL = resources.appendingPathComponent(prefix + "Idle" + suffix)
    guard let source = CGImageSourceCreateWithURL(idleURL as CFURL, nil),
          let idle = CGImageSourceCreateImageAtIndex(source, 0, nil),
          idle.width == size, idle.height == size else {
        fatalError("Expected a \(size)-pixel idle template at \(idleURL.path)")
    }

    for badge in Badge.allCases {
        guard let context = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8,
                                      bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
            fatalError("Could not create the badge canvas")
        }
        context.draw(idle, in: CGRect(x: 0, y: 0, width: size, height: size))
        context.translateBy(x: 0, y: CGFloat(size))
        context.scaleBy(x: CGFloat(scale), y: -CGFloat(scale))
        badge.draw(in: context)

        let url = resources.appendingPathComponent(prefix + badge.rawValue + suffix)
        let png = NSMutableData()
        guard let image = context.makeImage(),
              let writer = CGImageDestinationCreateWithData(png, UTType.png.identifier as CFString, 1, nil) else {
            fatalError("Could not encode \(url.lastPathComponent)")
        }
        CGImageDestinationAddImage(writer, image, nil)
        guard CGImageDestinationFinalize(writer) else {
            fatalError("Could not encode \(url.lastPathComponent)")
        }
        try (png as Data).write(to: url, options: .atomic)
    }
}
