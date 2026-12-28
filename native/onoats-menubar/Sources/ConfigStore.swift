// Read + surgically write the same config.toml the
// Python CLI reads, so GUI settings and terminal sessions can never diverge.
//
// The writer is deliberately a single-key line editor, not a TOML serializer:
// it replaces (or inserts) exactly one `key = "value"` line and leaves every
// other line — comments included — byte-identical. Values are written
// double-quoted. Env vars still override at runtime (env > config.toml >
// default), but a GUI app sees no shell env, so for GUI starts config.toml is
// effectively authoritative.
//
// TOML SUBSET CONTRACT (deliberately narrower than tomllib — no TOML library
// ships with a plain-swiftc build). This editor only reads/writes:
//   - `[section]` headers (whitespace-tolerant), `key = "basic string"` pairs
//     with `\\` / `\"` escapes, the same pair as a bare dotted key at the top
//     of the file (`section.key = "…"`), and `#` comments (whole-line and
//     trailing, after a header too).
// It does NOT understand literal strings ('…'), multi-line strings, quoted
// keys, arrays, or non-string scalars, and it refuses to edit a section
// written as an inline table (`section = { … }`). Keys it manages must
// stay plain basic strings. tomllib accepts a superset, so a hand-edited
// fancy value for a GUI-managed key reads back wrong here (readValue returns
// the raw right-hand side) while the Python side parses it fine — keep
// GUI-managed keys ([stt].service, [stt].ws_host, [stt].ws_port, [stt].language,
// [stt].diarization, [storage].data_dir) plain. CRLF files are
// tolerated: line scanning strips a trailing \r, untouched lines keep their
// original bytes (CRLF verbatim), and the one edited/inserted line is written
// with LF — tomllib accepts the mixed-ending result. The round-trip subset is
// parity-checked by tests/test_native_contract_parity.py.
import Foundation

struct ConfigEdit: Equatable {
    let section: String
    let key: String
    let value: String
}

struct ConfigWriteError: Error, CustomStringConvertible {
    let description: String
}

enum ConfigStore {
    static var configURL: URL {
        configBase(environment: ProcessInfo.processInfo.environment)
            .appendingPathComponent("onoats/config.toml")
    }

    /// Matches Python's XDG_CONFIG_HOME resolution. Resolve relative paths
    /// here so helpers can use the same config from their own working directory.
    static func configBase(environment: [String: String], home: String = NSHomeDirectory()) -> URL {
        let recorderHome = environment["HOME"] ?? home
        let raw = (environment["XDG_CONFIG_HOME"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if raw.isEmpty {
            return URL(fileURLWithPath: recorderHome, isDirectory: true)
                .appendingPathComponent(".config", isDirectory: true)
        }
        let expanded = raw == "~" || raw.hasPrefix("~/")
            ? recorderHome + raw.dropFirst() : (raw as NSString).expandingTildeInPath
        return URL(fileURLWithPath: expanded, isDirectory: true)
    }

    /// Largest config.toml this editor will read. The file is a handful of
    /// short `key = "value"` lines; anything bigger is not a config this
    /// editor understands, and reading it would stall the main actor.
    static let maxConfigBytes = 1 << 20

    /// Outcome of one bounded read. `unreadable` (non-regular file, oversized,
    /// invalid UTF-8, I/O error) is deliberately distinct from `absent`: the
    /// writer must never treat a file it could not read as an empty one, or it
    /// would replace the user's whole config with a single key.
    enum ConfigText {
        case absent
        case unreadable
        case text(String)
    }

    /// Bounded read of the config: opens non-blocking (a FIFO cannot hang the
    /// caller), requires a regular file once opened, and never reads past
    /// `maxConfigBytes`. Symlinks are followed on purpose: dotfile managers
    /// commonly link config.toml, and the Python reader follows them too.
    static func readConfigText(at url: URL = configURL) -> ConfigText {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NONBLOCK | O_CLOEXEC)
        guard descriptor >= 0 else { return errno == ENOENT ? .absent : .unreadable }
        defer { Darwin.close(descriptor) }
        var metadata = Darwin.stat()
        guard Darwin.fstat(descriptor, &metadata) == 0,
            metadata.st_mode & S_IFMT == S_IFREG,
            metadata.st_size <= off_t(maxConfigBytes)
        else { return .unreadable }
        var data = Data()
        var chunk = [UInt8](repeating: 0, count: 64 * 1024)
        while true {
            let count = Darwin.read(descriptor, &chunk, chunk.count)
            if count < 0 { return .unreadable }
            if count == 0 { break }
            data.append(chunk, count: count)
            if data.count > maxConfigBytes { return .unreadable }
        }
        guard let text = String(data: data, encoding: .utf8) else { return .unreadable }
        return .text(text)
    }

    // TOML basic-string escaping, restricted to the subset this editor speaks
    // (see writeValue): backslash and double-quote are the two characters
    // legal in macOS paths that would otherwise break out of the quoted
    // value and corrupt config.toml for the Python CLI (tomllib raises on
    // the next `onoats` command — ANY command — until the file is hand-fixed).
    private static func escape(_ s: String) -> String {
        s.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
    }

    /// Inverse of `escape`: a backslash takes the next character literally
    /// (single scan — sequential string replaces would mis-handle `\\"`).
    private static func unescape(_ s: String) -> String {
        var out = ""
        var iter = s.makeIterator()
        while let c = iter.next() {
            if c == "\\", let next = iter.next() {
                out.append(next)
            } else {
                out.append(c)
            }
        }
        return out
    }

    /// `stt.service` as its parts. `"service"` and `'service'` are the same key in TOML, and
    /// a second one beside it would make the file invalid.
    private static func keyPath(_ text: String) -> [String] {
        text.components(separatedBy: ".").map { part in
            let name = part.trimmingCharacters(in: .whitespaces)
            guard name.count > 2, let quote = name.first, quote == "\"" || quote == "'", name.last == quote
            else { return name }
            // TOML writes most escapes of a "..." key as JSON does.
            if quote == "\"", name.contains("\\"),
                let plain = try? JSONDecoder().decode(String.self, from: Data(name.utf8)) {
                return plain
            }
            return String(name.dropFirst().dropLast())
        }
    }

    /// The table a trimmed `[section]` line opens, or nil for any other line. A
    /// comment may follow the header. `[[section]]` opens no table managed here.
    private static func headerPath(_ line: String) -> [String]? {
        guard line.hasPrefix("[") else { return nil }
        let isArray = line.hasPrefix("[[")
        guard let close = line.range(of: isArray ? "]]" : "]") else { return nil }
        let rest = line[close.upperBound...].trimmingCharacters(in: .whitespaces)
        guard rest.isEmpty || rest.hasPrefix("#") else { return nil }
        return isArray ? ["[["] : keyPath(String(line[..<close.lowerBound].dropFirst()))
    }

    /// Presence-aware read result — distinguishes "key not present at all"
    /// from "key present but its value is empty or its quoted string never
    /// closed" (both of which `readValue` collapses into a bare `nil`,
    /// which is fine for GUI-managed keys with a sensible default fallback
    /// like `[stt].service`, but wrong for a key whose whole contract is
    /// "absent = no-op, present = must be acted on or warned about", e.g.
    /// `[app].launch_at_login` — see `LoginItemManager.sync`).
    enum ReadResult {
        case absent
        case malformed
        case value(String)
    }

    /// Like `readValue`, but reports `.malformed` instead of silently
    /// degrading a present-but-empty/unterminated-quote value to the same
    /// `nil` an absent key would produce.
    static func readValuePresence(section: String, key: String) -> ReadResult {
        readValuePresence(path: [section, key])
    }

    /// The same read for a full key path, so `["stt", "deepgram", "model"]` finds
    /// the key whether it sits in `[stt.deepgram]`, under `[stt]` as
    /// `deepgram.model`, or as a bare dotted key at the top of the file.
    static func readValuePresence(path wanted: [String]) -> ReadResult {
        guard case .text(let text) = readConfigText() else {
            return .absent
        }
        return readValuePresence(path: wanted, in: text)
    }
    private static func readValuePresence(path wanted: [String], in text: String) -> ReadResult {
        var current: [String] = []
        for rawLine in text.components(separatedBy: "\n") {
            // .whitespacesAndNewlines (NOT .whitespaces, which excludes \r):
            // a CRLF file's "[section]\r" must still register as a header,
            // else every lookup misses and writeValue appends a duplicate
            // section that tomllib rejects. Parity-pinned by
            // tests/test_native_contract_parity.py.
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if let header = headerPath(line) {
                current = header
                continue
            }
            guard !line.hasPrefix("#"), let eq = line.firstIndex(of: "=") else { continue }
            guard current + keyPath(String(line[..<eq])) == wanted else { continue }
            var value = String(line[line.index(after: eq)...])
                .trimmingCharacters(in: .whitespaces)
            if value.hasPrefix("\"") {
                // Scan to the closing UNESCAPED quote (a `\"` written by
                // escape() must not terminate the string), then unescape.
                var body = ""
                var escaped = false
                var closed = false
                for c in value.dropFirst() {
                    if escaped {
                        body.append("\\")
                        body.append(c)
                        escaped = false
                    } else if c == "\\" {
                        escaped = true
                    } else if c == "\"" {
                        closed = true
                        break
                    } else {
                        body.append(c)
                    }
                }
                if !closed { return .malformed }
                value = unescape(body)
            } else if let hash = value.firstIndex(of: "#") {
                value = String(value[..<hash]).trimmingCharacters(in: .whitespaces)
            }
            return value.isEmpty ? .malformed : .value(value)
        }
        return .absent
    }

    /// Value of `key` inside `[section]`, unquoted/comment-stripped, or nil.
    /// Collapses "key absent" and "key present but empty/malformed" into the
    /// same `nil` — fine for a key with a sensible default fallback; use
    /// `readValuePresence` instead when that distinction itself matters.
    static func readValue(section: String, key: String) -> String? {
        readValue(path: [section, key])
    }

    /// `readValue(path:)` over one read of the file, for several values that belong together.
    static func snapshot() -> ([String]) -> String? {
        guard case .text(let text) = readConfigText() else { return { _ in nil } }
        return { path in
            guard case .value(let value) = readValuePresence(path: path, in: text) else { return nil }
            return value
        }
    }
    static func readValue(path: [String]) -> String? {
        switch readValuePresence(path: path) {
        case .value(let v): return v
        case .absent, .malformed: return nil
        }
    }

    /// Replace (or insert) `key = "value"` inside `[section]`. Creates the
    /// file/section when missing. Atomic write; all other lines untouched.
    ///
    /// TOML subset contract (deliberately thin — this is a line editor, not a
    /// serializer): plain `[section]` headers, single-line `key = "basic
    /// string"` values with `\\`/`\"` escapes, bare dotted keys at the top of
    /// the file, `#` comments. A section written with dotted keys gets another
    /// one, because TOML rejects a `[section]` header for it. NO
    /// arrays, multi-line strings, or literal ('…') strings — the Python side
    /// reads with full tomllib, so anything this writer emits must stay
    /// inside the subset both agree on (tests/test_native_contract_parity.py
    /// round-trips a sample through tomllib).
    static func writeValue(
        section: String, key: String, value: String, at requestedURL: URL = ConfigStore.configURL
    ) throws {
        try writeValues([ConfigEdit(section: section, key: key, value: value)], at: requestedURL)
    }

    /// Several keys in one commit: every edit is applied to the text in memory, in
    /// order, and the file is written once. A refused edit (a control character, a
    /// one-line section) or a failed write leaves the file as it was, so a pair of
    /// keys that belong together (`ws_host` and `ws_port`) is never half-written.
    static func writeValues(
        _ edits: [ConfigEdit], at requestedURL: URL = ConfigStore.configURL
    ) throws {
        // One symlink policy for reader and writer: follow a linked config.toml
        // (dotfile managers) and write through to its target. An atomic write
        // to the link's own path would replace the link with a regular file
        // and silently detach the managed dotfile.
        let configURL = requestedURL.resolvingSymlinksInPath()
        var text: String
        switch readConfigText(at: configURL) {
        case .absent: text = ""
        case .text(let existing): text = existing
        case .unreadable:
            // Never fall back to "" here: that would overwrite a config we
            // merely failed to read (oversized, non-regular, not UTF-8).
            throw ConfigWriteError(
                description: "config.toml could not be read safely; refusing to overwrite it")
        }
        for edit in edits {
            text = try edited(text, section: edit.section, key: edit.key, value: edit.value)
        }
        try FileManager.default.createDirectory(
            at: configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        // atomically:true is temp-file + rename, like the Python status file's
        // mkstemp + os.replace — but WITHOUT the fsync before rename. That
        // weaker guarantee (a crash right here can lose the new content, never
        // yield half-a-file) is intentional: config.toml is user preferences,
        // not crash-critical session state. Don't assume the status-file
        // durability contract holds for every shared file.
        try text
            .write(to: configURL, atomically: true, encoding: .utf8)
    }

    /// Why `writeValues` would refuse to set one of `keys`, or nil. Writes nothing.
    static func refusal(toSet keys: [(section: String, key: String)]) -> String? {
        let text: String
        switch readConfigText() {
        case .absent: text = ""
        case .unreadable: return "It cannot be read."
        case .text(let existing): text = existing
        }
        guard !keys.isEmpty else { return nil }
        // `writeValues` puts a new file in the folder of the one that a link names.
        var folder = configURL.resolvingSymlinksInPath().deletingLastPathComponent()
        while access(folder.path, F_OK) != 0, folder.path != "/" { folder.deleteLastPathComponent() }
        guard access(folder.path, W_OK) == 0 else { return "The folder \(folder.path) is read-only." }
        do {
            for (section, key) in keys { _ = try edited(text, section: section, key: key, value: "x") }
            return nil
        } catch {
            return "\(error)."
        }
    }

    /// `text` with `section.key` set to `value`. Pure: nothing is read or written.
    private static func edited(
        _ text: String, section: String, key: String, value: String
    ) throws -> String {
        // A control character (esp. newline) would let the value break out of
        // its line and inject arbitrary TOML keys — refuse, never sanitize.
        guard value.rangeOfCharacter(from: .newlines) == nil,
            value.rangeOfCharacter(from: .controlCharacters) == nil
        else {
            throw ConfigWriteError(
                description: "config value for \(section).\(key) contains a control character")
        }
        var lines = text.components(separatedBy: "\n")
        var newLine = "\(key) = \"\(escape(value))\""

        var current: [String] = []
        var sectionHeaderIdx: Int? = nil
        var dottedIdx: Int? = nil
        var keyIdx: Int? = nil
        for (i, rawLine) in lines.enumerated() {
            // CRLF-tolerant scan; see the matching comment in readValue.
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if let header = headerPath(line) {
                current = header
                if current == [section] { sectionHeaderIdx = i }
                continue
            }
            guard !line.hasPrefix("#"), let eq = line.firstIndex(of: "=") else { continue }
            let path = current + keyPath(String(line[..<eq]))
            if current.isEmpty, path.first == section {
                guard path.count > 1 else {
                    throw ConfigWriteError(
                        description: "config.toml sets \(section) on one line; "
                            + "write it as a [\(section)] section first")
                }
                if dottedIdx == nil { dottedIdx = i }
            }
            if path == [section, key] {
                keyIdx = i
                break
            }
        }
        if sectionHeaderIdx == nil, dottedIdx != nil { newLine = "\(section).\(newLine)" }

        if let i = keyIdx {
            lines[i] = newLine
        } else if let header = sectionHeaderIdx {
            lines.insert(newLine, at: header + 1)
        } else if let dotted = dottedIdx {
            // Before it, not after: its value may span several lines.
            lines.insert(newLine, at: dotted)
        } else {
            if !text.isEmpty, lines.last?.isEmpty == false { lines.append("") }
            lines.append("[\(section)]")
            lines.append(newLine)
            lines.append("")
        }

        return lines.joined(separator: "\n")
    }
}
