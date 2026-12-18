// onoats-capturer — shared helpers: logging, errors, exit codes, monotonic clock.
// Depends on no other Sources file: a test compiles it standalone with swiftc.
//
// Production capturer for AUDIO_SOURCE=socket (wire contract v1,
// docs/audio-socket-contract.md). Built from the recipe proven by the
// Pre-req spikes 3 + 4 (tree retired; preserved at the `spike-archive` tag —
// dev plan docs/dev_plans/20260609-feature-milestone-b-macos-capture-menubar.md).

import Foundation
import Darwin

/// Local wall-clock `HH:MM:SS.mmm`, the same clock the supervisor's own log
/// timestamps use, so a capturer line can be placed against `spawning capturer`.
func clockStamp() -> String {
    var tv = timeval()
    gettimeofday(&tv, nil)
    var secs = tv.tv_sec
    var parts = tm()
    localtime_r(&secs, &parts)
    return String(
        format: "%02d:%02d:%02d.%03d", Int(parts.tm_hour), Int(parts.tm_min),
        Int(parts.tm_sec), Int(tv.tv_usec) / 1000)
}

func logLine(_ s: String) {
    writeStderrLine("onoats-capturer: " + clockStamp() + " " + s)
}

/// Startup stage marks: elapsed seconds since the first mark (the "launched"
/// mark in main.swift, right after SIGPIPE is ignored; process start-up before
/// it is not counted), so one log shows where the Start-to-streaming time goes.
enum StartupClock {
    private static let launchNs = MonotonicClock.nowNanos()

    static func mark(_ stage: String) {
        let launch = launchNs  // force the lazy init BEFORE reading "now"
        let sec = Double(MonotonicClock.nowNanos() &- launch) / 1e9
        logLine("startup: \(stage) (+\(String(format: "%.2f", sec))s)")
    }
}

/// Machine-parseable event line for the supervisor's stderr reader
/// (docs/audio-socket-contract.md "Capturer event lines"). Format:
/// `ONOATS-EVENT <type> k=v …` — the prefix starts the line (no `onoats-capturer:`
/// prologue), values are single tokens except a trailing `hint=` field, which
/// consumes the rest of the line. One line per event; never multi-line.
func emitEvent(_ type: String, _ fields: String = "") {
    let line = "ONOATS-EVENT " + type + (fields.isEmpty ? "" : " " + fields)
    writeStderrLine(line)
}

/// The only stderr writer. The supervisor splits stderr on newlines and parses
/// any line that starts with the event prefix, and both log and event text can
/// carry coreaudiod strings (device name/UID) holding any character, so the
/// one-line guarantee is enforced here, not per caller.
///
/// A raw write(2), not FileHandle: with SIGPIPE ignored, a closed stderr pipe
/// makes FileHandle raise an Objective-C exception that aborts the process,
/// where write(2) just returns EPIPE and the line is dropped.
private func writeStderrLine(_ text: String) {
    let bytes = Array((singleLine(text) + "\n").utf8)
    var offset = 0
    while offset < bytes.count {
        let n = bytes[offset...].withUnsafeBytes { write(STDERR_FILENO, $0.baseAddress, $0.count) }
        if n > 0 {
            offset += n
        } else if n < 0 && errno == EINTR {
            continue
        } else {
            return
        }
    }
}

/// Replaces every C0/DEL/C1 control character (newline, CR, ESC, NEL, …) with
/// a space, so the text cannot start a second, forged line.
private func singleLine(_ text: String) -> String {
    var body = String.UnicodeScalarView()
    for scalar in text.unicodeScalars {
        let control = scalar.value < 0x20 || (0x7F...0x9F).contains(scalar.value)
        body.append(control ? " " : scalar)
    }
    return String(body)
}

struct CapturerError: Error, CustomStringConvertible {
    let message: String
    init(_ message: String) { self.message = message }
    var description: String { message }
}

/// Exit codes — the supervisor treats ANY capturer exit before the recorder ends
/// as fail-loud regardless of code, but distinct codes make the WARNING/ERROR
/// line diagnosable.
enum ExitCode {
    static let ok: Int32 = 0
    static let usage: Int32 = 2
    static let micDenied: Int32 = 10
    // Genuine AudioHardwareCreateProcessTap API failure (after the bounded
    // TapCreateRetry window) — NEVER a TCC denial: a denied tap succeeds and delivers zeros
    // (verified 2026-06-11), so denial's only observable is the zero-run
    // WARNING. The supervisor maps this to exit_reason "system-audio-failed".
    static let systemAudioFailed: Int32 = 11
    static let socketFailed: Int32 = 12
    static let captureFailed: Int32 = 13
    static let captureHeartbeatStalled: Int32 = 14
}

/// Process-lifetime first-terminal-event gate. The caller that receives true
/// owns teardown and its rc/reason; every later caller must leave that outcome
/// untouched. Kept separate from Teardown so both race orderings are directly
/// executable in the native harness.
final class TerminalAdmission {
    private let lock = NSLock()
    private var admitted = false

    func admit() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard !admitted else { return false }
        admitted = true
        return true
    }
}

/// Arm a process boundary that is independent of the thread performing ordered
/// Core Audio cleanup. The thread is intentionally not cancellable: successful
/// cleanup exits the process first; blocked cleanup is cut off with the same rc.
func armHardExit(rc: Int32, afterSeconds: Double) {
    Thread.detachNewThread {
        Thread.sleep(forTimeInterval: afterSeconds)
        Darwin._exit(rc)
    }
}

func fourCC(_ s: Int32) -> String {
    let n = UInt32(bitPattern: s)
    let chars = [
        UInt8((n >> 24) & 0xFF), UInt8((n >> 16) & 0xFF),
        UInt8((n >> 8) & 0xFF), UInt8(n & 0xFF),
    ]
    let printable = chars.allSatisfy { $0 >= 0x20 && $0 < 0x7F }
    let cc = printable ? " '" + String(bytes: chars, encoding: .ascii)! + "'" : ""
    return "\(s)\(cc)"
}

/// One capturer-wide monotonic clock. Both streams stamp captured_monotonic_ns
/// from mach host time via this single mapping (== CLOCK_UPTIME_RAW), so
/// me/them drift is measurable in one domain — never per-callback wall clocks.
enum MonotonicClock {
    private static let timebase: mach_timebase_info_data_t = {
        var tb = mach_timebase_info_data_t()
        mach_timebase_info(&tb)
        return tb
    }()

    static func nanos(fromHostTime hostTime: UInt64) -> UInt64 {
        hostTime &* UInt64(timebase.numer) / UInt64(timebase.denom)
    }

    static func nowNanos() -> UInt64 {
        nanos(fromHostTime: mach_absolute_time())
    }
}
