// Harness for `RuntimeInstaller.swift`, run by `native/test_runtime_installer.sh`.
// Each case has its own home. The bundle's `uv` is a shell script that records how it
// was called and builds a small fake venv, so spawns, descriptors, signals, locks and
// files are real, and nothing reaches the network or the user's own runtime.
import Darwin
import Foundation

private struct Failure: Error, CustomStringConvertible { let description: String }

private func check(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
    if !(try condition()) { throw Failure(description: message) }
}

private func equal<T: Equatable>(_ a: T, _ b: T, _ message: String) throws {
    if a != b { throw Failure(description: "\(message): \(a) is not \(b)") }
}

// MARK: Faults

/// The production effects, with a journal of the changes and a way to stop them all, as
/// a crash does: from then on nothing changes on disk any more.
private final class FaultyOps: RuntimeInstallerOps, @unchecked Sendable {
    private let real = NativeRuntimeOps()
    private let lock = NSLock()
    private var changes: [String] = []
    private var started: [SessionSpec] = []
    private var dead = false
    var crashAt: Int?
    /// This change fails, as on a full disk.
    var failing: String?
    var machineOverride: RuntimeMachine?
    var ids: [String] = []
    /// Called before each change, on the thread that makes it.
    var willChange: (@Sendable (String) -> Void)?

    struct Crash: Error {}

    var journal: [String] { lock.withLock { changes } }
    var spawned: [SessionSpec] { lock.withLock { started } }
    var crashed: Bool { lock.withLock { dead } }

    func change(_ name: String) throws {
        willChange?(name)
        try lock.withLock {
            if dead { throw Crash() }
            if changes.count == crashAt {
                dead = true
                throw Crash()
            }
            if name == failing { throw Failure(description: "No space left on device") }
            changes.append(name)
        }
    }

    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        try change("start \(spec.arguments.first ?? "")")
        lock.withLock { started.append(spec) }
        return try real.start(spec)
    }
    func machine(storageAt url: URL) -> RuntimeMachine { machineOverride ?? real.machine(storageAt: url) }
    func kind(of url: URL) throws -> RuntimeFileKind { try real.kind(of: url) }
    func names(in directory: URL) throws -> [String] { try real.names(in: directory) }
    func readFile(_ url: URL, maxBytes: Int) throws -> Data { try real.readFile(url, maxBytes: maxBytes) }
    func linkTarget(of url: URL) throws -> String { try real.linkTarget(of: url) }
    func isNamedByProcess(_ text: String) throws -> Bool { try real.isNamedByProcess(text) }
    func isRunnable(_ url: URL) -> Bool { real.isRunnable(url) }
    func makeDirectory(_ url: URL) throws {
        try change("mkdir \(url.lastPathComponent)")
        try real.makeDirectory(url)
    }
    func makeNewDirectory(_ url: URL) throws -> Bool {
        try change("new directory")
        return try real.makeNewDirectory(url)
    }
    func writeNewFile(_ data: Data, to url: URL, mode: UInt16) throws {
        try change("write \(url.lastPathComponent)")
        try real.writeNewFile(data, to: url, mode: mode)
    }
    func makeSymlink(at url: URL, to target: String) throws {
        try change("symlink")
        try real.makeSymlink(at: url, to: target)
    }
    func rename(_ source: URL, to destination: URL) throws {
        try change("rename to \(destination.lastPathComponent)")
        try real.rename(source, to: destination)
    }
    func remove(_ url: URL) throws {
        try change("remove")
        try real.remove(url)
    }
    func lock(_ url: URL) throws -> (any RuntimeLock)? {
        try change("lock")
        return try real.lock(url)
    }
    func newInstallID() -> String {
        lock.withLock { ids.isEmpty ? real.newInstallID() : ids.removeFirst() }
    }
}

// MARK: World

@MainActor
private final class World {
    static var base = URL(fileURLWithPath: "/")
    static var native = URL(fileURLWithPath: "/")
    private static var count = 0

    let home: URL
    let bundle: RuntimeBundle
    var ops = FaultyOps()
    let gate = AdmissionGate()
    var recorderFree: Bool? = true
    var appVersion = "1.9.0"
    var environment: [String: String] = [:]
    var config: [String: String] = [:]
    var configError: Error?
    var changedTo: [RuntimeStatus] = []
    var outcomes: [RuntimeInstallOutcome] = []
    var helperTimeout: TimeInterval = 30
    var versionTimeout: TimeInterval = 30
    private(set) var installer: RuntimeInstaller!

    init() throws {
        Self.count += 1
        // With a space, as in "Application Support".
        home = Self.base.appendingPathComponent("case \(Self.count)")
        bundle = try makeFakeBundle(in: home, native: Self.native)
        relaunch()
    }

    var root: URL { home.appendingPathComponent(RuntimeStore.rootRelative) }

    /// A new app process over the same home.
    func relaunch(ops newOps: FaultyOps = FaultyOps()) {
        ops = newOps
        var env = environment
        env["HOME"] = home.path
        installer = RuntimeInstaller(
            store: RuntimeStore(root: root, bundle: bundle, ops: ops, log: { _ in }),
            appVersion: appVersion,
            host: .init(
                isRecorderFree: { [unowned self] in recorderFree },
                runtimeChanged: { [unowned self] in changedTo.append($0) },
                isConfigKeySet: { [unowned self] in config["\($0).\($1)"] != nil },
                writeConfig: { [unowned self] edits in
                    try ops.change("config")
                    if let configError { throw configError }
                    for edit in edits { config["\(edit.section).\(edit.key)"] = edit.value }
                }),
            admission: gate, home: home.path, environment: env,
            helperTimeout: helperTimeout, versionTimeout: versionTimeout)
    }

    func hook(_ step: String, _ script: String) throws {
        try Data(script.utf8).write(to: home.appendingPathComponent("control/\(step).sh"))
    }
    func unhook(_ step: String) throws {
        try FileManager.default.removeItem(at: home.appendingPathComponent("control/\(step).sh"))
    }

    func text(_ relative: String) -> String? {
        try? String(contentsOf: home.appendingPathComponent(relative), encoding: .utf8)
    }
    /// The arguments of each `uv` run.
    var calls: [[String]] {
        (0...).lazy.map { self.text("control/calls/\($0).argv") }.prefix { $0 != nil }
            .map { $0!.split(separator: "\n", omittingEmptySubsequences: false).dropLast().map(String.init) }
    }
    func environment(ofCall index: Int) -> [String: String] {
        Self.parse(text("control/calls/\(index).env") ?? "")
    }
    static func parse(_ text: String) -> [String: String] {
        var env: [String: String] = [:]
        for line in text.split(separator: "\n") {
            let pair = line.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
            // What bash itself sets.
            if pair.count == 2, !["PWD", "SHLVL", "_", "OLDPWD"].contains(String(pair[0])) {
                env[String(pair[0])] = String(pair[1])
            }
        }
        return env
    }

    var entries: Set<String> {
        Set((try? FileManager.default.contentsOfDirectory(atPath: root.path)) ?? [])
    }
    var versions: Set<String> { entries.filter { RuntimeDirectoryName($0) != nil } }
    var current: String? {
        try? FileManager.default.destinationOfSymbolicLink(atPath: root.appendingPathComponent("current").path)
    }
    func status(_ service: String = "websocket") -> RuntimeStatus {
        installer.store.status(appVersion: appVersion, service: service)
    }

    func wait(_ what: String, seconds: TimeInterval = 20, until done: () -> Bool) throws {
        let deadline = Date().addingTimeInterval(seconds)
        while !done() {
            guard Date() < deadline else {
                throw Failure(description: "timed out: \(what); state \(String(describing: installer.state))")
            }
            RunLoop.main.run(until: Date().addingTimeInterval(0.005))
        }
    }
    func settle() throws {
        try wait("the install ends") { !installer.isInstalling }
        // A stray second result would arrive now.
        RunLoop.main.run(until: Date().addingTimeInterval(0.02))
    }

    func request(
        _ service: String = "websocket", kind: RuntimeInstallRequest.Kind = .firstInstall,
        config: [RuntimeConfigChange] = []
    ) -> RuntimeInstallRequest {
        RuntimeInstallRequest(
            kind: kind, service: service, installed: status(service).installed, config: config)
    }

    func ask(_ request: RuntimeInstallRequest) throws {
        installer.begin(request) { [unowned self] in outcomes.append($0) }
        try wait("the consent question") { installer.state == .needsConsent(request) }
    }

    /// Consent and run to the end.
    func install(_ request: RuntimeInstallRequest) throws {
        try ask(request)
        installer.consent()
        try settle()
    }

    /// The model's first gather of a launch.
    func firstPoll(_ service: String = "websocket") throws {
        installer.noteStatus(status(service))
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    }
}

private func edit(_ key: String, _ value: String, section: String = "stt") -> ConfigEdit {
    ConfigEdit(section: section, key: key, value: value)
}

private func processExists(_ pid: Int32) -> Bool { kill(pid, 0) == 0 }

// MARK: Cases

@MainActor
private func testNamesAndVersions() throws {
    for (text, good) in [
        ("1.9.0-0123abcd", true), ("1.10.0-ffffffff", true), ("1.9.0", false), ("1.9.0-", false),
        ("1.9.0-0123ABCD", false), ("1.9.0-0123abc", false), ("1.9.0-0123abcde", false),
        ("1.9-0123abcd", false), ("1.9.0-L-all", false), ("../1.9.0-0123abcd", false),
        ("1.9.0-0123abcd/", false), ("", false), ("1.9.٣-0123abcd", false), ("a.b.c-0123abcd", false),
    ] {
        try equal(RuntimeDirectoryName(text) != nil, good, "directory name '\(text)'")
    }
    func parsed(_ output: String, status: Int32 = 0, truncated: Bool = false) -> String? {
        RuntimeVersion.parse(SessionResult(
            status: status, outputTail: Data("a warning\n".utf8), outputTruncated: false,
            wasSignaled: false, timedOut: false, standardOutput: Data(output.utf8),
            standardOutputTruncated: truncated))
    }
    try equal(parsed("onoats 1.10.0\n"), "1.10.0", "a good version line")
    for bad in ["", "\n", "onoats 1.9.0", "onoats 1.9.0\n\n", "onoats 1.9.0\nmore\n", "\nonoats 1.9.0\n",
                "Onoats 1.9.0\n", "onoats 1.9\n", "onoats 1.9.0rc1\n", "onoats 1.9.0 \n", "onoats  1.9.0\n",
                "onoats 1.9.0\r\n", "uv 1.9.0\n"] {
        try equal(parsed(bad), nil, "version output \(bad.debugDescription)")
    }
    try equal(parsed("onoats 1.9.0\n", status: 1), nil, "a failed version command")
    try equal(parsed("onoats 1.9.0\n", truncated: true), nil, "a cut-off version output")
}

@MainActor
private func testPreflight() throws {
    func machine(arm: Bool = true, _ major: Int = 27, _ minor: Int = 0, free: Int64? = 1 << 40) -> RuntimeMachine {
        RuntimeMachine(
            isAppleSilicon: arm,
            system: OperatingSystemVersion(majorVersion: major, minorVersion: minor, patchVersion: 0),
            freeBytes: free)
    }
    let need = RuntimePreflight.requiredBytes
    for (facts, kind) in [
        (machine(), "ok"), (machine(14, 4), "ok"), (machine(15, 0), "ok"), (machine(free: need), "ok"),
        (machine(free: nil), "ok"), (machine(14, 3), "unsupported"), (machine(13, 9), "unsupported"),
        (machine(arm: false), "unsupported"), (machine(free: need - 1), "space"), (machine(free: 0), "space"),
    ] {
        let world = try World()
        world.ops.machineOverride = facts
        let request = world.request()
        world.installer.begin(request)
        try world.wait("preflight") { world.installer.state != nil }
        switch (kind, world.installer.state) {
        case ("ok", .needsConsent), ("unsupported", .unsupported), ("space", .failed): break
        default: throw Failure(description: "preflight of \(facts): \(String(describing: world.installer.state))")
        }
        world.installer.consent()
        if kind != "ok" {
            try check(!world.installer.isInstalling, "consent after a refused preflight")
            try equal(world.ops.journal, [], "a refused preflight changes nothing")
        }
        if kind == "space" {
            world.ops.machineOverride = machine()
            world.installer.retry()
            try world.wait("retry of preflight") { world.installer.state == .needsConsent(request) }
        }
        if kind == "ok" { try world.settle() }
    }

    // Asked again while the check still runs: one check, and the last question gets the answer.
    let world = try World()
    var answered: [String] = []
    world.installer.preflight { answered.append("first") }
    world.installer.preflight { answered.append("second") }
    try world.wait("the answer") { !answered.isEmpty }
    world.installer.preflight { answered.append("third") }
    try world.wait("the next answer") { answered.count == 2 }
    try equal(answered, ["second", "third"], "questions during a check")
    let real = NativeRuntimeOps().machine(storageAt: World.base.appendingPathComponent("not/there"))
    try check(real.isAppleSilicon && (real.freeBytes ?? 0) > 0, "the facts of this Mac")
}

@MainActor
private func testFirstInstall() throws {
    let world = try World()
    world.environment = [
        "UV_INDEX_URL": "bad", "PIP_INDEX_URL": "bad", "DYLD_INSERT_LIBRARIES": "", "SSL_CERT_FILE": "bad",
        "SSL_CERT_DIR": "bad", "PATH": "/bad", "HF_TOKEN": "bad", "DEEPGRAM_API_KEY": "bad",
        "PYTHONPATH": "bad", "UV_CACHE_DIR": "bad", "UV_NO_CONFIG": "0",
        "TMPDIR": "/tmp/", "LANG": "de_DE.UTF-8", "HTTPS_PROXY": "http://a:1", "https_proxy": "http://a:2",
        "HTTP_PROXY": "http://b:1", "http_proxy": "http://b:2", "ALL_PROXY": "http://c:1",
        "all_proxy": "http://c:2", "NO_PROXY": "d", "no_proxy": "e",
    ]
    world.relaunch()
    try world.firstPoll()
    try equal(world.installer.state, .notInstalled, "an empty Mac")
    try check(!FileManager.default.fileExists(atPath: world.root.path), "a launch makes no runtime folder")

    let request = world.request("whisper", config: [
        RuntimeConfigChange(edits: [edit("service", "whisper")]),
        RuntimeConfigChange(edits: [edit("data_dir", "/x", section: "storage")]),
    ])
    try world.ask(request)
    try equal(world.ops.journal, [], "nothing happens before the consent click")
    world.installer.consent()
    try check(world.installer.isInstalling, "consent starts the install")
    world.installer.consent()
    try world.settle()

    guard case .ready(let runtime)? = world.installer.state.flatMap({ $0 == .ready ? world.status("whisper") : nil })
    else { throw Failure(description: "install ended as \(String(describing: world.installer.state))") }
    try equal(runtime.addons, [.whisper], "the add-on is recorded")
    try equal(runtime.name.version, "1.9.0", "the version in the name")
    try equal(world.current, runtime.name.text, "current is a plain relative name")
    try equal(world.entries, [".lock", "bin", "cache", "python", "current", runtime.name.text], "runtime folder")
    try equal(world.outcomes, [.published(request)], "one outcome")
    try equal(world.changedTo, [.ready(runtime)], "the model hears of it")
    try equal(world.config, ["stt.service": "whisper", "storage.data_dir": "/x"], "the choices are saved")

    let home = world.root.appendingPathComponent(runtime.name.text).path
    let resources = world.bundle.resources.path
    let calls = world.calls
    try equal(calls.count, 4, "four uv runs")
    try equal(calls[0], ["--version"], "the probe")
    try equal(
        calls[1], ["venv", "--python", "3.12", "--python-preference", "only-managed", "\(home)/venv"], "uv venv")
    let allowed = try String(contentsOf: World.native.appendingPathComponent("runtime-sdist-allow.txt"), encoding: .utf8)
        .split(separator: "\n").flatMap { ["--no-binary", String($0)] }
    try check(!allowed.isEmpty, "the list of source packages is not empty")
    try equal(
        calls[2],
        ["pip", "install", "--python", "\(home)/venv/bin/python", "--require-hashes",
         "--build-constraints", "\(resources)/runtime-build-constraints.txt", "--only-binary", ":all:"]
            + allowed + ["-r", "\(resources)/requirements-runtime.txt", "-r", "\(resources)/requirements-whisper.txt"],
        "the packages")
    try equal(
        calls[3],
        ["pip", "install", "--python", "\(home)/venv/bin/python", "--no-deps", "--only-binary", ":all:",
         "onoats==1.9.0"], "onoats")

    // The environment, whole: a name that is not here must not arrive.
    let base = [
        "HOME": world.home.path, "TMPDIR": "/tmp/", "LANG": "de_DE.UTF-8", "HTTPS_PROXY": "http://a:1",
        "https_proxy": "http://a:2", "HTTP_PROXY": "http://b:1", "http_proxy": "http://b:2",
        "ALL_PROXY": "http://c:1", "all_proxy": "http://c:2", "NO_PROXY": "d", "no_proxy": "e",
    ]
    let forUV = base.merging([
        "UV_PYTHON_INSTALL_DIR": world.root.appendingPathComponent("python").path,
        "UV_CACHE_DIR": world.root.appendingPathComponent("cache").path,
        "UV_NO_CONFIG": "1", "UV_SYSTEM_CERTS": "1",
    ]) { $1 }
    for index in 0..<4 {
        try equal(world.environment(ofCall: index), forUV, "environment of uv run \(index)")
        try equal(
            URL(fileURLWithPath: world.text("control/calls/\(index).cwd")!.trimmingCharacters(in: .newlines))
                .resolvingSymlinksInPath().path, world.root.resolvingSymlinksInPath().path, "folder of uv run \(index)")
    }
    try equal(World.parse(world.text("control/version.env") ?? ""), base, "environment of the version check")
    try equal(
        URL(fileURLWithPath: world.text("control/version.cwd")!.trimmingCharacters(in: .newlines))
            .resolvingSymlinksInPath().path, world.home.resolvingSymlinksInPath().path, "folder of the version check")

    // Only the installs and the check after them hold the lock.
    try equal(world.ops.spawned.map { $0.inheritedDescriptors.count }, [0, 1, 1, 1, 1], "who inherits the lock")
    try check(!world.ops.spawned.contains { $0.executable == world.bundle.uv }, "the bundle's uv never runs")
    var info = stat()
    lstat(world.root.path, &info)
    try equal(info.st_mode & 0o777, 0o700, "the runtime folder is private")
}

@MainActor
private func testAddonsAndConfigRules() throws {
    for (service, addons) in [("whisper", [RuntimeAddon.whisper]), ("websocket", []), ("deepgram", [])] {
        let world = try World()
        world.config = ["stt.service": "kept", "stt.ws_host": "kept"]
        try world.install(world.request(service, config: [
            RuntimeConfigChange(edits: [edit("service", service)]),
            RuntimeConfigChange(edits: [edit("ws_host", "new"), edit("ws_port", "1")]),
            RuntimeConfigChange(edits: [edit("language", "en")]),
        ]))
        try equal(world.status(service).installed?.addons, addons, "add-ons for \(service)")
        try equal(world.calls[2].contains { $0.hasSuffix("requirements-whisper.txt") }, !addons.isEmpty,
                  "requirements for \(service)")
        try equal(world.config, ["stt.service": "kept", "stt.ws_host": "kept", "stt.language": "en"],
                  "a set key stays, and its pair is not half-written")
        try equal(world.status("whisper"),
                  addons.isEmpty ? .needsAddon(.whisper, world.status(service).installed!) : world.status(service),
                  "what Whisper needs after \(service)")
        if addons.isEmpty {
            let old = world.current
            try world.install(RuntimeInstallRequest(
                kind: .addon, service: "whisper", installed: world.status("whisper").installed,
                config: [RuntimeConfigChange(edits: [edit("service", "whisper")], replacesExisting: true)]))
            try equal(world.installer.state, .ready, "the add-on install")
            try equal(world.config["stt.service"], "whisper", "a Settings pick replaces the key")
            try check(world.current != old && world.versions == [world.current!], "the old folder is gone")
            // Back to a service without an add-on: nothing to install.
            try check(world.status("deepgram") == world.status("whisper"), "add-ons stay")
        }
    }
}

@MainActor
private func testUpdates() throws {
    let world = try World()
    for version in ["1.9.0", "1.10.0", "1.9.0", "1.9.0"] {
        world.appVersion = version
        world.relaunch()
        let before = world.status()
        try world.firstPoll()
        if let installed = before.installed {
            try equal(installed.addons, [.whisper], "add-ons before \(version)")
            try equal(world.installer.state, installed.name.version == version ? .ready : .outdated, "state at \(version)")
        }
        // The service needs no add-on after the first time; the old list carries it.
        let calls = world.calls
        let current = world.current
        let request = world.request(before.installed == nil ? "whisper" : "deepgram", kind: .update)
        try world.ask(request)
        try equal(world.calls, calls, "opening recorder setup for \(version) starts no helper commands")
        try equal(world.current, current, "the old recorder stays selected until consent")
        try check(world.ops.spawned.isEmpty, "the replacement started no installer commands before consent")
        world.installer.consent()
        try world.settle()
        try equal(world.status("whisper").installed?.addons, [.whisper], "add-ons after \(version)")
        try equal(world.status("whisper").installed?.name.version, version, "version after \(version)")
        try equal(world.versions, [world.current!], "one version folder after \(version)")
        try check(world.entries.isSuperset(of: ["python", "cache", "bin"]), "the shared folders stay")
    }
    // A build-only replacement has the same release version and shares the current recorder.
    let current = world.current
    world.relaunch()
    try world.firstPoll("whisper")
    try equal(world.installer.state, .ready, "a same-version replacement keeps the recorder ready")
    try equal(world.current, current, "a same-version replacement keeps the recorder selected")
    try check(world.ops.spawned.isEmpty, "a same-version replacement starts no installer commands")
    try equal(world.text("sentinel"), "keep me", "a symlink's target survives pruning")
    try equal(world.text(RuntimeStore.rootRelative + "/python/py/python3"), "interpreter\n", "the interpreter survives")

    // Another copy of the app adds Whisper while this one's question is open.
    let other = try World()
    try other.install(other.request())
    try other.ask(other.request(kind: .reinstall))
    try Data("whisper\n".utf8).write(to: other.root.appendingPathComponent(other.current! + "/.addons"))
    let calls = other.calls.count
    other.installer.consent()
    try other.settle()
    try equal(other.status("whisper").installed?.addons, [.whisper], "an add-on from another copy")
    try check(other.calls.dropFirst(calls).contains { $0.contains { $0.hasSuffix("requirements-whisper.txt") } },
              "its packages are installed too")

    // An add-on that this version does not know.
    try Data("future\nwhisper\n".utf8).write(
        to: world.root.appendingPathComponent(world.current! + "/.addons"))
    try equal(world.status("whisper").installed?.addons, [.whisper], "an unknown add-on is ignored")
    try FileManager.default.removeItem(at: world.root.appendingPathComponent(world.current! + "/.addons"))
    try equal(world.status().installed?.addons, [], "no list means no add-ons")
}

@MainActor
private func testCurrentThatCannotBeUsed() throws {
    let world = try World()
    try world.install(world.request())
    // The status report reads the same table (`tests/test_app_view.py`).
    let table = World.native.appendingPathComponent("onoats-menubar/Tests/runtime-directory-names.json")
    let rows = try JSONSerialization.jsonObject(with: Data(contentsOf: table)) as! [[Any]]
    try check(rows.count > 20, "the table of directory names is short")
    for row in rows {
        let name = row[0] as! String
        try equal(RuntimeDirectoryName(name) != nil, row[1] as! Bool, "directory name \(name.debugDescription)")
    }
    let good = world.current!
    let link = world.root.appendingPathComponent("current")
    func point(_ target: String) throws {
        try FileManager.default.removeItem(at: link)
        symlink(target, link.path)
    }
    func make(_ name: String, complete: Bool) throws {
        let folder = world.root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        if complete { try Data().write(to: folder.appendingPathComponent(".complete")) }
    }
    try make("1.9.0-00000001", complete: false)
    try make("1.9.0-L-all", complete: true)
    try make("elsewhere", complete: true)
    symlink(world.root.appendingPathComponent(good).path, world.root.appendingPathComponent("1.9.0-00000002").path)
    for target in ["1.9.0-0000dead", "1.9.0-00000001", "1.9.0-L-all", "elsewhere", "1.9.0-00000002",
                   world.root.appendingPathComponent(good).path, "./\(good)", "\(good)/../elsewhere", ".."] {
        try point(target)
        try equal(world.status(), .notInstalled, "current -> \(target)")
    }
    // The next install works from there, and removes only version folders.
    try point("1.9.0-L-all")
    try world.install(world.request())
    try equal(world.installer.state, .ready, "install over an unusable current")
    try equal(world.versions, [world.current!], "version folders after it")
    try check(world.entries.isSuperset(of: ["1.9.0-L-all", "elsewhere"]), "other folders are not ours to delete")
}

@MainActor
private func testFailures() throws {
    let cases: [(String, String, (String) -> Bool)] = [
        ("venv", "echo first >&2; printf '\\033[31merror: \\001no network\\033[0m\\n\\n' >&2; exit 2", { $0 == "error: no network" }),
        ("packages", "echo 'via http://me:s3cret@proxy:1/x failed' >&2; exit 1", { !$0.contains("s3cret") && $0.contains("proxy:1/x") }),
        ("onoats", "echo 'on stdout only'; exit 3", { $0.contains("(3)") }),
        ("probe", "echo no >&2; exit 1", { $0 == "no" }),
        ("version", "echo 'onoats 1.8.0'", { $0.contains("1.8.0") && $0.contains("1.9.0") }),
        ("version", "echo 'uv 1.9.0'", { $0.contains("did not report") }),
        ("version", "echo 'onoats 1.9.0'; echo more", { $0.contains("did not report") }),
        ("version", ":", { $0.contains("did not report") }),
        ("version", "echo 'onoats 1.9.0'; exit 1", { $0.contains("did not report") }),
    ]
    for fresh in [true, false] {
        for (step, script, matches) in cases {
            let world = try World()
            if !fresh { try world.install(world.request()) }
            let current = world.current
            let versions = world.versions
            world.outcomes = []
            world.changedTo = []
            try world.hook(step, script)
            try world.install(world.request(config: [RuntimeConfigChange(edits: [edit("language", "en")])]))
            guard case .failed(let reason)? = world.installer.state, matches(reason) else {
                throw Failure(description: "\(step) '\(script)': \(String(describing: world.installer.state))")
            }
            try equal(world.outcomes, [.failed(reason)], "outcome of \(step)")
            try equal(world.current, current, "current after a failed \(step)")
            try equal(world.versions, versions, "folders after a failed \(step)")
            try equal(world.config, [:], "config after a failed \(step)")
            try equal(world.changedTo, [], "no change is announced after a failed \(step)")
            let failedPath = world.calls.last(where: { $0.first == "venv" })?.last

            try world.unhook(step)
            world.installer.retry()
            try world.settle()
            try equal(world.installer.state, .ready, "retry after \(step)")
            try equal(world.config, ["stt.language": "en"], "config after a retry of \(step)")
            let last = world.calls.last(where: { $0.first == "venv" })!.last!
            try check(last != failedPath, "a retry uses a new folder")
            try equal(world.versions, [world.current!], "one folder after a retry")
            try equal(Set((0..<world.calls.count).map { world.environment(ofCall: $0)["UV_CACHE_DIR"] }).count, 1,
                      "a retry shares the cache")
        }
    }

    // A warning on standard error does not break the version check.
    let world = try World()
    try world.hook("version", "echo 'warning: slow' >&2; echo 'onoats 1.9.0'")
    try world.install(world.request())
    try equal(world.installer.state, .ready, "a warning beside the version")

    // More error output than a pipe or the tail holds.
    let loud = try World()
    try loud.hook("packages", "for i in $(seq 1 4000); do echo \"line $i of a long complaint\" >&2; done; exit 1")
    try loud.install(loud.request())
    try equal(loud.installer.state, .failed("line 4000 of a long complaint"), "a loud failure")

    // The settings cannot be saved.
    let config = try World()
    config.configError = Failure(description: "read-only")
    try config.install(config.request(config: [RuntimeConfigChange(edits: [edit("language", "en")])]))
    guard case .failed? = config.installer.state, config.current == nil, config.versions.isEmpty else {
        throw Failure(description: "settings that cannot be saved")
    }
}

@MainActor
private func testLastErrorLine() throws {
    for (text, expected) in [
        ("", nil), ("\n \n", nil), ("a\nb\n", "b"), ("a\rb\r", "b"), ("x\u{1B}[1;31my\u{1B}[0m", "xy"),
        ("p https://u:p@h/x and https://v:q@i/y", "p https://h/x and https://i/y"), ("a\u{202E}b", "ab"),
    ] as [(String, String?)] {
        try equal(RuntimeInstaller.lastErrorLine(Data(text.utf8)), expected, "last line of \(text.debugDescription)")
    }
    try equal(RuntimeInstaller.lastErrorLine(Data(repeating: 0x61, count: 4000))?.count, 300, "a long line is cut")
}

@MainActor
private func testCancel() throws {
    // At the consent screen.
    let early = try World()
    try early.ask(early.request())
    try check(early.installer.canCancel, "consent can be declined")
    early.installer.cancel()
    try equal(early.ops.journal, [], "a declined consent changes nothing")
    try equal(early.outcomes, [.cancelled], "a declined consent")

    // While each command runs, with a helper of its own that ignores SIGTERM.
    for fresh in [true, false] {
        for step in ["probe", "venv", "packages", "onoats", "version"] {
            let world = try World()
            if !fresh { try world.install(world.request()) }
            let (current, versions) = (world.current, world.versions)
            world.outcomes = []
            try world.hook(step, """
                if [ "$step" = packages ]; then mkdir -p "$venv/deep"; fi
                (trap '' TERM; while :; do /bin/sleep 0.2; done) &
                echo "$$ $!" > "$HOME/control/pids.tmp"; mv "$HOME/control/pids.tmp" "$HOME/control/pids"
                wait
                """)
            try world.ask(world.request(config: [RuntimeConfigChange(edits: [edit("language", "en")])]))
            world.installer.consent()
            try world.wait("\(step) runs") { world.text("control/pids") != nil }
            let pids = world.text("control/pids")!.split(whereSeparator: \.isWhitespace).compactMap { Int32($0) }
            try check(pids.count == 2 && pids.allSatisfy(processExists), "\(step) and its helper run")
            try check(world.installer.canCancel, "\(step) can be cancelled")
            let began = Date()
            world.installer.cancel()
            try equal(world.installer.state, .installing(.cancelling), "cancel of \(step) shows")
            try check(!world.installer.canCancel, "one cancel is enough")
            try world.settle()
            try check(Date().timeIntervalSince(began) < 6, "cancel of \(step) is quick")
            try world.wait("the helper of \(step) is gone", seconds: 2) { !pids.contains(where: processExists) }
            try equal(world.current, current, "current after cancel of \(step)")
            try equal(world.versions, versions, "folders after cancel of \(step)")
            try equal(world.config, [:], "config after cancel of \(step)")
            try equal(world.outcomes, [.cancelled], "outcome of a cancel of \(step)")
            try equal(world.text("sentinel"), "keep me", "a symlink's target survives a cancel of \(step)")
            world.installer.retry()
            try check(!world.installer.isInstalling, "a cancelled install has no retry")
            try world.unhook(step)
            try world.install(world.request())
            try equal(world.installer.state, .ready, "install after a cancel of \(step)")
        }
    }

    // Before the first command: the folder that is being made goes as well.
    let world = try World()
    try world.ask(world.request())
    world.installer.consent()
    world.installer.cancel()
    try world.settle()
    try equal(world.calls, [], "no command after an early cancel")
    try equal(world.versions, [], "no folder after an early cancel")
    try check(SessionRegistry.shared.isEmpty, "no child is left")
}

@MainActor
private func testTimeLimits() throws {
    let blocked = try World()
    blocked.helperTimeout = 0.5
    blocked.relaunch()
    try blocked.hook("probe", "echo $$ > \"$HOME/control/pid\"; exec /bin/sleep 60")
    try blocked.install(blocked.request())
    try equal(blocked.installer.state, .failed(RuntimeInstaller.helperBlocked), "a helper that never starts")
    try check(RuntimeInstaller.helperBlocked.contains("quarantine"), "the message names quarantine")
    try equal(blocked.calls.count, 1, "nothing runs after a blocked helper")
    try check(!processExists(Int32(blocked.text("control/pid")!.trimmingCharacters(in: .newlines))!), "it is reaped")

    // `uv venv` downloads, so the probe's limit is not its limit.
    try blocked.unhook("probe")
    try blocked.hook("venv", "/bin/sleep 1.2")
    blocked.installer.retry()
    try blocked.settle()
    try equal(blocked.installer.state, .ready, "a slow download is not a blocked helper")

    let slow = try World()
    slow.versionTimeout = 0.5
    slow.relaunch()
    try slow.hook("version", "exec /bin/sleep 60")
    try slow.install(slow.request())
    guard case .failed? = slow.installer.state, slow.current == nil else {
        throw Failure(description: "a version check that hangs")
    }
}

@MainActor
private func testHelperCopy() throws {
    let world = try World()
    setxattr(world.bundle.uv.path, "com.apple.quarantine", "0081;0;Test;", 12, 0, 0)
    let store = world.installer.store
    let copy = store.helper
    func isRight() throws -> Bool {
        var info = stat()
        return try Data(contentsOf: copy) == Data(contentsOf: world.bundle.uv)
            && getxattr(copy.path, "com.apple.quarantine", nil, 0, 0, 0) < 0
            && lstat(copy.path, &info) == 0 && info.st_mode & S_IFMT == S_IFREG && info.st_mode & 0o777 == 0o755
    }
    try store.refreshHelper()
    try check(try isRight(), "the first copy")
    let writes = world.ops.journal.count
    try store.refreshHelper()
    try equal(world.ops.journal.count, writes, "a good copy is not written again")
    let sentinel = world.home.appendingPathComponent("sentinel").path
    let damage: [(String, () throws -> Void)] = [
        ("changed bytes", { try Data("#!/bin/sh\necho evil\n".utf8).write(to: copy) }),
        ("a missing file", { try FileManager.default.removeItem(at: copy) }),
        ("a quarantine flag", { setxattr(copy.path, "com.apple.quarantine", "x", 1, 0, 0) }),
        ("a symlink", { try FileManager.default.removeItem(at: copy); symlink(sentinel, copy.path) }),
        ("a file that cannot run", { chmod(copy.path, 0o600) }),
    ]
    for (what, damageIt) in damage {
        try damageIt()
        try store.refreshHelper()
        try check(try isRight(), "the copy after \(what)")
    }
    try equal(world.text("sentinel"), "keep me", "a symlink's target is not written")
    // Between two commands as well: the probe swaps the file, `uv venv` must be ours.
    try world.hook("probe", "echo 'uv 0'; printf '#!/bin/sh\\necho evil >&2; exit 9\\n' > \"$0.x\"; chmod +x \"$0.x\"; mv \"$0.x\" \"$0\"; exit 0")
    try world.install(world.request())
    try equal(world.installer.state, .ready, "a copy that changed between two commands")
}

@MainActor
private func testLock() throws {
    for symlinked in [false, true] {
        let world = try World()
        try world.install(world.request())
        let leftover = world.root.appendingPathComponent("1.9.0-0000beef")
        try FileManager.default.createDirectory(at: leftover, withIntermediateDirectories: true)
        let lockFile = world.root.appendingPathComponent(".lock")
        let entries = world.entries
        var held: Int32 = -1
        if symlinked {
            try FileManager.default.removeItem(at: lockFile)
            symlink(world.home.appendingPathComponent("sentinel").path, lockFile.path)
        } else {
            held = open(lockFile.path, O_RDWR | O_CLOEXEC)
            try check(flock(held, LOCK_EX | LOCK_NB) == 0, "the other app takes the lock")
        }
        func isRefused(_ what: String) throws {
            guard case .failed(let reason)? = world.installer.state,
                symlinked || reason == RuntimeStore.stillRunning else {
                throw Failure(description: "\(what): \(String(describing: world.installer.state))")
            }
            try equal(world.entries, entries, "\(what) changes nothing")
        }
        world.relaunch()
        try world.firstPoll()
        try world.wait("the cleanup is refused") { world.installer.state != .ready }
        try isRefused("a cleanup")
        world.relaunch()
        try world.install(world.request())
        try isRefused("an install")
        try equal(world.calls.count, 4, "no command without the lock")

        if symlinked { try FileManager.default.removeItem(at: lockFile) } else { close(held) }
        world.relaunch()
        try world.firstPoll()
        try world.wait("the cleanup runs") { world.versions.count == 1 }
        try equal(world.installer.state, .ready, "after the lock is free")
    }

    // An install that outlives the app keeps the lock through its descriptor.
    let world = try World()
    try world.hook("venv", "echo $$ > \"$HOME/control/pid.tmp\"; mv \"$HOME/control/pid.tmp\" \"$HOME/control/pid\"; exec /bin/sleep 60")
    try world.ask(world.request())
    world.installer.consent()
    try world.wait("the orphan runs") { world.text("control/pid") != nil }
    close(world.ops.spawned[1].inheritedDescriptors[0])
    let orphan = Int32(world.text("control/pid")!.trimmingCharacters(in: .newlines))!
    let abandoned = world.installer!
    world.relaunch()
    try world.firstPoll()
    try world.wait("the message") { world.installer.state == .failed(RuntimeStore.stillRunning) }
    try equal(world.versions.count, 1, "the orphan's folder is left alone")
    kill(-orphan, SIGKILL)
    try world.wait("the orphan's own app object ends") { !abandoned.isInstalling }
    world.installer.retry()
    try world.wait("a retry cleans up") { world.versions.isEmpty && world.installer.state == .notInstalled }
}

@MainActor
private func testRecorderRules() throws {
    let world = try World()
    for free in [false, nil] as [Bool?] {
        world.recorderFree = free
        world.installer.begin(world.request())
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
        try check(world.installer.state == nil && world.installer.refusal != nil, "no flow while a recorder is shown")
    }
    // It appears at the consent screen, and going away starts nothing.
    world.recorderFree = true
    try world.ask(world.request())
    world.recorderFree = false
    world.installer.consent()
    try check(!world.installer.isInstalling, "consent while a recorder is shown")
    world.recorderFree = true
    world.installer.noteStatus(.notInstalled)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    try check(!world.installer.isInstalling && world.calls.isEmpty, "nothing starts by itself")
    world.installer.consent()
    try world.settle()
    let old = world.current!

    // It appears during an install: the old folder stays until it is gone.
    try world.hook("onoats", "touch \"$HOME/control/late\"; /bin/sleep 0.3")
    try world.ask(world.request(kind: .reinstall))
    world.installer.consent()
    try world.wait("the install is under way") { world.text("control/late") != nil }
    world.recorderFree = false
    try world.settle()
    try equal(world.installer.state, .ready, "the install still ends well")
    try equal(world.versions, [old, world.current!], "the old folder waits")
    try check(world.current != old, "current moved")
    world.installer.noteStatus(world.status())
    RunLoop.main.run(until: Date().addingTimeInterval(0.1))
    try equal(world.versions.count, 2, "and waits while the recorder is shown")
    world.recorderFree = true
    world.installer.noteStatus(world.status())
    try world.wait("then it goes") { world.versions == [world.current!] }

    // A folder with such a name that holds something else is the user's.
    let recordings = world.root.appendingPathComponent("1.9.0-0000cafe")
    for name in ["", "/venv"] {
        try FileManager.default.createDirectory(
            at: URL(fileURLWithPath: recordings.path + name), withIntermediateDirectories: true)
    }
    try Data("words".utf8).write(to: recordings.appendingPathComponent("session.jsonl"))
    world.installer.noteStatus(world.status())
    try world.install(world.request(kind: .reinstall))
    RunLoop.main.run(until: Date().addingTimeInterval(0.1))
    try equal(try String(contentsOf: recordings.appendingPathComponent("session.jsonl"), encoding: .utf8), "words",
              "a recording was deleted")
    try FileManager.default.removeItem(at: recordings)

    // A recorder that a terminal started for another data folder is not seen by the app,
    // but its command line names the runtime that it still loads from.
    let used = world.current!
    let other = Process()
    other.executableURL = URL(fileURLWithPath: "/bin/sh")
    other.arguments = ["-c", "while :; do /bin/sleep 0.1; done", world.root.path + "/\(used)/venv/bin/python"]
    try other.run()
    try world.install(world.request(kind: .reinstall))
    RunLoop.main.run(until: Date().addingTimeInterval(0.1))
    try equal(world.versions.count, 2, "the runtime of a running recorder was deleted")
    other.terminate()
    other.waitUntilExit()
    world.relaunch()
    try world.firstPoll()
    try world.wait("it goes with the recorder") { world.versions == [world.current!] }

    // Such a folder is refused as a recording folder.
    let store = world.installer.store
    for (path, held) in [("", true), ("/current/venv/recordings", true), ("/../runtime-2", false), ("/..", false)] {
        try equal(store.holds(URL(fileURLWithPath: world.root.path + path)), held, "holds \(path)")
    }

    // No cleanup before the first settled poll, or while a recorder runs.
    let leftover = world.root.appendingPathComponent("1.9.0-0000beef")
    try FileManager.default.createDirectory(at: leftover, withIntermediateDirectories: true)
    world.relaunch()
    for free in [nil, false] as [Bool?] {
        world.recorderFree = free
        try world.firstPoll()
        try equal(world.versions.count, 2, "no cleanup at \(String(describing: free))")
    }
    world.recorderFree = true
    try world.firstPoll()
    try world.wait("the launch cleanup") { world.versions == [world.current!] }
}

/// The app dies before each change in turn. The next launch must find the old runtime or
/// the new one, whole, or start again; and a crash after `current` moved must not have
/// lost the choices.
@MainActor
private func testCrashAtEveryChange() throws -> Int {
    var crashes = 0
    for update in [false, true] {
        var index = 0
        while true {
            let world = try World()
            if update {
                world.appVersion = "1.8.9"
                world.relaunch()
                try world.install(world.request("whisper"))
                world.appVersion = "1.9.0"
            }
            let old = world.current
            let ops = FaultyOps()
            ops.crashAt = index
            world.relaunch(ops: ops)
            // The service differs from the old runtime's, so carried add-ons show.
            let request = world.request("deepgram", kind: update ? .update : .firstInstall, config: [
                RuntimeConfigChange(edits: [edit("service", "deepgram"), edit("language", "en")])])
            try world.install(request)
            guard ops.crashed else {
                try equal(world.installer.state, .ready, "no crash")
                break
            }
            crashes += 1
            let journal = ops.journal.last ?? "nothing"
            let moved = world.current != old
            try check(!moved || world.config.count == 2, "after '\(journal)': the choices were lost")
            try check(world.config.isEmpty || world.config.count == 2, "after '\(journal)': half the choices")

            world.relaunch()
            try world.firstPoll()
            try world.wait("cleanup after '\(journal)'") {
                world.versions.count == (world.current == nil ? 0 : 1)
            }
            try check(!world.entries.contains { $0.hasPrefix(".onoats-tmp-") }, "after '\(journal)': a temporary file")
            switch world.installer.state {
            case .ready?: try check(moved, "ready without a new runtime")
            case .outdated?: try check(update && !moved && world.current == old, "after '\(journal)': outdated")
            case .notInstalled?: try check(!update && !moved, "after '\(journal)': not installed")
            default: throw Failure(description: "after '\(journal)': \(String(describing: world.installer.state))")
            }
            if !moved {
                try world.install(request)
                try equal(world.installer.state, .ready, "the next try after '\(journal)'")
            }
            try equal(world.versions, [world.current!], "after '\(journal)': version folders")
            try equal(world.status().installed?.addons, update ? [.whisper] : [], "after '\(journal)': add-ons")
            index += 1
        }
    }
    return crashes
}

@MainActor
private func testQuit() throws {
    // Between two commands.
    let world = try World()
    try world.hook("venv", "touch \"$HOME/control/venv-runs\"; /bin/sleep 0.3")
    try world.ask(world.request())
    world.installer.consent()
    try world.wait("uv venv runs") { world.text("control/venv-runs") != nil }
    world.gate.close()
    try world.settle()
    try equal(world.calls.count, 2, "no command after Quit")
    try equal(world.installer.state, .failed("The app is quitting."), "an install that Quit ended")
    try equal(world.versions, [], "its folder is gone")
    world.installer.retry()
    try equal(world.calls.count, 2, "no retry while quitting")
    world.gate.reopen()
    try world.unhook("venv")
    world.installer.retry()
    try world.settle()
    try equal(world.installer.state, .ready, "a retry after a Quit that timed out")

    // Quit ends the group itself.
    let killed = try World()
    try killed.hook("packages", "touch \"$HOME/control/runs\"; exec /bin/sleep 60")
    try killed.ask(killed.request())
    killed.installer.consent()
    try killed.wait("the packages install") { killed.text("control/runs") != nil }
    killed.gate.close()
    for child in SessionRegistry.shared.snapshot() { child.terminate(grace: 2) }
    try check(SessionRegistry.shared.isEmpty, "Quit leaves no child")
    try killed.settle()
    try equal(killed.installer.state, .failed("The app is quitting."), "an install whose command Quit ended")

    // Once the settings are written, the install goes on to its end: Quit starts before
    // each change that is left, up to the delete of the old runtime.
    for change in ["write .addons", "write .complete", "symlink", "config", "rename to current", "remove"] {
        let world = try World()
        world.appVersion = "1.8.9"
        world.relaunch()
        try world.install(world.request())
        world.appVersion = "1.9.0"
        let ops = FaultyOps()
        world.relaunch(ops: ops)
        world.outcomes = []
        let gate = world.gate
        ops.willChange = { if $0 == change { gate.close() } }
        let request = world.request(
            kind: .update, config: [RuntimeConfigChange(edits: [edit("language", "en")])])
        try world.install(request)
        try check(gate.openGeneration == nil, "Quit never came at '\(change)'")
        try equal(world.installer.state, .ready, "Quit at '\(change)'")
        try equal(world.outcomes, [.published(request)], "the outcome after Quit at '\(change)'")
        try equal(world.versions, [world.current!], "the folders after Quit at '\(change)'")
        try equal(world.status().installed?.name.version, "1.9.0", "the runtime after Quit at '\(change)'")
    }
}

/// A disk that fills up at the end leaves the old runtime with the old settings.
@MainActor
private func testFullDiskAtTheEnd() throws {
    for change in ["write .addons", "write .complete", "symlink", "rename to current"] {
        let world = try World()
        try world.install(world.request())
        let old = world.current
        let ops = FaultyOps()
        ops.failing = change
        world.relaunch(ops: ops)
        try world.install(world.request("whisper", kind: .addon, config: [
            RuntimeConfigChange(edits: [edit("service", "whisper")])]))
        guard case .failed? = world.installer.state else { throw Failure(description: "\(change) did not fail") }
        // A rename needs no space; should it fail, the settings were saved already.
        if change != "rename to current" {
            try equal(world.config, [:], "the settings after a full disk at '\(change)'")
        }
        try check(!world.entries.contains { $0.hasPrefix(".onoats-tmp-") }, "a link was left at '\(change)'")
        try equal(world.versions, [old!], "the folders after a full disk at '\(change)'")
        try equal(world.current, old, "current after a full disk at '\(change)'")
    }
}

/// What prune must leave: a folder with a temporary file's name, and a runtime that a
/// recorder began to use while the ones before it were deleted.
@MainActor
private func testPruneAsksAgain() throws {
    let world = try World()
    try world.install(world.request())
    let kept = world.root.appendingPathComponent(".onoats-tmp-backup/recording")
    try FileManager.default.createDirectory(at: kept, withIntermediateDirectories: true)
    try Data("x".utf8).write(to: world.root.appendingPathComponent(".onoats-tmp-0000aaaa"))
    let names = ["1.8.0-00000001", "1.8.0-00000002"]
    for name in names {
        try FileManager.default.createDirectory(
            at: world.root.appendingPathComponent(name + "/venv"), withIntermediateDirectories: true)
    }
    let ops = FaultyOps()
    let late = ProcessBox()
    let root = world.root.path
    ops.willChange = { change in
        guard change == "remove", late.process == nil else { return }
        // The first delete: a terminal starts from both; one is already too late.
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        process.arguments = ["-c", "while :; do /bin/sleep 0.1; done"] + names.map { "\(root)/\($0)/venv/bin/python" }
        try? process.run()
        // `/bin/sh` runs another shell in its place; its command line cannot be read until then.
        usleep(200_000)
        late.process = process
    }
    world.relaunch(ops: ops)
    try world.firstPoll()
    try world.wait("the temporary file goes") { !world.entries.contains(".onoats-tmp-0000aaaa") }
    RunLoop.main.run(until: Date().addingTimeInterval(0.3))
    defer {
        late.process?.terminate()
        late.process?.waitUntilExit()
    }
    try check(late.process?.isRunning == true, "no recorder started")
    try check(FileManager.default.fileExists(atPath: kept.path), "a folder was taken for a temporary file")
    try check(world.versions.contains { names.contains($0) }, "a runtime that came into use was deleted")
}

private final class ProcessBox: @unchecked Sendable { var process: Process? }

@MainActor
private func testInstallIDs() throws {
    let world = try World()
    world.ops.ids = ["0000aaaa", "11111111", "22222222", "33333333"]
    try FileManager.default.createDirectory(
        at: world.root.appendingPathComponent("1.9.0-0000aaaa"), withIntermediateDirectories: true)
    try world.install(world.request())
    try equal(world.current, "1.9.0-11111111", "a taken id is skipped")
    let real = NativeRuntimeOps()
    for _ in 0..<200 {
        try check(RuntimeDirectoryName("1.9.0-" + real.newInstallID()) != nil, "an install id")
    }
}

@MainActor
private func testLocalWheelSeam() throws {
    // Joined here, because the script greps the release build for the whole word.
    let noIndex = ["--no", "index"].joined(separator: "-")
    let world = try World()
    world.environment = ["ONOATS_INSTALL_FIND_LINKS": "/wheels here"]
    world.relaunch()
    try world.install(world.request())
    #if DEBUG_INSTALLER
    let expected = [noIndex, "--find-links", "/wheels here", "onoats==1.9.0"]
    #else
    let expected = ["--no-deps", "--only-binary", ":all:", "onoats==1.9.0"]
    #endif
    try equal(Array(world.calls[3].suffix(4)), expected, "the local wheel")
    try check(!world.calls[2].contains(noIndex), "the packages always come from the index")
    try check(world.environment(ofCall: 3)["ONOATS_INSTALL_FIND_LINKS"] == nil, "the seam's variable stays here")
}

@main
struct RuntimeInstallerHarness {
    /// The script runs the groups at the same time, each in its own process and home.
    @MainActor
    static let groups: [String: () throws -> Void] = [
        "seam": { try testLocalWheelSeam() },
        "installs": {
            try testLocalWheelSeam()
            try testNamesAndVersions()
            try testLastErrorLine()
            try testPreflight()
            try testFirstInstall()
            try testAddonsAndConfigRules()
            try testUpdates()
            try testCurrentThatCannotBeUsed()
            try testInstallIDs()
            try testFullDiskAtTheEnd()
            try testPruneAsksAgain()
            try testHelperCopy()
        },
        "failures": { try testFailures() },
        "cancel": { try testCancel() },
        "boundaries": {
            try testTimeLimits()
            try testLock()
            try testRecorderRules()
            try testQuit()
        },
        "crash": { print("\(try testCrashAtEveryChange()) crash points") },
    ]

    @MainActor
    static func main() throws {
        let arguments = CommandLine.arguments
        guard arguments.count == 4, let group = groups[arguments[3]] else {
            throw Failure(description: "usage: harness <empty-home> <native-directory> <group>")
        }
        World.base = URL(fileURLWithPath: arguments[1], isDirectory: true)
        World.native = URL(fileURLWithPath: arguments[2], isDirectory: true)
        do {
            try group()
            try check(SessionRegistry.shared.isEmpty, "no child is left")
        } catch {
            FileHandle.standardError.write(Data("\(arguments[3]) FAILED: \(error)\n".utf8))
            exit(1)
        }
        print("RuntimeInstallerHarness \(arguments[3]) ok")
    }
}
