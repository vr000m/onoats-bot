// Harness cases for the speech-to-text choices (Settings step): the toolbar client
// against a fake unix socket, the commit sinks, the Deepgram key and diarizer
// commands against a fake command runner, the language menus, and real spawns of
// the process runner. Run by `native/test_recorder_model.sh` through
// `runSttChoicesHarness`, called from `RecorderModelHarness.main`.
import Darwin
import Foundation

private struct SttFailure: Error, CustomStringConvertible { let description: String }

private func check(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
    if !(try condition()) { throw SttFailure(description: message) }
}

// MARK: Fakes

/// A fake toolbar: one listening unix socket answering each connection the same way.
private final class FakeToolbarServer: @unchecked Sendable {
    enum Mode { case reply(Data), hang, closeAtOnce }
    let path: String
    private var listener: Int32 = -1
    private let mode: Mode
    private var stopped = false
    private let lock = NSLock()
    private var held: [Int32] = []

    init(mode: Mode) throws {
        self.mode = mode
        path = "/tmp/onoats-h-\(UUID().uuidString.prefix(8)).sock"
        listener = socket(AF_UNIX, SOCK_STREAM, 0)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &address.sun_path) { raw in
            for (i, b) in bytes.enumerated() { raw[i] = b }
            raw[bytes.count] = 0
        }
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0, Darwin.listen(listener, 4) == 0 else {
            throw SttFailure(description: "fake toolbar: bind failed (\(errno))")
        }
        Thread.detachNewThread { [self] in accept() }
    }

    private func accept() {
        while true {
            let client = Darwin.accept(listener, nil, nil)
            lock.lock()
            let done = stopped
            lock.unlock()
            if client < 0 || done { if client >= 0 { Darwin.close(client) }; return }
            var buffer = [UInt8](repeating: 0, count: 4096)
            switch mode {
            case .reply(let data):
                _ = Darwin.read(client, &buffer, buffer.count)
                data.withUnsafeBytes { raw in
                    var offset = 0
                    while offset < data.count {
                        let n = Darwin.write(client, raw.baseAddress! + offset, data.count - offset)
                        if n <= 0 { break }
                        offset += n
                    }
                }
                Darwin.close(client)
            case .hang:
                lock.lock()
                held.append(client)
                lock.unlock()
            case .closeAtOnce:
                Darwin.close(client)
            }
        }
    }

    func stop() {
        lock.lock()
        stopped = true
        let clients = held
        held = []
        lock.unlock()
        // Wake the accept loop, then close everything.
        let wake = socket(AF_UNIX, SOCK_STREAM, 0)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &address.sun_path) { raw in
            for (i, b) in bytes.enumerated() { raw[i] = b }
            raw[bytes.count] = 0
        }
        _ = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(wake, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        Darwin.close(wake)
        for client in clients { Darwin.close(client) }
        Darwin.close(listener)
        unlink(path)
    }
}

private func http(_ body: String, status: String = "200 OK") -> Data {
    Data("HTTP/1.1 \(status)\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)".utf8)
}

/// A command runner that records every spec and answers from a script.
private final class FakeCommandRunner: SttCommandRunning, @unchecked Sendable {
    struct Call {
        let arguments: [String]
        let environment: [String: String]
        let input: Data?
        let executable: String
        let directory: String
        let inherited: [Int32]
    }
    private let lock = NSLock()
    private var recorded: [Call] = []
    /// Called with the arguments; returning nil means "block until cancelled".
    var script: @Sendable ([String]) -> SessionResult? = { _ in
        SessionResult(status: 0, outputTail: Data(), outputTruncated: false, wasSignaled: false, timedOut: false)
    }
    var failToStart = false

    var calls: [Call] { lock.lock(); defer { lock.unlock() }; return recorded }

    final class Running: SttRunningCommand, @unchecked Sendable {
        let result: SessionResult?
        let gate = DispatchSemaphore(value: 0)
        private(set) var cancelled = false
        init(_ result: SessionResult?) { self.result = result }
        func wait() -> SessionResult {
            if let result { return result }
            gate.wait()
            return SessionResult(
                status: 143, outputTail: Data(), outputTruncated: false, wasSignaled: true,
                timedOut: false)
        }
        func cancel() { cancelled = true; gate.signal() }
    }

    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        if failToStart { throw SttFailure(description: "fake spawn failure") }
        lock.lock()
        recorded.append(Call(
            arguments: spec.arguments, environment: spec.environment, input: spec.standardInput,
            executable: spec.executable.path, directory: spec.workingDirectory.path,
            inherited: spec.inheritedDescriptors))
        lock.unlock()
        return Running(script(spec.arguments))
    }
}

private func result(_ status: Int32, _ text: String = "") -> SessionResult {
    SessionResult(
        status: status, outputTail: Data(text.utf8), outputTruncated: false,
        wasSignaled: false, timedOut: false)
}

/// Background work runs on a thread; its results reach the main actor only when
/// the test drains them, so the test decides the order.
private final class Stage: @unchecked Sendable {
    private let lock = NSLock()
    private var hops: [@Sendable @MainActor () -> Void] = []
    private var running = 0

    var runner: BackgroundRunner {
        BackgroundRunner { [self] work in
            lock.lock(); running += 1; lock.unlock()
            Thread.detachNewThread { [self] in
                work()
                lock.lock(); running -= 1; lock.unlock()
            }
        }
    }
    var hop: MainActorHop {
        MainActorHop { [self] work in
            lock.lock(); hops.append(work); lock.unlock()
        }
    }

    /// Drain until nothing runs and nothing waits, at most `timeout` seconds.
    @MainActor
    func settle(timeout: TimeInterval = 8) throws {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            lock.lock()
            let work = hops
            hops = []
            let busy = running > 0
            lock.unlock()
            for item in work { item() }
            if work.isEmpty && !busy { return }
            if work.isEmpty { Thread.sleep(forTimeInterval: 0.005) }
        }
        throw SttFailure(description: "the stage did not settle")
    }

    @MainActor
    func settleWhile(_ condition: () -> Bool, timeout: TimeInterval = 8) throws {
        let deadline = Date().addingTimeInterval(timeout)
        while condition(), Date() < deadline {
            lock.lock(); let work = hops; hops = []; lock.unlock()
            for item in work { item() }
            Thread.sleep(forTimeInterval: 0.005)
        }
        try check(!condition(), "the condition never cleared")
    }
}

@MainActor
private final class RecordingSink: SttCommitSink {
    private(set) var choices: [SttChoice] = []
    var state: CommitState = .saved
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle? {
        choices.append(choice)
        completion(state)
        return nil
    }
}

private final class Flag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    var isSet: Bool { lock.lock(); defer { lock.unlock() }; return value }
    func set() { lock.lock(); value = true; lock.unlock() }
}

private let sentinel = "dg-SENTINEL-4f9a7c1e2b"

@MainActor
private func makeChoices(
    sink: any SttCommitSink, runner: FakeCommandRunner, stage: Stage,
    config: [String: String] = [:], environment: [String: String] = [:],
    toolbar: ToolbarListResult = .unavailable(.notRunning),
    preferred: [String] = ["en-GB"]
) -> (SttChoicesModel, SttCommands) {
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
        environment: environment, background: stage.runner, hop: stage.hop)
    let model = SttChoicesModel(
        sink: sink, commands: commands, background: stage.runner, hop: stage.hop,
        fetchToolbar: { toolbar },
        readConfig: { config[$0.joined(separator: ".")] },
        environment: environment, preferredLanguages: preferred)
    return (model, commands)
}

// MARK: Cases

@MainActor
private func testToolbarClient() throws {
    let body = #"""
    {"models":[
     {"id":"cohere","kind":"stt","installed":true,"state":"ready","endpoint":"ws://127.0.0.1:10065/","connectionCount":0,"apiStartAvailable":false},
     {"id":"moonshine","kind":"stt","state":"stopped","apiStartAvailable":true},
     {"id":"remote","kind":"stt","state":"ready","endpoint":"ws://example.com:80/"},
     {"id":"nostate"},
     {"id":"noendpoint","state":"ready"},
     {"id":"voice","kind":"tts","state":"ready","endpoint":"ws://127.0.0.1:1/"}]}
    """#
    let server = try FakeToolbarServer(mode: .reply(http(body)))
    defer { server.stop() }
    guard case .models(let models) = ToolbarModels.fetch(socketPath: server.path, timeout: 3) else {
        throw SttFailure(description: "the fake toolbar's list was not read")
    }
    try check(models.map(\.id) == ["cohere", "moonshine", "remote", "nostate", "noendpoint"],
              "only speech-to-text models are listed: \(models.map(\.id))")
    try check(models[0].isPickable && models[0].host == "127.0.0.1" && models[0].port == 10065,
              "a ready model with a loopback address is pickable")
    try check(!models[1].isPickable && models[1].apiStartAvailable,
              "a stopped model is not pickable, whatever apiStartAvailable says")
    try check(!models[2].isPickable && models[2].host == nil, "a non-loopback endpoint is never offered")
    try check(models[3].state == "unknown" && !models[3].isPickable, "a model without a state is unknown")
    try check(!models[4].isPickable, "a ready model without an endpoint is not pickable")

    func fetch(_ mode: FakeToolbarServer.Mode, timeout: TimeInterval = 2) throws -> ToolbarListResult {
        let fake = try FakeToolbarServer(mode: mode)
        defer { fake.stop() }
        return ToolbarModels.fetch(socketPath: fake.path, timeout: timeout)
    }
    try check(try fetch(.reply(http(#"{"models":[]}"#))) == .models([]), "an empty list reads as empty")
    try check(try fetch(.reply(http("not json"))) == .unavailable(.unreadable), "non-JSON is unreadable")
    try check(try fetch(.reply(http(#"{"models":[]}"#, status: "500 Internal Server Error")))
              == .unavailable(.unreadable), "a non-200 reply is unreadable")
    try check(try fetch(.reply(http(String(repeating: "x", count: ToolbarModels.maxReplyBytes + 5000))))
              == .unavailable(.tooLarge), "an oversized reply is refused")
    let began = Date()
    try check(try fetch(.hang, timeout: 0.5) == .unavailable(.timedOut), "a hung reply times out")
    try check(Date().timeIntervalSince(began) < 3, "the hung reply was bounded")
    try check(try fetch(.closeAtOnce) == .unavailable(.unreadable), "a socket that closes at once is unreadable")
    try check(ToolbarModels.fetch(socketPath: "/tmp/onoats-h-missing.sock", timeout: 1)
              == .unavailable(.notRunning), "a missing socket reads as not running")
    // A socket file with no listener: connection refused.
    let dead = "/tmp/onoats-h-dead-\(UUID().uuidString.prefix(6)).sock"
    let stale = try FakeToolbarServer(mode: .closeAtOnce)
    let stalePath = stale.path
    stale.stop()
    // `stop()` unlinks; re-create the file as a bound-but-closed socket.
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(dead.utf8)
    withUnsafeMutableBytes(of: &address.sun_path) { raw in
        for (i, b) in bytes.enumerated() { raw[i] = b }
        raw[bytes.count] = 0
    }
    _ = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    Darwin.close(fd)
    defer { unlink(dead) }
    _ = stalePath
    try check(ToolbarModels.fetch(socketPath: dead, timeout: 1) == .unavailable(.notRunning),
              "a refused connection reads as not running")
    for text in ["ws://user:pw@127.0.0.1:1/", "wss://127.0.0.1:1/", "ws://127.0.0.1/",
                 "ws://127.0.0.1:70000/", "ws://127.0.0.1:1/?a=b", "ws://0.0.0.0:1/",
                 "ws://127.0.0.1:1/x", "http://127.0.0.1:1/"] {
        try check(ToolbarModels.loopbackEndpoint(text) == nil, "\(text) must not be offered")
    }
    try check(ToolbarModels.loopbackEndpoint("ws://localhost:9/")?.port == 9, "localhost is loopback")
}

@MainActor
private func testPicksWriteOnlyHostAndPort() throws {
    let stage = Stage()
    let sink = RecordingSink()
    let ready = ToolbarModel(id: "a", state: "ready", host: "127.0.0.1", port: 10065, apiStartAvailable: false)
    let stopped = ToolbarModel(id: "b", state: "stopped", host: nil, port: nil, apiStartAvailable: true)
    let (model, _) = makeChoices(
        sink: sink, runner: FakeCommandRunner(), stage: stage,
        config: ["stt.service": "websocket"], toolbar: .models([ready, stopped]))
    model.refresh()
    try stage.settle()
    try check(model.toolbar == .models([ready, stopped]), "the toolbar list reached the model")
    model.pick(stopped)
    try check(sink.choices.isEmpty, "a stopped model writes nothing")
    model.pick(ready)
    try check(sink.choices == [.webSocketModel(host: "127.0.0.1", port: 10065)],
              "a pick writes the host and port and no other choice: \(sink.choices)")

    let (down, _) = makeChoices(
        sink: sink, runner: FakeCommandRunner(), stage: stage,
        config: ["stt.service": "websocket"], toolbar: .unavailable(.timedOut))
    down.refresh()
    try stage.settle()
    try check(down.toolbar == .unavailable(.timedOut), "an unreadable list is shown as unavailable")
    let before = sink.choices.count
    down.manualHost = "bad host\""
    down.manualPort = "10065"
    down.saveManualAddress()
    try check(sink.choices.count == before && down.manualError != nil, "an unsafe host is refused")
    down.manualHost = "127.0.0.1"
    down.manualPort = "0"
    down.saveManualAddress()
    try check(sink.choices.count == before && down.manualError != nil, "port 0 is refused")
    down.manualPort = "8765"
    down.saveManualAddress()
    try check(sink.choices.last == .webSocketModel(host: "127.0.0.1", port: 8765), "a valid address is saved")

    let (noted, _) = makeChoices(
        sink: sink, runner: FakeCommandRunner(), stage: stage,
        config: ["stt.service": "websocket", "stt.ws_socket": "/tmp/x", "stt.launchd_label": "a.b"],
        environment: ["STT_WS_PORT": "1"])
    noted.refresh()
    try stage.settle()
    try check(noted.webSocketNotes.count == 3, "ws_socket, STT_WS_PORT and launchd_label each get a note: \(noted.webSocketNotes)")
}

@MainActor
private func testDeepgramKeyHandling() throws {
    let stage = Stage()
    let runner = FakeCommandRunner()
    let sink = RecordingSink()
    let environment = ["DEEPGRAM_API_KEY": "from-env", "HOME": "/elsewhere", "http_proxy": "http://p:1",
                       "XDG_CONFIG_HOME": " ~/settings ", "HF_HOME": "/cache", "STT_WS_TOKEN": "t", "PATH": "/evil"]
    let defaultsSuite = "onoats.harness.stt-key"
    let defaults = UserDefaults(suiteName: defaultsSuite)!
    defaults.removePersistentDomain(forName: defaultsSuite)
    defer { defaults.removePersistentDomain(forName: defaultsSuite) }

    let (model, commands) = makeChoices(
        sink: CommandSink(writer: sink, commands: SttCommands(
            runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
            environment: environment, background: stage.runner, hop: stage.hop)),
        runner: runner, stage: stage, config: ["stt.service": "deepgram"], environment: environment)
    try check(model.keyFromEnvironment, "the view learns DEEPGRAM_API_KEY is set in the environment")

    var everyState: [String] = []
    func run(exit: Int32, output: String = "", skip: Bool = false) throws {
        runner.script = { _ in result(exit, output) }
        if skip { model.saveKeyWithoutCheck() } else {
            model.keyField = "  \(sentinel)  "
            model.saveKey()
        }
        try check(model.keyField.isEmpty, "the field is cleared the moment the key is handed over")
        try stage.settle()
        everyState.append("\(model.keyState)")
    }

    try run(exit: 0)
    try check(model.keyState == .saved && model.keySaved == true, "exit 0 reads as saved")
    let call = runner.calls[0]
    try check(call.arguments == ["deepgram-key", "set"], "the key is not an argument: \(call.arguments)")
    try check(call.input == Data((sentinel + "\n").utf8), "the key reaches standard input, trimmed")
    try check(call.environment["HOME"] == "/elsewhere" && call.environment["XDG_CONFIG_HOME"] == "/elsewhere/settings",
              "HOME and XDG_CONFIG_HOME locate the same secrets.env")
    try check(call.environment["DEEPGRAM_API_KEY"] == nil && call.environment["STT_WS_TOKEN"] == nil,
              "no secret from the app's environment reaches the command")
    try check(Set(call.environment.keys) == ["HOME", "XDG_CONFIG_HOME", "PATH", "LANG", "http_proxy"],
              "only the fixed names and the proxy rule's names are forwarded: \(call.environment.keys.sorted())")
    try check(call.environment["http_proxy"] == "http://p:1", "HTTP proxy presence suppresses macOS proxy fallback")
    try check(call.environment["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin", "PATH is fixed")
    try check(call.inherited.isEmpty && call.directory == "/fake/home", "no descriptor is inherited")
    try check(!call.environment.values.contains { $0.contains(sentinel) }, "the key is not in the environment")

    try run(exit: 3)
    try check({ if case .rejected = model.keyState { return true } else { return false } }(), "exit 3 is a rejection")
    try run(exit: 4, output: "check failed: \(sentinel) HTTP 500")
    guard case .notChecked(let text) = model.keyState else {
        throw SttFailure(description: "exit 4 reads as not checked, got \(model.keyState)")
    }
    try check(!text.contains(sentinel), "a CLI that echoes the key is scrubbed: \(text)")
    try run(exit: 0, skip: true)
    try check(model.keyState == .savedNotChecked, "set --skip-check reads as saved but not checked")
    try check(runner.calls.last?.arguments == ["deepgram-key", "set", "--skip-check"], "skip-check argv")
    try check(runner.calls.last?.input == Data((sentinel + "\n").utf8), "the held key is what was saved")
    try run(exit: 1, output: "boom \(sentinel)\u{7}\nnext line")
    guard case .failed(let failure) = model.keyState else {
        throw SttFailure(description: "another exit reads as failed, got \(model.keyState)")
    }
    try check(!failure.contains(sentinel) && !failure.contains("\u{7}") && !failure.contains("next"),
              "a failure shows one clean line without the key: \(failure)")
    try run(exit: 2)
    try check(model.keyState == .cliTooOld && model.keyCommandTooOld, "exit 2 is the too-old CLI")
    runner.failToStart = true
    try run(exit: 0)
    try check({ if case .failed = model.keyState { return true } else { return false } }(), "a spawn failure is a failure")
    runner.failToStart = false

    // Nothing printable holds the key: every state, the secret's own text, the
    // app's defaults and the config writes of the writer.
    try check(!everyState.joined().contains(sentinel), "no state holds the key")
    try check("\(SecretText(sentinel))" == "<secret>" && "\(String(reflecting: SecretText(sentinel)))" == "<secret>",
              "SecretText never prints its text")
    try check(!"\(defaults.dictionaryRepresentation())".contains(sentinel), "the key is not in the defaults")
    try check(!"\(sink.choices)".contains(sentinel), "the key never reached the config writer")
    try check(!"\(model.keyField)\(model.manualHost)".contains(sentinel), "no field still holds the key")

    // A held key can be discarded (a Cancel or a failed install).
    runner.script = { _ in result(4) }
    model.keyField = sentinel
    model.saveKey()
    try stage.settle()
    model.discardPendingKey()
    model.saveKeyWithoutCheck()
    try stage.settle()
    try check(runner.calls.filter { $0.arguments.contains("--skip-check") }.count == 1,
              "a discarded key cannot be saved afterwards")

    // status / remove
    runner.script = { args in args.contains("status") ? result(0, "saved\n") : result(0) }
    model.refreshKeyStatus()
    try stage.settle()
    try check(model.keySaved == true, "status saved")
    runner.script = { args in args.contains("status") ? result(0, "none\n") : result(0) }
    model.refreshKeyStatus()
    try stage.settle()
    try check(model.keySaved == false, "status none")
    runner.script = { _ in result(0) }
    model.removeKey()
    try stage.settle()
    try check(runner.calls.last?.arguments == ["deepgram-key", "remove"] && model.keySaved == false, "remove")
    runner.script = { args in args.contains("status") ? result(2) : result(0) }
    model.refreshKeyStatus()
    try stage.settle()
    try check(model.keyCommandTooOld, "a CLI without the command disables its actions")
    runner.script = { _ in result(0, "saved\n") }
    model.refreshKeyStatus()
    try stage.settle()
    try check(model.keySaved == true && !model.keyCommandTooOld, "an upgraded CLI restores its actions")
    let locations = runner.calls.filter { $0.arguments.first == "deepgram-key" }
    try check(locations.allSatisfy { $0.environment["XDG_CONFIG_HOME"] == "/elsewhere/settings" },
              "set, status, and remove all resolve the same file")
    let fallback = SttCommands(cliPath: { "/fake/onoats" }, home: "/fake/home", environment: [:])
    try check(fallback.spec(["deepgram-key", "status"])?.environment["XDG_CONFIG_HOME"] == "/fake/home/.config",
              "the unset override uses the default config base")
    try check(commands.spec(["deepgram-key", "status"])!.environment["HF_HOME"] == nil,
              "the key helper does not inherit the model cache environment")
    let none = SttCommands(runner: runner, cliPath: { nil }, home: "/fake/home", environment: [:])
    let before = runner.calls.count
    var refused: String?
    let started = none.run(["deepgram-key", "status"], timeout: 1) { result in
        if case .failure(let error) = result { refused = SttCommands.spawnFailure(error) }
    }
    try check(!started && refused == "Onoats is not installed yet." && runner.calls.count == before,
              "with no CLI a command is refused and nothing runs")
}

@MainActor
private func testKeyMutationSerializesAndInvalidatesStatus() throws {
    let stage = Stage()
    let runner = FakeCommandRunner()
    let statusStarted = Flag()
    let saveStarted = Flag()
    let releaseStatus = DispatchSemaphore(value: 0)
    let releaseSave = DispatchSemaphore(value: 0)
    defer {
        releaseStatus.signal()
        releaseSave.signal()
    }
    runner.script = { args in
        switch args.last {
        case "status":
            statusStarted.set()
            releaseStatus.wait()
            return result(0, "none\n")
        case "set":
            saveStarted.set()
            releaseSave.wait()
            return result(0)
        default:
            return result(0)
        }
    }
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" },
        background: stage.runner, hop: stage.hop)
    let (model, _) = makeChoices(
        sink: CommandSink(writer: RecordingSink(), commands: commands),
        runner: runner, stage: stage)
    model.refreshKeyStatus()
    try stage.settleWhile { !statusStarted.isSet }
    model.keyField = sentinel
    model.saveKey()
    try stage.settleWhile { !saveStarted.isSet }
    model.keyField = "second"
    model.saveKey()
    model.saveKeyWithoutCheck()
    model.discardPendingKey()
    model.removeKey()
    model.refreshKeyStatus()
    try check(model.keyState == .saving && model.keyField == "second", "other actions cannot interrupt a save")
    releaseSave.signal()
    try stage.settleWhile { model.keyState.isBusy }
    releaseStatus.signal()
    try stage.settle()
    try check(runner.calls.map(\.arguments) == [["deepgram-key", "status"], ["deepgram-key", "set"]],
              "only one mutation reached the CLI")
    try check(model.keySaved == true, "a status read before the mutation cannot hide the saved key")
}

/// A key that was not saved leaves the question whether there is one, which the change had
/// put aside: it is asked again after each such end, and not after a saved one.
@MainActor
private func testKeyStatusAfterAKeyThatWasNotSaved() throws {
    for (exit, saved) in [(3, false), (4, false), (1, false), (2, false), (0, true)] as [(Int32, Bool)] {
        let stage = Stage()
        let runner = FakeCommandRunner()
        runner.script = { $0.contains("status") ? result(0, "none\n") : result(exit, "no\n") }
        let commands = SttCommands(
            runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home", environment: [:],
            background: stage.runner, hop: stage.hop)
        let (model, _) = makeChoices(
            sink: CommandSink(writer: RecordingSink(), commands: commands), runner: runner, stage: stage)
        model.refreshKeyStatus()
        model.keyField = "dg-typed"
        model.saveKey()
        try stage.settle()
        try check(model.keySaved == saved, "exit \(exit): \(String(describing: model.keySaved))")
        let asked = runner.calls.filter { $0.arguments.contains("status") }.count
        try check(asked == (saved ? 1 : 2), "exit \(exit): asked \(asked) times")
    }
}

@MainActor
private func testLanguageMenus() throws {
    func codes(_ service: String, _ model: String? = nil, current: String? = nil) -> [String] {
        SttLanguages.choices(service: service, model: model, current: current).map(\.code)
    }
    try check(codes("websocket") == ["auto"], "a WebSocket model offers auto only")
    let kept = SttLanguages.choices(service: "websocket", model: nil, current: "kab")
    try check(kept.map(\.code) == ["auto", "kab"] && kept[1].note == "kept from another service",
              "the current value is listed as kept from another service: \(kept)")
    try check(codes("websocket", current: "auto") == ["auto"], "auto is not listed twice")
    try check(codes("websocket", current: "multi") == ["auto"], "multi is detection, not an extra entry")
    let dg = codes("deepgram")
    try check(dg.contains("en") && dg.contains("ja") && !dg.contains("multi"), "Deepgram's default model lists its languages")
    try check(Set(dg.dropFirst()) == Set(SttLanguages.deepgramLanguages(model: "nova-3-general")!.filter { $0 != "multi" }),
              "the default is the nova-3 table")
    try check(codes("deepgram", "nova-3-medical") == ["auto", "en"], "nova-3-medical lists English")
    try check(SttLanguages.choices(service: "deepgram", model: "nova-3-medical", current: nil)[0].note == nil,
              "a model with multi can detect")
    try check(SttLanguages.choices(service: "deepgram", model: "nova-2-meeting", current: nil)[0].note != nil,
              "a model without multi says it cannot detect")
    try check(codes("deepgram", "someone-elses-model").count == SttLanguages.deepgramAnyLanguage.count,
              "a model outside the table lists every code Deepgram has (multi is the auto entry)")
    try check(codes("deepgram", "Nova-3-General") == dg, "model names are case-insensitive and -general is dropped")
    try check(codes("deepgram", current: "ja") == dg, "a listed current value is not repeated")
    try check(codes("deepgram", "nova-3-medical", current: "ja") == ["auto", "en", "ja"],
              "an unlisted current value is kept")
    let wh = codes("whisper")
    try check(wh.contains("yue") && wh.contains("en"), "the default Whisper model has Cantonese")
    try check(!codes("whisper", "mlx-community/whisper-small-mlx").contains("yue"), "an older Whisper model has no Cantonese")
    try check(!codes("whisper", "whisper-large-v2").contains("yue") && codes("whisper", "whisper-large-v3").contains("yue"),
              "large-v3 brought Cantonese")

    // The preset from the user's languages.
    func preset(_ preferred: [String], _ service: String = "deepgram", model: String? = nil) -> String? {
        SttLanguages.preset(preferred: preferred, offered: SttLanguages.choices(service: service, model: model, current: nil))
    }
    try check(preset(["en-GB"]) == "en", "en-GB presets en")
    try check(preset(["zh-Hant-TW"]) == "zh", "a script and region are dropped")
    try check(preset(["nb-NO"]) == "no" && preset(["nb-NO"], "whisper") == "no", "nb is Norwegian")
    try check(preset(["fil-PH"]) == "tl", "Filipino is Tagalog")
    try check(preset(["yue-HK", "en-US"], "whisper", model: "whisper-small") == "en", "an unoffered language is skipped")
    try check(preset(["xx-XX"]) == nil, "no offered language gives no preset")
    try check(preset(["pt_BR"]) == "pt", "an underscore also splits")

    for alias in SttLanguages.localeAliases.values {
        try check(SttLanguages.deepgram["nova-3"]!.contains(alias) || SttLanguages.whisperCodes.contains(alias),
                  "alias target \(alias) is in a table")
    }
}

/// `onoats model`: what its environment holds, and the Download button's states.
@MainActor
private func testModelCommands() throws {
    let stage = Stage()
    let runner = FakeCommandRunner()
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
        environment: [
            "HF_HOME": "/cache/root", "XDG_CACHE_HOME": "/cache/xdg", "HF_HUB_DISABLE_XET": "0",
            "HF_TOKEN": "ignore", "HF_ENDPOINT": "ignore", "DEEPGRAM_API_KEY": "ignore",
            "SSL_CERT_FILE": "ignore", "STT_WS_TOKEN": "ignore", "DYLD_INSERT_LIBRARIES": "ignore",
            "STT_SERVICE": "whisper", "STT_MODEL": "small", "XDG_CONFIG_HOME": "/settings",
            "ONOATS_DATA_DIR": "/data", "https_proxy": "http://p:1",
        ],
        background: stage.runner, hop: stage.hop)
    var ends = 0
    let download = ModelDownload(
        commands: commands, now: { Date(timeIntervalSince1970: 5) }, onEnd: { ends += 1 })
    for arguments in [["model", "status", "--json"], ["model", "download"]] {
        try check(commands.spec(arguments)?.environment == [
            "HOME": "/fake/home", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
            "HF_HOME": "/cache/root", "XDG_CACHE_HOME": "/cache/xdg", "HF_HUB_DISABLE_XET": "1",
            "STT_SERVICE": "whisper", "STT_MODEL": "small", "XDG_CONFIG_HOME": "/settings",
            "ONOATS_DATA_DIR": "/data", "https_proxy": "http://p:1",
        ], "\(arguments): \(commands.spec(arguments)?.environment ?? [:])")
    }

    for (answer, state) in [
        (result(0, "done\n"), CommitState.saved),
        (result(1, "Could not download the model (TimeoutError).\n"),
         .failed("Could not download the model (TimeoutError).")),
        (result(2), .cliTooOld),
    ] {
        runner.script = { _ in answer }
        let before = ends
        download.start()
        try check(download.state == .saving && download.startedAt == Date(timeIntervalSince1970: 5), "running")
        download.start()
        try stage.settle()
        try check(download.state == state && download.startedAt == nil && ends == before + 1, "\(download.state)")
    }
    try check(runner.calls.map(\.arguments) == Array(repeating: ["model", "download"], count: 3), "one command each")

    // Cancel ends the command, whether it came before or after the start.
    runner.script = { _ in nil }
    for early in [true, false] {
        let before = runner.calls.count
        download.start()
        if !early { try stage.settleWhile { runner.calls.count == before } }
        download.cancel()
        try stage.settle()
        try check(download.state == .failed("Download cancelled."), "cancel, early \(early): \(download.state)")
    }
    try check(ends == 5, "every end is reported: \(ends)")
    download.cancel()

    // A download that finished before the Cancel arrived is a finished one.
    runner.script = { _ in result(0) }
    download.start()
    download.cancel()
    try stage.settle()
    try check(download.state == .saved, "a finished download was called cancelled")
}

@MainActor
private func testSpeakerLabelsSequence() throws {
    let stage = Stage()
    let runner = FakeCommandRunner()
    let writer = RecordingSink()
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
        environment: [
            "HF_HOME": "/cache/root", "HF_HUB_CACHE": "/cache/hub",
            "HUGGINGFACE_HUB_CACHE": "/cache/legacy", "XDG_CACHE_HOME": "/cache/xdg",
            "HF_HUB_DISABLE_XET": "0", "HF_TOKEN": "ignore", "DEEPGRAM_API_KEY": "ignore",
        ],
        background: stage.runner, hop: stage.hop)
    let sink = CommandSink(writer: writer, commands: commands)
    let (model, _) = makeChoices(sink: sink, runner: runner, stage: stage)
    let cachedFalse = result(0, #"{"schema":1,"repo_id":"x/y","cached":false}"#)
    let cachedTrue = result(0, #"{"schema":1,"repo_id":"x/y","cached":true}"#)

    // Not cached -> download -> cached -> written once, after the check.
    let downloaded = Flag()
    runner.script = { args in
        if args == ["diarizer", "download"] { downloaded.set(); return result(0, "done") }
        return downloaded.isSet ? cachedTrue : cachedFalse
    }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(runner.calls.map(\.arguments) == [
        ["diarizer", "status", "--json"], ["diarizer", "download"], ["diarizer", "status", "--json"],
    ], "status, download, status: \(runner.calls.map(\.arguments))")
    for call in runner.calls {
        try check(call.environment == [
            "HOME": "/fake/home", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
            "HF_HOME": "/cache/root", "HF_HUB_CACHE": "/cache/hub",
            "HUGGINGFACE_HUB_CACHE": "/cache/legacy", "XDG_CACHE_HOME": "/cache/xdg",
            "HF_HUB_DISABLE_XET": "1",
        ], "every diarizer command uses the recorder's cache without forwarding unrelated secrets")
    }
    try check(writer.choices == [.speakerLabels(true)] && model.speakerLabels && model.labelsState == .saved,
              "true is written only after the status reads cached")

    // The package that runs the model is missing: refuse before downloading, write nothing.
    let noExtra = result(0, #"{"schema":1,"repo_id":"x/y","cached":false,"extra_installed":false}"#)
    let writesBefore = writer.choices.count
    let callsBefore = runner.calls.count
    runner.script = { _ in noExtra }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(runner.calls.suffix(from: callsBefore).map(\.arguments) == [["diarizer", "status", "--json"]],
              "no package: no download")
    try check(writer.choices.count == writesBefore, "no package: nothing written")
    if case .failed(let why) = model.labelsState {
        try check(why.contains("speaker-label package"), "no package: says so (\(why))")
    } else { throw SttFailure(description: "no package: failed state expected, got \(model.labelsState)") }
    // An older CLI omits the field: unknown, so the flow goes on.
    try check(SttCommands.parseDiarizerStatus(Data(#"{"schema":1,"repo_id":"x","cached":true}"#.utf8))
                == DiarizerStatus(cached: true, extraInstalled: nil), "missing field reads as unknown")
    try check(SttCommands.parseDiarizerStatus(Data(#"{"schema":1,"repo_id":"x","cached":true,"extra_installed":true}"#.utf8))
                == DiarizerStatus(cached: true, extraInstalled: true), "field is read")
    runner.script = { _ in cachedTrue }

    // Already cached -> no download.
    let before = runner.calls.count
    runner.script = { _ in cachedTrue }
    model.setSpeakerLabels(false)  // off goes straight to the writer
    try stage.settle()
    try check(writer.choices.last == .speakerLabels(false) && !model.speakerLabels && runner.calls.count == before,
              "off needs no command")
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(!runner.calls.suffix(from: before).contains { $0.arguments == ["diarizer", "download"] },
              "a cached model is not downloaded again")
    try check(writer.choices.last == .speakerLabels(true), "cached model: written")

    // The model alone: fetched, and the setting stays as it was.
    model.setSpeakerLabels(false)
    try stage.settle()
    let choicesBefore = writer.choices.count
    var waiting: [Bool] = []
    model.onLabelsWaiting = { waiting.append($0) }
    model.setSpeakerLabels(true, saves: false)
    try stage.settle()
    try check(!model.speakerLabels && model.labelsState == .saved && !waiting.contains(true)
              && !writer.choices[choicesBefore...].contains(.speakerLabels(true)), "model only: \(writer.choices)")
    for (value, on) in [("1", true), ("0", false), ("", nil)] as [(String, Bool?)] {
        let set = SttChoicesModel(
            sink: sink, commands: commands, readConfig: { _ in nil }, environment: ["ONOATS_DIARIZATION": value])
        try check(set.labelsFromEnvironment == on, "ONOATS_DIARIZATION=\(value)")
    }
    // A pick waits for its model, and says so until it is saved.
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(waiting.contains(true) && waiting.last == false, "waiting: \(waiting)")
    model.onLabelsWaiting = nil

    // A failed download writes nothing.
    let writes = writer.choices.count
    model.setSpeakerLabels(false)
    try stage.settle()
    let afterOff = writer.choices.count
    runner.script = { args in args == ["diarizer", "download"] ? result(1, "network down") : cachedFalse }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(writer.choices.count == afterOff && !model.speakerLabels, "a failed download writes nothing")
    guard case .failed = model.labelsState else { throw SttFailure(description: "failed download state: \(model.labelsState)") }
    _ = writes

    // A download that reports success but is not cached writes nothing.
    runner.script = { args in args == ["diarizer", "download"] ? result(0) : cachedFalse }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(writer.choices.count == afterOff, "success without a cached model writes nothing")

    // Unreadable status writes nothing.
    runner.script = { _ in result(0, "garbage") }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(writer.choices.count == afterOff, "an unreadable status writes nothing")

    // Too-old CLI.
    runner.script = { _ in result(2) }
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(model.labelsState == .cliTooOld && !model.keyCommandTooOld && writer.choices.count == afterOff,
              "a CLI that exits 2 shows the too-old state and writes nothing")

    // Cancel during the download writes nothing and leaves the switch off.
    runner.script = { args in args == ["diarizer", "download"] ? nil : cachedFalse }
    model.setSpeakerLabels(true)
    try stage.settleWhile { !runner.calls.contains { $0.arguments == ["diarizer", "download"] } }
    try check(model.labelsState == .saving && model.downloadStartedAt != nil, "the download is shown as running")
    try check(model.canCancelDownload, "Cancel is offered")
    model.cancelSpeakerLabelDownload()
    try stage.settle()
    try check(writer.choices.count == afterOff && !model.speakerLabels, "a cancelled download writes nothing")
    guard case .failed(let reason) = model.labelsState, reason.contains("cancel") else {
        throw SttFailure(description: "cancel state: \(model.labelsState)")
    }
    try check(model.downloadStartedAt == nil, "the elapsed timer is gone")

    // The words Python accepts.
    for word in ["1", "true", "TRUE", "yes", "On", " on "] {
        try check(SttChoicesModel.isTrue(word), "\(word) reads as true")
    }
    for word in ["0", "false", "no", "off", "", "2", "enabled"] {
        try check(!SttChoicesModel.isTrue(word), "\(word) reads as false")
    }
    try check(!SttChoicesModel.isTrue(nil), "an absent key is false")
}

/// The three sinks, one choice of each kind: what each writes, and only that.
@MainActor
private func testEachChoiceWritesOnlyItsOwnKey() throws {
    let stage = Stage()
    let choices: [(SttChoice, [String])] = [
        (.service("deepgram"), ["stt.service"]),
        (.webSocketModel(host: "127.0.0.1", port: 9), ["stt.ws_host", "stt.ws_port"]),
        (.language("ja"), ["stt.language"]),
        (.speakerLabels(false), ["stt.diarization"]),
    ]
    for (choice, keys) in choices {
        // Write now.
        var writes: [String] = []
        let now = WriteNowSink(write: { edits in writes += edits.map { "\($0.section).\($0.key)" } })
        var state: CommitState = .idle
        now.commit(choice) { state = $0 }
        try check(writes == keys && state == .saved, "write now: \(choice) wrote \(writes)")
        // Command: the same writes for a config choice.
        var commandWrites: [String] = []
        let writer = WriteNowSink(write: { edits in commandWrites += edits.map { "\($0.section).\($0.key)" } })
        let runner = FakeCommandRunner()
        let command = CommandSink(
            writer: writer,
            commands: SttCommands(runner: runner, cliPath: { "/x" }, background: stage.runner, hop: stage.hop))
        command.commit(choice) { state = $0 }
        try check(commandWrites == keys && runner.calls.isEmpty && state == .saved,
                  "command: \(choice) wrote \(commandWrites) and ran \(runner.calls.count) commands")
        // Hold: nothing is written.
        let hold = HoldSink()
        hold.commit(choice) { state = $0 }
        try check(state == .held && hold.held == [choice], "hold keeps \(choice)")
    }
    let hold = HoldSink()
    hold.commit(.language("ja")) { _ in }
    hold.commit(.language("de")) { _ in }
    try check(hold.held == [.language("de")], "hold keeps the latest choice of a kind")
    // The key through the hold sink stays in memory, in a SecretText.
    hold.commit(.deepgramKey(SecretText(sentinel), skipCheck: false)) { _ in }
    try check(!"\(hold.held)".contains(sentinel), "a held key does not print")
    hold.discard()
    try check(hold.held.isEmpty, "discard forgets the choices")

    // Two keys that belong together are committed together: a refused edit leaves
    // the file as it was, and a good pair lands in one write.
    do {
        let url = ConfigStore.configURL
        let base = "# mine\n[stt]\nws_host = \"127.0.0.1\"\nws_port = \"1\"\n"
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try base.write(to: url, atomically: true, encoding: .utf8)
        var refused = false
        do {
            try ConfigStore.writeValues([
                ConfigEdit(section: "stt", key: "ws_host", value: "10.0.0.2"),
                ConfigEdit(section: "stt", key: "ws_port", value: "9\n[evil]"),
            ])
        } catch { refused = true }
        try check(refused, "a control character in the second edit is refused")
        try check((try String(contentsOf: url, encoding: .utf8)) == base,
                  "the first edit is not left behind when the second is refused")
        try ConfigStore.writeValues([
            ConfigEdit(section: "stt", key: "ws_host", value: "10.0.0.2"),
            ConfigEdit(section: "stt", key: "ws_port", value: "9"),
        ])
        try check(ConfigStore.readValue(section: "stt", key: "ws_host") == "10.0.0.2"
                  && ConfigStore.readValue(section: "stt", key: "ws_port") == "9",
                  "both keys land in one write")
        try check((try String(contentsOf: url, encoding: .utf8)).hasPrefix("# mine\n"), "comments survive")
    }

    // The real ConfigStore: each write touches its own lines and nothing else.
    let original = "# mine\n[stt]\nservice = \"whisper\"\nlanguage = \"en\"\n[storage]\ndata_dir = \"/d\"\n"
    try FileManager.default.createDirectory(
        at: ConfigStore.configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    for (choice, keys) in choices {
        try original.write(to: ConfigStore.configURL, atomically: true, encoding: .utf8)
        let sink = WriteNowSink()
        var state: CommitState = .idle
        sink.commit(choice) { state = $0 }
        try check(state == .saved, "ConfigStore saved \(choice): \(state)")
        let after = try String(contentsOf: ConfigStore.configURL, encoding: .utf8)
        let changed = Set(after.split(separator: "\n").map(String.init))
            .symmetricDifference(Set(original.split(separator: "\n").map(String.init)))
        let touched = Set(changed.compactMap { $0.split(separator: "=").first.map { $0.trimmingCharacters(in: .whitespaces) } })
        let expected = Set(keys.map { String($0.split(separator: ".").last!) })
        try check(touched.isSubset(of: expected), "\(choice) changed lines outside \(keys): \(changed)")
        try check(after.contains("# mine") && after.contains("data_dir = \"/d\""), "other lines survive")
    }
    try? FileManager.default.removeItem(at: ConfigStore.configURL)
}

/// Collects the lines a child's reading thread hands over.
private final class LineLog: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: [String] = []
    var lines: [String] {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }
    func add(_ line: String) {
        lock.lock()
        stored.append(line)
        lock.unlock()
    }
}

@MainActor
private func testSessionProcessOutputModes() throws {
    func run(_ script: String, _ output: SessionOutput, max: Int = 4096) throws -> SessionResult {
        try SessionProcess.run(
            SessionSpec(
                executable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", script],
                environment: ["PATH": "/usr/bin:/bin"], workingDirectory: URL(fileURLWithPath: "/"),
                maxOutputBytes: max, output: output),
            timeout: 20)
    }
    func text(_ data: Data) -> String { String(decoding: data, as: UTF8.self) }

    // Merged: one stream, nothing in `standardOutput`.
    let merged = try run("echo out; echo err >&2; echo out2", .merged)
    try check(text(merged.outputTail) == "out\nerr\nout2\n" && merged.standardOutput.isEmpty, "merged output")

    // Separate: each stream by itself, each with its own bound, neither blocks the other.
    let split = try run("echo warning >&2; echo onoats 1.9.0; echo late >&2; exit 3", .separate)
    try check(text(split.standardOutput) == "onoats 1.9.0\n", "stdout alone: \(text(split.standardOutput))")
    try check(text(split.outputTail) == "warning\nlate\n" && split.status == 3, "stderr alone")
    try check(!split.standardOutputTruncated && !split.outputTruncated, "nothing was cut")
    for (script, outCut, errCut) in [
        ("head -c 300000 /dev/zero | tr '\\0' x; echo E >&2", true, false),
        ("head -c 300000 /dev/zero | tr '\\0' x >&2; echo O", false, true),
    ] {
        let loud = try run(script, .separate)
        try check(loud.status == 0 && loud.standardOutputTruncated == outCut && loud.outputTruncated == errCut,
                  "each stream has its own bound: \(script)")
        try check(loud.standardOutput.count == (outCut ? 4096 : 2) && loud.outputTail.count == (errCut ? 4096 : 2),
                  "sizes: \(loud.standardOutput.count), \(loud.outputTail.count)")
    }

    // Lines: in order, split writes joined, empty lines kept, stderr apart; an
    // unfinished last line and one over the bound are dropped, the next ones are not.
    for (script, expected) in [
        ("printf 'a\\nb\\n'", ["a", "b"]),
        ("printf 'LEVEL 0.'; sleep 0.2; printf '25 0\\n'", ["LEVEL 0.25 0"]),
        ("printf 'a\\n\\nb\\n'; echo no >&2", ["a", "", "b"]),
        ("printf 'a\\nLEVEL 0.2'", ["a"]),
        ("printf '12345678\\n123456789\\nok\\n'", ["12345678", "ok"]),
        ("head -c 100000 /dev/zero | tr '\\0' x; printf '\\nok\\n'", ["ok"]),
        ("true", []),
    ] {
        let log = LineLog()
        let result = try run(script, .lines { log.add($0) }, max: script.contains("LEVEL 0.'") ? 64 : 8)
        try check(result.status == 0 && log.lines == expected, "lines of \(script): \(log.lines)")
        try check(result.standardOutput.isEmpty, "lines are not kept")
    }

    // A line arrives while the child still runs, and none after `wait()` returned,
    // although a helper outside the group keeps the pipe and goes on writing.
    let log = LineLog()
    let child = try SessionProcess.start(SessionSpec(
        executable: URL(fileURLWithPath: "/usr/bin/perl"),
        arguments: ["-e", """
            $| = 1; print "first\\n"; sleep 1;
            if (!fork) { setpgrp(0, 0); for (1..50) { print "helper\\n"; select(undef, undef, undef, 0.1); } }
            """],
        environment: [:], workingDirectory: URL(fileURLWithPath: "/"), output: .lines { log.add($0) }))
    let by = Date().addingTimeInterval(5)
    while log.lines.isEmpty, Date() < by { Thread.sleep(forTimeInterval: 0.01) }
    try check(log.lines == ["first"] && child.isRunning, "the first line came before the exit: \(log.lines)")
    try check(child.wait().status == 0, "the leader ended")
    let atEnd = log.lines.count
    try check(atEnd > 1, "the helper's lines were read while wait() drained")
    Thread.sleep(forTimeInterval: 0.5)
    try check(log.lines.count == atEnd, "no line after wait() returned")
}

@MainActor
private func testSessionProcessRealSpawns() throws {
    let work = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("onoats-sp-\(UUID().uuidString.prefix(6))")
    try FileManager.default.createDirectory(at: work, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: work) }
    let sh = URL(fileURLWithPath: "/bin/sh")
    func spec(_ script: String, input: Data? = nil, inherited: [Int32] = [], max: Int = 4096) -> SessionSpec {
        SessionSpec(
            executable: sh, arguments: ["-c", script], environment: ["PATH": "/usr/bin:/bin"],
            workingDirectory: work, standardInput: input, inheritedDescriptors: inherited, maxOutputBytes: max)
    }
    func text(_ r: SessionResult) -> String { String(decoding: r.outputTail, as: UTF8.self) }

    // Own session and process group; cwd; payload on stdin; environment is explicit.
    let child = try SessionProcess.start(spec("ps -o pgid= -p $$; pwd -P; cat; echo \"[$HOME]\"", input: Data("payload\n".utf8)))
    let pid = child.pid
    let r = child.wait()
    let lines = text(r).split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
    try check(r.status == 0, "exit 0, got \(r.status): \(text(r))")
    try check(lines.first == String(pid), "the child leads its own process group (pgid \(lines.first ?? "?") vs pid \(pid))")
    try check(lines.contains { URL(fileURLWithPath: $0).resolvingSymlinksInPath().path == work.resolvingSymlinksInPath().path }, "the working directory is the one asked for: \(lines)")
    try check(lines.contains("payload"), "the payload reached standard input")
    try check(lines.contains("[]"), "nothing is inherited from the app's environment")

    let idle = try SessionProcess.start(spec("sleep 60"))
    try check(getsid(idle.pid) == idle.pid && getsid(0) != idle.pid, "the child leads its own session")
    _ = idle.terminate(grace: 1)
    let input = try SessionProcess.run(spec("stat -f %Hr,%Lr; stat -f %Hr,%Lr /dev/null"), timeout: 10)
    let devices = text(input).split(separator: "\n")
    try check(devices.count == 2 && devices[0] == devices[1], "standard input is /dev/null: \(text(input))")

    // A descriptor above 2 carries the parent's file only when explicitly inherited.
    let fixture = work.appendingPathComponent("descriptor-fixture")
    let opened = open(fixture.path, O_CREAT | O_EXCL | O_RDONLY, 0o600)
    defer { if opened >= 0 { Darwin.close(opened) } }
    try check(opened > 2, "a descriptor above 2 was opened")
    var identity = stat()
    try check(fstat(opened, &identity) == 0, "the parent descriptor has a file identity")
    // Inspect the exact descriptor without shell redirections, which can reuse its number.
    let probeDescriptor = """
        my ($fd, $device, $inode) = @ARGV;
        my $handle;
        my @identity = open($handle, '<&=', $fd) ? stat($handle) : ();
        print @identity && $identity[0] eq $device && $identity[1] eq $inode ? "inherited\\n" : "absent\\n";
        """
    func probeInheritance(_ inherited: [Int32]) throws -> SessionResult {
        try SessionProcess.run(SessionSpec(
            executable: URL(fileURLWithPath: "/usr/bin/perl"),
            arguments: ["-e", probeDescriptor, String(opened), String(identity.st_dev), String(identity.st_ino)],
            environment: [:], workingDirectory: work, inheritedDescriptors: inherited), timeout: 10)
    }
    let closed = try probeInheritance([])
    try check(closed.status == 0 && text(closed) == "absent\n", "a parent descriptor is closed in the child: \(closed.status) \(text(closed))")
    let named = try probeInheritance([opened])
    try check(named.status == 0 && text(named) == "inherited\n", "a named descriptor is inherited at the same number: \(named.status) \(text(named))")

    // More than a pipe buffer on stderr keeps a 4 KB tail and the child finishes.
    let loud = try SessionProcess.run(
        spec("head -c 300000 /dev/zero | tr '\\0' x >&2; echo END >&2"), timeout: 20)
    try check(loud.status == 0 && loud.outputTail.count == 4096 && loud.outputTruncated && text(loud).hasSuffix("END\n"),
              "a chatty child keeps a 4 KB tail: \(loud.outputTail.count) bytes, truncated \(loud.outputTruncated)")

    // A grandchild dies with the group.
    let group = try SessionProcess.start(spec("sleep 60 & echo $!; wait"))
    var grandchild: pid_t = 0
    let seenBy = Date().addingTimeInterval(5)
    while grandchild == 0, Date() < seenBy {
        Thread.sleep(forTimeInterval: 0.05)
        // The pid is on the tail once printed; read it through a second runner-free way: kill -0 below.
        if kill(group.pid, 0) == 0, let p = readGrandchild(of: group.pid) { grandchild = p }
    }
    try check(grandchild > 0, "the grandchild was found")
    try check(SessionRegistry.shared.count >= 1, "the registry holds the running child")
    _ = group.terminate(grace: 1)
    var gone = false
    for _ in 0..<60 {
        if kill(grandchild, 0) != 0 && errno == ESRCH { gone = true; break }
        Thread.sleep(forTimeInterval: 0.05)
    }
    try check(gone, "the grandchild was killed with the group")

    // A lock inherited by a child outlives the parent's own descriptor.
    let lockURL = work.appendingPathComponent(".lock")
    let lockFD = open(lockURL.path, O_CREAT | O_RDWR, 0o600)
    try check(lockFD > 2 && flock(lockFD, LOCK_EX | LOCK_NB) == 0, "the lock was taken")
    let orphan = try SessionProcess.start(spec("sleep 60", inherited: [lockFD]))
    Darwin.close(lockFD)
    let probe = open(lockURL.path, O_RDWR)
    try check(flock(probe, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK,
              "an orphan keeps the lock after the app's descriptor is gone")
    _ = orphan.terminate(grace: 1)
    var freed = false
    for _ in 0..<40 {
        if flock(probe, LOCK_EX | LOCK_NB) == 0 { freed = true; break }
        Thread.sleep(forTimeInterval: 0.05)
    }
    Darwin.close(probe)
    try check(freed, "the lock is free once the orphan exits")
    try check(SessionRegistry.shared.isEmpty, "the registry is empty after every child is reaped")
}

/// The child of `parent` that is a `sleep`, found with `ps`.
private func readGrandchild(of parent: pid_t) -> pid_t? {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/ps")
    process.arguments = ["-o", "pid=,ppid=,comm=", "-ax"]
    let pipe = Pipe()
    process.standardOutput = pipe
    guard (try? process.run()) != nil else { return nil }
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    for line in String(decoding: data, as: UTF8.self).split(separator: "\n") {
        let parts = line.split(separator: " ", omittingEmptySubsequences: true)
        if parts.count >= 3, pid_t(parts[1]) == parent, parts[2].hasSuffix("sleep") { return pid_t(parts[0]) }
    }
    return nil
}

/// A command stopped by its time limit says so (the result's `timedOut`), and one
/// that ended by itself with a failing status does not.
@MainActor
private func testTimeLimitMarksTheResult() throws {
    final class Box: @unchecked Sendable {
        private let lock = NSLock()
        private var stored: SessionResult?
        var value: SessionResult? { lock.lock(); defer { lock.unlock() }; return stored }
        func set(_ r: SessionResult) { lock.lock(); stored = r; lock.unlock() }
    }
    let stage = Stage()
    let runner = FakeCommandRunner()
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
        background: stage.runner, hop: stage.hop)

    // Never exits by itself: the timer cancels it, which the fake reports as signaled.
    runner.script = { _ in nil }
    let slow = Box()
    commands.run(["deepgram-key", "status"], timeout: 0.2) { outcome in
        if case .success(let r) = outcome { slow.set(r) }
    }
    try stage.settleWhile { slow.value == nil }
    try check(slow.value?.timedOut == true && slow.value?.wasSignaled == true,
              "a command stopped by the time limit is marked timed out: \(String(describing: slow.value))")
    guard let stopped = slow.value, case .failed(let text) = SttCommands.failure(stopped, secret: nil) else {
        throw SttFailure(description: "a timed-out command is a failure")
    }
    try check(text.contains("too long"), "the failure says the command took too long: \(text)")

    // Fails by itself before the limit: not a timeout.
    runner.script = { _ in result(1, "boom") }
    let quick = Box()
    commands.run(["deepgram-key", "status"], timeout: 30) { outcome in
        if case .success(let r) = outcome { quick.set(r) }
    }
    try stage.settleWhile { quick.value == nil }
    try check(quick.value?.timedOut == false, "a command that failed by itself did not time out")
}

/// A choice a hold sink keeps is not on disk, so `refresh()` must not read the
/// file back over it (first run, which has no `config.toml` yet).
@MainActor
private func testRefreshKeepsHeldChoices() throws {
    let stage = Stage()
    let (model, _) = makeChoices(
        sink: HoldSink(), runner: FakeCommandRunner(), stage: stage,
        config: ["stt.service": "whisper", "stt.language": "en"])
    model.pickService("deepgram")
    try stage.settle()
    try check(model.service == "deepgram", "a held service shows after the pick")
    model.refresh()
    try stage.settle()
    try check(model.service == "deepgram", "refresh keeps the held service: \(model.service)")
    model.pickLanguage("de")
    model.setSpeakerLabels(true)
    model.refresh()
    try stage.settle()
    try check(model.language == "de" && model.speakerLabels,
              "refresh keeps the held language and speaker labels")
}

/// The language picker's selection always names one of its entries.
/// A shared `[stt].model` that names another service's model is not this service's,
/// as the recorder reads it (`file_stt_model`), so the language menu must not
/// follow it.
@MainActor
private func testLanguageMenuFollowsTheModelThatIsTheServices() throws {
    let stage = Stage()
    func codes(_ config: [String: String], env: [String: String] = [:]) -> [String] {
        let (model, _) = makeChoices(
            sink: RecordingSink(), runner: FakeCommandRunner(), stage: stage,
            config: config, environment: env)
        return model.languageChoices.map(\.code)
    }
    let base = ["stt.language": "en"]
    // Whisper's name left in the shared key while Deepgram is the service.
    try check(
        codes(base.merging(["stt.service": "deepgram", "stt.model": "large-v3"]) { $1 })
            == codes(base.merging(["stt.service": "deepgram"]) { $1 }),
        "Deepgram ignores a shared Whisper model name")
    // Deepgram's name left in the shared key while Whisper is the service.
    try check(
        codes(base.merging(["stt.service": "whisper", "stt.model": "nova-3"]) { $1 })
            == codes(base.merging(["stt.service": "whisper"]) { $1 }),
        "Whisper ignores a shared Deepgram model name")
    // A shared name that is the service's own still applies.
    try check(
        codes(base.merging(["stt.service": "deepgram", "stt.model": "nova"]) { $1 })
            != codes(base.merging(["stt.service": "deepgram"]) { $1 }),
        "a shared name that is Deepgram's still selects its languages")
    // A custom name has no owner, so each service reads it; its own table wins.
    try check(
        codes(base.merging(["stt.service": "deepgram", "stt.model": "my-model",
                            "stt.deepgram.model": "nova"]) { $1 })
            == codes(base.merging(["stt.service": "deepgram", "stt.model": "nova"]) { $1 }),
        "the service's own table beats the shared key")
    // STT_MODEL outranks the file, as for the recorder.
    try check(
        codes(base.merging(["stt.service": "deepgram", "stt.model": "nova-3"]) { $1 },
              env: ["STT_MODEL": "nova"])
            == codes(base.merging(["stt.service": "deepgram", "stt.model": "nova"]) { $1 }),
        "STT_MODEL outranks the file")
    try check(
        !codes(base.merging(["stt.service": "whisper", "stt.deepgram.model": "nova-3"]) { $1 },
               env: ["STT_SERVICE": " Deepgram ", "STT_MODEL": "\nnova-2-phonecall\n"]).contains("fr"),
        "the effective service and env model control the available languages")
}

/// The radio follows the configured address, not the last click.
@MainActor
private func testPickedModelFollowsTheConfig() throws {
    let stage = Stage()
    let a = ToolbarModel(id: "a", state: "ready", host: "127.0.0.1", port: 10065, apiStartAvailable: false)
    let b = ToolbarModel(id: "b", state: "ready", host: "127.0.0.1", port: 9865, apiStartAvailable: false)
    let stopped = ToolbarModel(id: "c", state: "stopped", host: nil, port: nil, apiStartAvailable: true)
    @MainActor func build(_ config: [String: String], env: [String: String] = [:], sink: RecordingSink? = nil)
        -> SttChoicesModel
    {
        let sink = sink ?? RecordingSink()
        let (model, _) = makeChoices(
            sink: sink, runner: FakeCommandRunner(), stage: stage,
            config: config, environment: env, toolbar: .models([a, b, stopped]))
        return model
    }
    let configured = ["stt.service": "websocket", "stt.ws_host": "127.0.0.1", "stt.ws_port": "9865"]
    let reopened = build(configured)
    try check(reopened.pickedModel == nil, "no mark before the toolbar has answered")
    reopened.refresh()
    try stage.settle()
    try check(reopened.pickedModel == "b", "a reopened Settings marks the configured model: \(String(describing: reopened.pickedModel))")

    let none = build(["stt.service": "websocket", "stt.ws_host": "127.0.0.1", "stt.ws_port": "1"])
    none.refresh()
    try stage.settle()
    try check(none.pickedModel == nil, "an address the toolbar does not list marks nothing")

    for outranking in [["STT_WS_HOST": "10.0.0.2"], ["STT_WS_URI": "ws://x/"], ["STT_WS_SOCKET": "/s"]] {
        let outranked = build(configured, env: outranking)
        outranked.refresh()
        try stage.settle()
        try check(outranked.pickedModel == nil, "\(outranking) outranks host and port: no mark")
    }

    var config = configured
    var failWrite = true
    let writer = WriteNowSink { edits in
        if failWrite { throw SttFailure(description: "disk full") }
        for edit in edits { config["\(edit.section).\(edit.key)"] = edit.value }
    }
    let commands = SttCommands(cliPath: { "/fake/onoats" }, environment: [:])
    let model = SttChoicesModel(
        sink: writer, commands: commands, background: stage.runner, hop: stage.hop,
        fetchToolbar: { .models([a, b, stopped]) },
        readConfig: { config[$0.joined(separator: ".")] }, environment: [:])
    model.refresh()
    try stage.settle()
    model.pick(a)
    try check(model.pickedModel == "b", "a failed save keeps the saved selection")
    failWrite = false
    model.pick(a)
    try check(model.pickedModel == "a", "a saved pick shows at once")
    model.manualHost = "127.0.0.1"
    model.manualPort = "9865"
    model.saveManualAddress()
    try check(model.pickedModel == "b", "a manual save updates the selection")
    model.manualPort = "1"
    model.saveManualAddress()
    try check(model.pickedModel == nil, "a saved address outside the list clears the selection")

    let (held, _) = makeChoices(
        sink: HoldSink(), runner: FakeCommandRunner(), stage: stage,
        config: configured, toolbar: .models([a, b]))
    held.refresh()
    try stage.settle()
    held.pick(a)
    held.refresh()
    try stage.settle()
    try check(held.pickedModel == "a", "first run selects the held endpoint after refresh")
}

@MainActor
private func testLanguageSelectionMatchesAnEntry() throws {
    let stage = Stage()
    func selection(_ service: String, _ language: String) -> (String, [String]) {
        let (model, _) = makeChoices(
            sink: RecordingSink(), runner: FakeCommandRunner(), stage: stage,
            config: ["stt.service": service, "stt.language": language])
        return (model.languageSelection, model.languageChoices.map(\.code))
    }
    for (service, language, expected) in [
        ("deepgram", "multi", "auto"), ("deepgram", "Auto", "auto"), ("whisper", "MULTI", "auto"),
        ("whisper", "EN", "en"), ("whisper", "German", "German"), ("deepgram", "de", "de"),
    ] {
        let (chosen, codes) = selection(service, language)
        try check(chosen == expected && codes.contains(chosen),
                  "\(service) \(language): selection \(chosen) must be one of \(codes.prefix(5))")
    }
    // The recorder lower-cases and trims the service name.
    let (model, _) = makeChoices(
        sink: RecordingSink(), runner: FakeCommandRunner(), stage: stage,
        config: ["stt.service": " Deepgram "])
    try check(model.service == "deepgram", "the service is read as the recorder reads it")
}

/// Standard output and error share one pipe: a line ahead of the answer must not
/// hide it, and Cancel stops a switch that is only being confirmed as cached.
@MainActor
private func testNoisyOutputAndCancelDuringStatus() throws {
    let stage = Stage()
    let runner = FakeCommandRunner()
    let writer = RecordingSink()
    let commands = SttCommands(
        runner: runner, cliPath: { "/fake/onoats" }, home: "/fake/home",
        background: stage.runner, hop: stage.hop)
    let (model, _) = makeChoices(
        sink: CommandSink(writer: writer, commands: commands), runner: runner, stage: stage,
        config: ["stt.service": "deepgram"])
    let noise = "WARNING config: something\n"
    runner.script = { args in
        args.contains("status") && args.contains("--json")
            ? result(0, noise + #"{"schema":1,"repo_id":"x/y","cached":true}"# + "\n")
            : result(0, noise + "saved\n")
    }
    model.refreshKeyStatus()
    try stage.settle()
    try check(model.keySaved == true, "a warning ahead of `saved` does not hide it")
    model.setSpeakerLabels(true)
    try stage.settle()
    try check(writer.choices == [.speakerLabels(true)], "a warning ahead of the JSON does not hide it")

    // Cancel pressed while the status is being read, the model already cached.
    model.setSpeakerLabels(false)
    try stage.settle()
    let before = writer.choices.count
    model.setSpeakerLabels(true)
    try check(model.canCancelDownload, "Cancel is offered while the status is read")
    model.cancelSpeakerLabelDownload()
    try stage.settle()
    try check(writer.choices.count == before && !model.speakerLabels, "a cancelled switch writes nothing")
    guard case .failed(let reason) = model.labelsState, reason.contains("cancel") else {
        throw SttFailure(description: "cancel during status: \(model.labelsState)")
    }
}

@MainActor
func runSttChoicesHarness() throws {
    try testToolbarClient()
    try testPicksWriteOnlyHostAndPort()
    try testDeepgramKeyHandling()
    try testKeyMutationSerializesAndInvalidatesStatus()
    try testKeyStatusAfterAKeyThatWasNotSaved()
    try testLanguageMenus()
    try testSpeakerLabelsSequence()
    try testModelCommands()
    try testEachChoiceWritesOnlyItsOwnKey()
    try testSessionProcessOutputModes()
    try testSessionProcessRealSpawns()
    try testTimeLimitMarksTheResult()
    try testRefreshKeepsHeldChoices()
    try testLanguageSelectionMatchesAnEntry()
    try testPickedModelFollowsTheConfig()
    try testLanguageMenuFollowsTheModelThatIsTheServices()
    try testNoisyOutputAndCancelDuringStatus()
    print("SttChoicesHarness: ok")
}
