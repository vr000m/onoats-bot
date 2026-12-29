// The level-only mode (`--levels`): the app's permissions test. The app spawns it directly,
// so the prompts come from the binary that records. It has no socket, nonce or supervisor
// and saves and sends nothing; docs/audio-socket-contract.md does not cover it.
//
// Standard output: once both sides have answered, one line per 100 ms,
//   LEVEL <mic> <system>
// Each value is the loudest sample since the line before, 0.0000 to 1.0000, or one word:
// `refused` (microphone only: its permission is denied) or `failed` (that side could not
// start; a level follows if its sound comes later). The other side goes on. A refused system tap reads 0, because macOS does not say.
//
// Depends on Support.swift only: native/test_capturer_watchdog.sh runs it with a stub.

import Darwin
import Foundation

enum LevelSide: Equatable {
    case running, refused, failed
}

/// The loudest sample since the last `take`.
final class LevelMeter {
    private let lock = NSLock()
    private var peak = 0

    /// PCM16 in the machine's byte order, as both captures emit it.
    func add(_ pcm: Data) {
        var loudest = 0
        pcm.withUnsafeBytes { raw in
            for offset in stride(from: 0, to: raw.count - 1, by: 2) {
                loudest = max(loudest, abs(Int(raw.loadUnaligned(fromByteOffset: offset, as: Int16.self))))
            }
        }
        lock.lock()
        peak = max(peak, loudest)
        lock.unlock()
    }

    func take() -> Double {
        lock.lock()
        defer { lock.unlock() }
        let level = Double(peak) / 32768
        peak = 0
        return level
    }
}

final class LevelMode {
    static let flag = "--levels"
    static let intervalSec = 0.1
    /// Both end the mode whatever the app does. The first is longer than a prompt stayed
    /// open in the by-hand gate (77 s) together with the longest microphone start (110 s).
    static let limitBeforeFirstLineSec = 240.0
    static let limitAfterFirstLineSec = 30.0
    /// After the microphone's own start, for a bind that a slow `coreaudiod` holds up.
    static let micWaitSec = 45.0

    /// Starts one side, which feeds the meter from then on. Blocks while a prompt is open.
    typealias Start = (LevelMeter) -> LevelSide

    private let startMic: Start
    private let startSystem: Start
    /// Cleans up and ends the process. Only the first call counts.
    private let finish: (Int32, String) -> Void
    private let signalQueue = DispatchQueue(label: "onoats.levels.signals")
    private var signalSources: [DispatchSourceSignal] = []
    private var parentSource: DispatchSourceProcess?
    private let lock = NSLock()
    private var hasWritten = false

    init(startMic: @escaping Start, startSystem: @escaping Start, finish: @escaping (Int32, String) -> Void) {
        self.startMic = startMic
        self.startSystem = startSystem
        self.finish = finish
    }

    static func line(mic: LevelSide, _ micLevel: Double, system: LevelSide, _ systemLevel: Double) -> String {
        func field(_ side: LevelSide, _ level: Double) -> String {
            switch side {
            case .running: return String(format: "%.4f", min(max(level, 0), 1))
            case .refused: return "refused"
            case .failed: return "failed"
            }
        }
        return "LEVEL \(field(mic, micLevel)) \(field(system, systemLevel))\n"
    }

    /// Never returns; `finish` ends the process.
    func run(beforeFirstLine: Double = limitBeforeFirstLineSec, afterFirstLine: Double = limitAfterFirstLineSec) -> Never {
        // First of all: a prompt blocks the calls below, and a signal must still end the
        // mode cleanly then.
        for signalNumber in [SIGTERM, SIGINT] {
            signal(signalNumber, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: signalQueue)
            source.setEventHandler { [finish] in finish(ExitCode.ok, "signal \(signalNumber)") }
            source.resume()
            signalSources.append(source)
        }
        // A force-quit app cannot end it, and a blocked start writes nothing to a closed pipe.
        let parent = getppid()
        let source = DispatchSource.makeProcessSource(identifier: parent, eventMask: .exit, queue: signalQueue)
        source.setEventHandler { [finish] in finish(ExitCode.ok, "the app is gone") }
        source.resume()
        parentSource = source
        if parent == 1 || getppid() != parent {
            finish(ExitCode.ok, "the app is gone")
            while true { sleep(1) }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + beforeFirstLine) { [self] in
            lock.lock()
            let waiting = !hasWritten
            lock.unlock()
            if waiting { finish(ExitCode.captureFailed, "no level after \(Int(beforeFirstLine))s") }
        }

        let (micMeter, systemMeter) = (LevelMeter(), LevelMeter())
        // The microphone first: its start stalls once a process tap exists (main.swift).
        var mic = startMic(micMeter)
        let system = startSystem(systemMeter)

        lock.lock()
        hasWritten = true
        lock.unlock()
        DispatchQueue.global().asyncAfter(deadline: .now() + afterFirstLine) { [finish] in
            finish(ExitCode.ok, "\(Int(afterFirstLine))s are over")
        }
        _ = (micMeter.take(), systemMeter.take())
        var next = MonotonicClock.nowNanos()
        while true {
            next += UInt64(Self.intervalSec * 1e9)
            let now = MonotonicClock.nowNanos()
            // After a pause, go on from now: no burst of lines for the time that was missed.
            if next > now { usleep(UInt32((next - now) / 1000)) } else { next = now }
            let micLevel = micMeter.take()
            // It started after the wait for it was over. Until then its silence reads 0.
            if mic == .failed, micLevel > 0 { mic = .running }
            let line = Self.line(mic: mic, micLevel, system: system, systemMeter.take())
            if !Self.write(line) {
                finish(ExitCode.socketFailed, "standard output is closed")
                while true { sleep(1) }  // another end won; it exits the process
            }
        }
    }

    private static func write(_ line: String) -> Bool {
        let bytes = Array(line.utf8)
        var offset = 0
        while offset < bytes.count {
            let n = bytes[offset...].withUnsafeBytes { Darwin.write(STDOUT_FILENO, $0.baseAddress, $0.count) }
            if n > 0 { offset += n } else if n < 0, errno == EINTR { continue } else { return false }
        }
        return true
    }
}
