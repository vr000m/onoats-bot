// Runs the level-only mode with stub sides, so that no permission prompt can appear.
//   level-mode-harness unit
//   level-mode-harness <mic> <system> <limit before> <limit after>
// where a side is a constant level, `refused`, `failed` or `blocks`.
import Foundation

private func require(_ condition: Bool, _ message: String) {
    if !condition {
        FileHandle.standardError.write(Data("FAIL: \(message)\n".utf8))
        exit(1)
    }
}

private func pcm(_ samples: [Int16]) -> Data { samples.withUnsafeBytes { Data($0) } }

private func unit() {
    let meter = LevelMeter()
    require(meter.take() == 0, "no audio is 0")
    meter.add(pcm([10, -3277, 5]))
    meter.add(pcm([100]))
    require(abs(meter.take() - 0.1) < 0.001, "the loudest sample, whatever its sign")
    require(meter.take() == 0, "a reading starts afresh")
    meter.add(pcm([Int16.min]))
    require(meter.take() == 1, "full scale is 1")
    meter.add(Data([1]))
    meter.add(Data())
    require(meter.take() == 0, "half a sample is none")

    let table: [(LevelSide, Double, LevelSide, Double, String)] = [
        (.running, 0, .running, 1, "LEVEL 0.0000 1.0000\n"),
        (.running, 0.00304, .running, 0.5, "LEVEL 0.0030 0.5000\n"),
        (.running, 1.5, .running, -1, "LEVEL 1.0000 0.0000\n"),
        (.refused, 0.5, .running, 0.25, "LEVEL refused 0.2500\n"),
        (.running, 0.25, .failed, 0.5, "LEVEL 0.2500 failed\n"),
    ]
    for (mic, a, system, b, expected) in table {
        let line = LevelMode.line(mic: mic, a, system: system, b)
        require(line == expected, "\(line) is not \(expected)")
    }
    print("PASS: level meter and lines")
}

private func side(_ name: String) -> LevelMode.Start {
    { meter in
        switch name {
        case "refused": return .refused
        case "failed": return .failed
        case "late":
            Thread.detachNewThread {
                sleep(1)
                while true {
                    meter.add(pcm([16384, 0]))
                    usleep(10_000)
                }
            }
            return .failed
        case "blocks":
            while true { sleep(1) }
        default:
            let sample = Int16(Double(name)! * 32767)
            Thread.detachNewThread {
                while true {
                    meter.add(pcm([sample, 0]))
                    usleep(10_000)
                }
            }
            return .running
        }
    }
}

@main
struct LevelModeHarness {
    static func main() {
        let arguments = CommandLine.arguments
        if arguments.count == 2 { return unit() }
        signal(SIGPIPE, SIG_IGN)
        let admission = TerminalAdmission()
        LevelMode(startMic: side(arguments[1]), startSystem: side(arguments[2])) { rc, reason in
            guard admission.admit() else { return }
            logLine(reason)
            exit(rc)
        }.run(beforeFirstLine: Double(arguments[3])!, afterFirstLine: Double(arguments[4])!)
    }
}
