// A read-only client for the Pipecat Service Toolbar's local HTTP API, used by the
// WebSocket model picker: `GET /v1/models?kind=stt` over the unix socket
// `~/.pipecat-service-toolbar/api/v1.sock`. Reads need no token, and the toolbar
// accepts only the same macOS user.
//
// Everything the toolbar sends is untrusted data. The reply is bounded
// (`maxReplyBytes`), must be strict JSON of the expected shape, and every string
// that is shown is stripped of control characters and cut short. An `endpoint`
// is offered only when it parses as a loopback `ws://host:port/` address; a model
// without one, or one that is not `ready`, can be listed but never picked. The
// app starts and switches no model: the toolbar's API cannot start an STT model
// for another app (`apiStartAvailable` was false for every STT model on
// 2026-12-24), so this file has no POST.
//
// `fetch` blocks, so call it off the main actor. It never throws: every failure
// is a `ToolbarFailure`, and a hung server costs at most `requestTimeout`.
import Darwin
import Foundation

struct ToolbarModel: Equatable, Identifiable, Sendable {
    /// The toolbar's variant id, cleaned for display.
    let id: String
    /// The toolbar's state word, cleaned for display (`ready`, `stopped`, …).
    let state: String
    /// The loopback address, only when the endpoint parsed as one.
    let host: String?
    let port: Int?
    /// Reported by the toolbar; the app never acts on it (it starts nothing).
    let apiStartAvailable: Bool

    /// A model the user can pick: running, with a loopback address.
    var isPickable: Bool { state == "ready" && host != nil && port != nil }
}

enum ToolbarFailure: String, Equatable, Sendable {
    /// No socket, or the connection was refused: the toolbar is not running.
    case notRunning
    case accessDenied
    case timedOut
    /// Not HTTP 200, not JSON, not the expected shape, or cut off.
    case unreadable
    case tooLarge
}

enum ToolbarListResult: Equatable, Sendable {
    case models([ToolbarModel])
    case unavailable(ToolbarFailure)
}

enum ToolbarModels {
    static let maxReplyBytes = 256 * 1024
    /// The whole call, connect to last byte.
    static let requestTimeout: TimeInterval = 2.0
    static let maxModels = 64
    static let maxDisplayCharacters = 64

    static var socketPath: String {
        NSHomeDirectory() + "/.pipecat-service-toolbar/api/v1.sock"
    }

    // MARK: Parsing (pure)

    /// The models in a `/v1/models` body, or nil when it is not the expected
    /// strict JSON: an object with a `models` array of objects.
    static func parse(body: Data) -> [ToolbarModel]? {
        guard body.count <= maxReplyBytes,
            let root = try? JSONSerialization.jsonObject(with: body, options: []),
            let object = root as? [String: Any],
            let list = object["models"] as? [Any]
        else { return nil }
        var models: [ToolbarModel] = []
        for entry in list.prefix(maxModels) {
            guard let item = entry as? [String: Any] else { continue }
            // A model of another kind is not offered; a missing kind is kept,
            // because the request already asked for kind=stt.
            if let kind = item["kind"] as? String, kind != "stt" { continue }
            guard let rawID = item["id"] as? String else { continue }
            let id = cleaned(rawID)
            guard !id.isEmpty else { continue }
            let state = (item["state"] as? String).map(cleaned).flatMap {
                $0.isEmpty ? nil : $0
            } ?? "unknown"
            let address = (item["endpoint"] as? String).flatMap(loopbackEndpoint)
            models.append(
                ToolbarModel(
                    id: id, state: state, host: address?.host, port: address?.port,
                    apiStartAvailable: (item["apiStartAvailable"] as? Bool) == true))
        }
        return models
    }

    /// `ws://127.0.0.1:10065/` as host and port, or nil for anything else: a
    /// different scheme, a host that is not loopback, no port, user information,
    /// a path other than `/`, a query or a fragment.
    static func loopbackEndpoint(_ text: String) -> (host: String, port: Int)? {
        guard text.count <= 128, text.unicodeScalars.allSatisfy({ $0.value > 32 && $0.value < 127 }),
            let parts = URLComponents(string: text),
            parts.scheme == "ws",
            parts.user == nil, parts.password == nil,
            parts.query == nil, parts.fragment == nil,
            parts.path.isEmpty || parts.path == "/",
            let host = parts.host, host == "127.0.0.1" || host == "localhost",
            let port = parts.port, (1...65535).contains(port)
        else { return nil }
        return (host, port)
    }

    /// Text from the toolbar made safe to show: printable ASCII and letters only,
    /// at most `maxDisplayCharacters`.
    static func cleaned(_ text: String) -> String {
        let kept = text.unicodeScalars.filter {
            $0.value >= 32 && $0.value != 127
                && !CharacterSet.controlCharacters.contains($0)
                && !CharacterSet.illegalCharacters.contains($0)
        }
        var string = String(String.UnicodeScalarView(kept))
            .trimmingCharacters(in: .whitespaces)
        if string.count > maxDisplayCharacters {
            string = String(string.prefix(maxDisplayCharacters))
        }
        return string
    }

    /// The body of an HTTP/1.1 reply that is a 200, whether it is chunked or
    /// ended by the close; nil for anything else. The caller sent
    /// `Connection: close`, so the body ends at EOF.
    static func httpBody(of reply: Data) -> Data? {
        let separator = Data("\r\n\r\n".utf8)
        guard let end = reply.range(of: separator) else { return nil }
        let head = reply[reply.startIndex..<end.lowerBound]
        guard let headText = String(data: head, encoding: .utf8) else { return nil }
        let lines = headText.components(separatedBy: "\r\n")
        let status = lines.first?.split(separator: " ", maxSplits: 2).dropFirst().first
        guard status == "200" else { return nil }
        let body = reply[end.upperBound...]
        let chunked = lines.dropFirst().contains {
            let lower = $0.lowercased()
            return lower.hasPrefix("transfer-encoding:") && lower.contains("chunked")
        }
        return chunked ? dechunked(Data(body)) : Data(body)
    }

    private static func dechunked(_ data: Data) -> Data? {
        var out = Data()
        var index = data.startIndex
        let crlf = Data("\r\n".utf8)
        while true {
            guard let lineEnd = data.range(of: crlf, in: index..<data.endIndex),
                let sizeText = String(data: data[index..<lineEnd.lowerBound], encoding: .ascii),
                let size = Int(
                    sizeText.split(separator: ";").first.map(String.init) ?? "", radix: 16),
                size >= 0, size <= maxReplyBytes
            else { return nil }
            index = lineEnd.upperBound
            if size == 0 { return out }
            guard data.distance(from: index, to: data.endIndex) >= size + 2 else { return nil }
            out.append(data[index..<data.index(index, offsetBy: size)])
            index = data.index(index, offsetBy: size + 2)
            if out.count > maxReplyBytes { return nil }
        }
    }

    // MARK: The socket (blocking)

    static func fetch(
        socketPath: String = ToolbarModels.socketPath,
        timeout: TimeInterval = ToolbarModels.requestTimeout
    ) -> ToolbarListResult {
        let deadline = DispatchTime.now() + timeout
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let capacity = MemoryLayout.size(ofValue: address.sun_path)
        let pathBytes = Array(socketPath.utf8)
        guard pathBytes.count < capacity else { return .unavailable(.notRunning) }
        withUnsafeMutableBytes(of: &address.sun_path) { raw in
            for (offset, byte) in pathBytes.enumerated() { raw[offset] = byte }
            raw[pathBytes.count] = 0
        }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return .unavailable(.unreadable) }
        defer { Darwin.close(descriptor) }
        _ = fcntl(descriptor, F_SETFD, FD_CLOEXEC)
        var noSigPipe: Int32 = 1
        setsockopt(
            descriptor, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe,
            socklen_t(MemoryLayout<Int32>.size))
        // Non-blocking so that no step can wait past the deadline.
        let flags = fcntl(descriptor, F_GETFL)
        _ = fcntl(descriptor, F_SETFL, flags | O_NONBLOCK)

        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(descriptor, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if connected != 0 {
            switch errno {
            case EINPROGRESS, EAGAIN:
                guard waitFor(descriptor, events: Int16(POLLOUT), until: deadline) else {
                    return .unavailable(.timedOut)
                }
            case ENOENT, ECONNREFUSED, ENOTDIR:
                return .unavailable(.notRunning)
            case EACCES, EPERM:
                return .unavailable(.accessDenied)
            default:
                return .unavailable(.unreadable)
            }
        }

        let request = Data(
            "GET /v1/models?kind=stt HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
                .utf8)
        var sent = 0
        while sent < request.count {
            guard waitFor(descriptor, events: Int16(POLLOUT), until: deadline) else {
                return .unavailable(.timedOut)
            }
            let n = request.withUnsafeBytes {
                Darwin.write(descriptor, $0.baseAddress! + sent, request.count - sent)
            }
            if n < 0 {
                if errno == EAGAIN || errno == EINTR { continue }
                return .unavailable(.unreadable)
            }
            sent += n
        }

        var reply = Data()
        var chunk = [UInt8](repeating: 0, count: 16 * 1024)
        // Headers add a little to the body's own bound.
        let replyLimit = maxReplyBytes + 4096
        while true {
            guard waitFor(descriptor, events: Int16(POLLIN), until: deadline) else {
                return .unavailable(.timedOut)
            }
            let n = Darwin.read(descriptor, &chunk, chunk.count)
            if n < 0 {
                if errno == EAGAIN || errno == EINTR { continue }
                return .unavailable(.unreadable)
            }
            if n == 0 { break }
            reply.append(chunk, count: n)
            if reply.count > replyLimit { return .unavailable(.tooLarge) }
        }
        guard let body = httpBody(of: reply), body.count <= maxReplyBytes else {
            return .unavailable(reply.count > maxReplyBytes ? .tooLarge : .unreadable)
        }
        guard let models = parse(body: body) else { return .unavailable(.unreadable) }
        return .models(models)
    }

    /// Wait until `descriptor` is ready for `events`, at most until `deadline`.
    private static func waitFor(_ descriptor: Int32, events: Int16, until deadline: DispatchTime)
        -> Bool
    {
        while true {
            let remaining = Int64(deadline.uptimeNanoseconds) - Int64(DispatchTime.now().uptimeNanoseconds)
            if remaining <= 0 { return false }
            var item = pollfd(fd: descriptor, events: events, revents: 0)
            let milliseconds = Int32(min(remaining / 1_000_000 + 1, 1000))
            let rc = poll(&item, 1, milliseconds)
            if rc > 0 { return true }
            if rc < 0 && errno != EINTR { return false }
        }
    }
}
