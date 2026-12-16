// Bounded schema parsing for recorder-owned status and PID records.
import Foundation

struct StatusRecord: Decodable {
    let schema: Int
    let pid: Int32
    let start_time: Double
    let audio_source: String
    let stt_label: String
    let running: Bool
    let last_rotation_time: Double?
    let last_error: String?
    let exit_reason: String?
    let supervisor_rc: Int?
    let warning: String?
    let mic_device: String?
    let system_device: String?
    let warning_at: Lenient<[String: Double]>?
    let stopped_at: Lenient<Double>?
}

/// Display metadata that never rejects the record it sits on: a wrongly typed
/// value decodes as `nil`, as Python's tolerant `read_status` drops it.
struct Lenient<T: Decodable>: Decodable {
    let value: T?

    init(from decoder: Decoder) throws {
        value = try? T(from: decoder)
    }
}

struct RecorderPidRecord {
    let pid: Int32
    let cmdline: String
    let startEpoch: Double
}

enum StatusRecordRead {
    case missingOrInvalid
    case unsupportedSchema
    case record(StatusRecord)
}

private let recorderAuthorityRecordMaxBytes = 65_536

@MainActor
enum RecorderRecordReader {
    static func status(
        under directory: URL, expectedSchema: Int, using ops: SystemOps
    ) -> StatusRecordRead {
        status(under: directory, expectedSchema: expectedSchema,
               read: { ops.readData(at: $0, maxBytes: $1) })
    }

    static func pid(under directory: URL, using ops: SystemOps) -> RecorderPidRecord? {
        pid(under: directory, read: { ops.readData(at: $0, maxBytes: $1) })
    }

    /// The parsing is pure; `read` is the bounded file read, so the lifecycle
    /// poll can run it off the main actor.
    nonisolated static func status(
        under directory: URL, expectedSchema: Int, read: (URL, Int) -> Data?
    ) -> StatusRecordRead {
        let url = directory.appendingPathComponent(".active/onoats.status.json")
        guard let data = read(url, recorderAuthorityRecordMaxBytes)
        else { return .missingOrInvalid }
        if let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let schema = object["schema"] as? Int,
           schema != expectedSchema {
            return .unsupportedSchema
        }
        guard let record = try? JSONDecoder().decode(StatusRecord.self, from: data) else {
            return .missingOrInvalid
        }
        return .record(record)
    }

    nonisolated static func pid(
        under directory: URL, read: (URL, Int) -> Data?
    ) -> RecorderPidRecord? {
        let url = directory.appendingPathComponent(".active/onoats.pid")
        guard let data = read(url, recorderAuthorityRecordMaxBytes),
              let text = String(data: data, encoding: .utf8) else { return nil }
        let lines = text.trimmingCharacters(in: .whitespacesAndNewlines)
            .components(separatedBy: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
        guard lines.count >= 2, lines[1] == "onoats-bot", let pid = Int32(lines[0]), pid > 0 else {
            return nil
        }
        return RecorderPidRecord(
            pid: pid,
            cmdline: lines.count >= 3 ? lines[2] : "",
            startEpoch: lines.count >= 4 ? (Double(lines[3]) ?? 0) : 0)
    }
}

/// Settings-footer caption naming the running app build, read from the bundle's
/// Info.plist (the release-pinned `CFBundleShortVersionString`). Pure so the
/// harness can pin it; a bundle without a version (a bare binary) reads "dev".
func appVersionLabel(info: [String: Any]?) -> String {
    func clean(_ key: String) -> String? {
        guard let text = (info?[key] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        return text
    }
    guard let version = clean("CFBundleShortVersionString") else { return "Onoats dev build" }
    if let build = clean("CFBundleVersion") { return "Onoats \(version) (build \(build))" }
    return "Onoats \(version)"
}
