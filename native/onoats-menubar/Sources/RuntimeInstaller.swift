// The app's own `onoats` runtime: what is on disk under
// `~/Library/Application Support/Onoats/runtime`, and the installer that builds it.
//
//   <runtime>/<version>-<id>/venv     one install; `.addons` and `.complete` mark it
//   <runtime>/current                 symlink to the directory the app uses
//   <runtime>/.lock                   held for every change
//   <runtime>/{python,cache,bin}      shared by installs, never pruned
//
// An install builds in its final directory, because a venv's scripts hold absolute
// paths. Nothing selects a directory without `.complete`, which is written after the
// version check; the config keys follow, then `current`. So a crash at any point leaves either the old
// runtime or the new one. The rules are requirements 1-9 of
// `docs/dev_plans/20261218-chore-release-upload-signed-app.md`.
//
// `RuntimeStore` holds the file rules and runs off the main actor. `RuntimeInstaller`
// is the state machine on the main actor. Effects go through `RuntimeInstallerOps`;
// the production one is `NativeRuntimeOps` in `RecorderSystemOps.swift`.
import CryptoKit
import Foundation

// MARK: What is installed

/// A package set on top of the default one. The service, dependency group,
/// requirements file and `.addons` name are pinned to each other by
/// `tests/test_native_contract_parity.py`.
enum RuntimeAddon: String, CaseIterable, Sendable {
    case whisper = "whisper"

    var requirementsResource: String { "requirements-\(rawValue).txt" }

    /// The add-on a speech-to-text service needs. Only Whisper has one.
    static func needed(by service: String) -> RuntimeAddon? { RuntimeAddon(rawValue: service) }
}

/// The name of a version directory, `<version>-<8 hex digits>`.
struct RuntimeDirectoryName: Equatable, Sendable {
    let version: String
    let id: String
    var text: String { "\(version)-\(id)" }

    init(version: String, id: String) {
        self.version = version
        self.id = id
    }

    init?(_ text: String) {
        let parts = text.split(separator: "-", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 2, RuntimeVersion.isValid(parts[0]), parts[1].utf8.count == 8,
            parts[1].utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) })
        else { return nil }
        self.init(version: parts[0], id: parts[1])
    }
}

enum RuntimeVersion {
    /// Exactly `X.Y.Z` in ASCII digits.
    static func isValid(_ text: String) -> Bool {
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        return parts.count == 3 && parts.allSatisfy { part in
            !part.isEmpty && part.utf8.allSatisfy { (48...57).contains($0) }
        }
    }

    /// Both must be valid versions.
    static func isAtLeast(_ minimum: String, _ text: String) -> Bool {
        guard isValid(minimum), isValid(text) else { return false }
        return text.compare(minimum, options: .numeric) != .orderedAscending
    }

    /// The version in the output of `onoats --version`: one line, `onoats X.Y.Z`, and
    /// nothing else. A cut-off output is refused.
    static func parse(_ result: SessionResult) -> String? {
        guard result.status == 0, !result.timedOut, !result.standardOutputTruncated,
            result.standardOutput.last == 0x0A,
            let line = String(data: result.standardOutput.dropLast(), encoding: .utf8),
            line.hasPrefix("onoats ")
        else { return nil }
        let version = String(line.dropFirst("onoats ".count))
        return isValid(version) ? version : nil
    }
}

struct InstalledRuntime: Equatable, Sendable {
    let name: RuntimeDirectoryName
    let addons: [RuntimeAddon]
}

/// What `<runtime>/current` offers the app. Read from names and markers, no probe.
enum RuntimeStatus: Equatable, Sendable {
    case notInstalled
    /// Complete, but made for another version of the app.
    case outdated(InstalledRuntime)
    case needsAddon(RuntimeAddon, InstalledRuntime)
    case ready(InstalledRuntime)

    var installed: InstalledRuntime? {
        switch self {
        case .notInstalled: return nil
        case .outdated(let runtime), .needsAddon(_, let runtime), .ready(let runtime): return runtime
        }
    }
}

/// The `onoats` that the app runs. One order: the `cliPath` default, then the app's own
/// runtime. nil means that the app has none and offers the install. A
/// `~/.local/bin/onoats` that nobody named is never run.
struct OnoatsCLI: Equatable, Sendable {
    enum Kind: Sendable { case explicit, managed }
    let path: String
    let kind: Kind
    /// Which runtime `current` named. The path stays the same after an update, and an
    /// answer about the old runtime must not count for the new one.
    var runtime: RuntimeDirectoryName?

    static let defaultsKey = "cliPath"
    static let managedRelative =
        "Library/Application Support/Onoats/runtime/current/venv/bin/onoats"

    /// An explicit path counts whatever is there: the user set it, so a missing file
    /// shows as an unavailable recorder and starts no install.
    static func resolve(explicit: String?, runtime: RuntimeStatus, home: String) -> OnoatsCLI? {
        if let explicit, !explicit.isEmpty {
            return OnoatsCLI(path: (explicit as NSString).expandingTildeInPath, kind: .explicit)
        }
        guard let installed = runtime.installed else { return nil }
        return OnoatsCLI(path: home + "/" + managedRelative, kind: .managed, runtime: installed.name)
    }
}

// MARK: Effects

struct RuntimeMachine: Equatable, Sendable {
    var isAppleSilicon: Bool
    var system: OperatingSystemVersion
    /// nil when macOS does not say.
    var freeBytes: Int64?

    static func == (a: RuntimeMachine, b: RuntimeMachine) -> Bool {
        a.isAppleSilicon == b.isAppleSilicon && a.freeBytes == b.freeBytes
            && a.system.majorVersion == b.system.majorVersion
            && a.system.minorVersion == b.system.minorVersion
            && a.system.patchVersion == b.system.patchVersion
    }
}

enum RuntimeFileKind: Sendable { case absent, directory, regular, symlink, other }

/// The held `<runtime>/.lock`. Closing the descriptor ends this app's hold; a child
/// that inherited it keeps the lock until it exits.
protocol RuntimeLock: AnyObject, Sendable {
    var descriptor: Int32 { get }
    func release()
}

/// Everything the installer does to the machine. Callable from any thread. No
/// operation follows a symlink at the path it is given.
protocol RuntimeInstallerOps: SttCommandRunning {
    /// `url` may not exist yet; its volume is what counts.
    func machine(storageAt url: URL) -> RuntimeMachine
    func kind(of url: URL) throws -> RuntimeFileKind
    func names(in directory: URL) throws -> [String]
    func readFile(_ url: URL, maxBytes: Int) throws -> Data
    func linkTarget(of url: URL) throws -> String
    /// Executable, and without the quarantine flag.
    func isRunnable(_ url: URL) -> Bool
    /// With its parents, for the user only. An existing directory is left as it is.
    func makeDirectory(_ url: URL) throws
    /// False when the name is taken.
    func makeNewDirectory(_ url: URL) throws -> Bool
    /// Fails when the name is taken.
    func writeNewFile(_ data: Data, to url: URL, mode: UInt16) throws
    func makeSymlink(at url: URL, to target: String) throws
    func rename(_ source: URL, to destination: URL) throws
    /// A file, a symlink (not its target) or a whole directory.
    func remove(_ url: URL) throws
    /// nil when another process, or an earlier install of this one, holds it.
    func lock(_ url: URL) throws -> (any RuntimeLock)?
    /// Whether the command line of a process of this user holds `text`.
    func isNamedByProcess(_ text: String) throws -> Bool
    /// 8 lowercase hex digits.
    func newInstallID() -> String
}

struct RuntimeError: Error, CustomStringConvertible, Equatable {
    let description: String
}

// MARK: Files

/// The files the app bundle brings.
struct RuntimeBundle: Sendable {
    let uv: URL
    let resources: URL

    static let main = RuntimeBundle(
        uv: Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/uv"),
        resources: Bundle.main.bundleURL.appendingPathComponent("Contents/Resources"))
}

/// The runtime directory's rules. Blocking: never call it on the main actor.
struct RuntimeStore: Sendable {
    static let rootRelative = "Library/Application Support/Onoats/runtime"
    static let completeMarker = ".complete"
    static let addonsFile = ".addons"
    private static let temporaryPrefix = ".onoats-tmp-"
    private static let maxHelperBytes = 512 << 20
    private static let maxTextBytes = 1 << 20

    let root: URL
    let bundle: RuntimeBundle
    let ops: any RuntimeInstallerOps
    var log: @Sendable (String) -> Void = { NSLog("onoats runtime: %@", $0) }

    /// The user's own runtime. The poll reads it every second, so a message that repeats
    /// is logged once.
    static let standard = RuntimeStore(
        root: URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(rootRelative),
        bundle: .main, ops: NativeRuntimeOps(), log: { repeats.log($0) })

    private static let repeats = RepeatFilter()
    private final class RepeatFilter: @unchecked Sendable {
        private let lock = NSLock()
        private var last: String?
        func log(_ message: String) {
            let isNew = lock.withLock {
                defer { last = message }
                return last != message
            }
            if isNew { NSLog("onoats runtime: %@", message) }
        }
    }

    var helper: URL { root.appendingPathComponent("bin/uv") }
    var current: URL { root.appendingPathComponent("current") }
    var lockFile: URL { root.appendingPathComponent(".lock") }

    /// Whether `url` is inside the runtime directory, where an update deletes files.
    func holds(_ url: URL) -> Bool {
        let own = root.resolvingSymlinksInPath().standardizedFileURL.pathComponents
        return url.resolvingSymlinksInPath().standardizedFileURL.pathComponents.starts(with: own)
    }

    func directory(_ name: RuntimeDirectoryName) -> URL {
        root.appendingPathComponent(name.text, isDirectory: true)
    }
    static func python(in directory: URL) -> URL {
        directory.appendingPathComponent("venv/bin/python")
    }
    static func cli(in directory: URL) -> URL {
        directory.appendingPathComponent("venv/bin/onoats")
    }

    // MARK: Reading

    /// The directory name `current` points at, complete or not. nil when there is no
    /// `current`, or it is not a plain name of a version directory.
    private func currentName() throws -> RuntimeDirectoryName? {
        guard try ops.kind(of: current) == .symlink else { return nil }
        return RuntimeDirectoryName(try ops.linkTarget(of: current))
    }

    func status(appVersion: String, service: String) -> RuntimeStatus {
        do {
            guard let name = try currentName() else { return .notInstalled }
            let home = directory(name)
            guard try ops.kind(of: home) == .directory,
                try ops.kind(of: home.appendingPathComponent(Self.completeMarker)) == .regular
            else { return .notInstalled }
            let runtime = InstalledRuntime(name: name, addons: try addons(in: home))
            if name.version != appVersion { return .outdated(runtime) }
            if let addon = RuntimeAddon.needed(by: service), !runtime.addons.contains(addon) {
                return .needsAddon(addon, runtime)
            }
            return .ready(runtime)
        } catch {
            log("could not read the installed runtime: \(error)")
            return .notInstalled
        }
    }

    private func addons(in home: URL) throws -> [RuntimeAddon] {
        let file = home.appendingPathComponent(Self.addonsFile)
        guard try ops.kind(of: file) != .absent else { return [] }
        var found: Set<RuntimeAddon> = []
        for name in try textLines(of: file) {
            if let addon = RuntimeAddon(rawValue: name) {
                found.insert(addon)
            } else {
                log("ignored an unknown add-on in \(home.lastPathComponent)")
            }
        }
        return RuntimeAddon.allCases.filter(found.contains)
    }

    private func textLines(of file: URL) throws -> [String] {
        String(decoding: try ops.readFile(file, maxBytes: Self.maxTextBytes), as: UTF8.self)
            .split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
    }

    /// The packages that may be built from source, from the bundled list.
    func sourceBuilds() throws -> [String] {
        let names = try textLines(of: bundle.resources.appendingPathComponent("runtime-sdist-allow.txt"))
        for name in names {
            guard name.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]*$", options: .regularExpression) != nil else {
                throw RuntimeError(description: "The app's list of source packages is damaged.")
            }
        }
        return names
    }

    // MARK: Changing. The caller holds the lock.

    func acquireLock() throws -> any RuntimeLock {
        guard let lock = try ops.lock(lockFile) else {
            throw RuntimeError(description: Self.stillRunning)
        }
        return lock
    }
    static let stillRunning = "An install is still running"

    func makeVersionDirectory(version: String) throws -> RuntimeDirectoryName {
        for _ in 0..<16 {
            let name = RuntimeDirectoryName(version: version, id: ops.newInstallID())
            if try ops.makeNewDirectory(directory(name)) { return name }
        }
        throw RuntimeError(description: "Could not make a folder for the new runtime.")
    }

    /// Make `<runtime>/bin/uv` the bundle's bytes. The copy has no quarantine flag,
    /// with which macOS can block a nested program without a message, so the bundle's
    /// own `uv` is never run.
    func refreshHelper() throws {
        let wanted = try ops.readFile(bundle.uv, maxBytes: Self.maxHelperBytes)
        if try ops.kind(of: helper) == .regular, ops.isRunnable(helper),
            let present = try? ops.readFile(helper, maxBytes: Self.maxHelperBytes),
            SHA256.hash(data: present) == SHA256.hash(data: wanted) {
            return
        }
        try ops.makeDirectory(helper.deletingLastPathComponent())
        try replace(helper) { try ops.writeNewFile(wanted, to: $0, mode: 0o755) }
    }

    private func replace(_ destination: URL, make: (URL) throws -> Void) throws {
        let temporary = destination.deletingLastPathComponent()
            .appendingPathComponent(Self.temporaryPrefix + ops.newInstallID())
        do {
            try make(temporary)
            try ops.rename(temporary, to: destination)
        } catch {
            try? ops.remove(temporary)
            throw error
        }
    }

    /// `.addons`, then `.complete`, which so never lacks its add-ons. Returns the link that
    /// `select` puts in the place of `current`: made here, so that nothing which needs disk
    /// space is left for after the settings.
    func complete(_ name: RuntimeDirectoryName, addons: [RuntimeAddon]) throws -> URL {
        let home = directory(name)
        let list = addons.map { $0.rawValue + "\n" }.joined()
        try ops.writeNewFile(
            Data(list.utf8), to: home.appendingPathComponent(Self.addonsFile), mode: 0o600)
        try ops.writeNewFile(
            Data(), to: home.appendingPathComponent(Self.completeMarker), mode: 0o600)
        let link = root.appendingPathComponent(Self.temporaryPrefix + ops.newInstallID())
        try ops.makeSymlink(at: link, to: name.text)
        return link
    }

    func select(_ link: URL) throws { try ops.rename(link, to: current) }

    func discard(_ link: URL) { try? ops.remove(link) }

    /// A version directory holds only these. Anything else in one was put there by someone
    /// else, such as a recording folder chosen inside `<runtime>`.
    private static let ownContents: Set<String> = ["venv", addonsFile, completeMarker, ".DS_Store"]

    private func isOwn(_ name: String) throws -> Bool {
        let url = root.appendingPathComponent(name)
        guard RuntimeDirectoryName(name) != nil else { return false }
        // Deleting a link does not touch what it names.
        guard try ops.kind(of: url) == .directory else { return true }
        guard Self.ownContents.isSuperset(of: try ops.names(in: url)) else { return false }
        // The app only sees the recorder of its own data folder. One that a terminal
        // started for another folder still loads modules from here; its launcher runs
        // `<name>/venv/bin/python`.
        return try !ops.isNamedByProcess("/\(name)/venv/")
    }

    /// What pruning would delete: version directories that `current` does not name, and
    /// temporary files. A name that is not a version directory's is not ours to delete.
    /// Throws rather than guess when `current` cannot be read.
    private func leftovers() throws -> [URL] {
        guard try ops.kind(of: root) == .directory else { return [] }
        let kept = try currentName()?.text
        var found = try ops.names(in: root).filter { name in
            try isTemporary(name, in: root) || (name != kept && isOwn(name))
        }.map { root.appendingPathComponent($0) }
        let bin = helper.deletingLastPathComponent()
        if try ops.kind(of: bin) == .directory {
            found += try ops.names(in: bin).filter { try isTemporary($0, in: bin) }
                .map { bin.appendingPathComponent($0) }
        }
        return found
    }

    /// `replace` makes only files and links, so a folder with such a name is not ours.
    private func isTemporary(_ name: String, in directory: URL) throws -> Bool {
        guard name.hasPrefix(Self.temporaryPrefix) else { return false }
        return try ops.kind(of: directory.appendingPathComponent(name)) != .directory
    }

    var hasLeftovers: Bool { (try? leftovers().isEmpty) == false }

    /// Delete the leftovers. One that cannot be deleted stays for the next launch.
    func prune() {
        do {
            for url in try leftovers() {
                // Asked again: deleting the ones before it can take long, and a terminal can
                // have started a recorder from this one meanwhile.
                guard try ops.kind(of: url) != .directory || isOwn(url.lastPathComponent) else { continue }
                removeTree(url)
            }
        } catch {
            log("did not clean up: \(error)")
        }
    }

    /// A process of a killed group can still be writing for a moment, so try again.
    func removeTree(_ url: URL) {
        for attempt in 1...5 {
            do {
                guard try ops.kind(of: url) != .absent else { return }
                try ops.remove(url)
                return
            } catch {
                if attempt == 5 { log("could not delete \(url.lastPathComponent): \(error)") }
                usleep(50_000)
            }
        }
    }
}

// MARK: Commands

/// The children the installer starts, as argument lists and environments.
struct RuntimeCommands: Sendable {
    static let proxyNames = [
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ]

    let store: RuntimeStore
    let home: String
    let source: [String: String]

    /// Starts empty: nothing else of the app's environment reaches a child.
    private var baseEnvironment: [String: String] {
        var env = ["HOME": source["HOME"] ?? home, "LANG": source["LANG"] ?? "en_US.UTF-8"]
        for name in ["TMPDIR"] + Self.proxyNames { env[name] = source[name] }
        return env
    }

    private func uv(_ arguments: [String], lock: (any RuntimeLock)?) -> SessionSpec {
        var env = baseEnvironment
        env["UV_PYTHON_INSTALL_DIR"] = store.root.appendingPathComponent("python").path
        env["UV_CACHE_DIR"] = store.root.appendingPathComponent("cache").path
        env["UV_NO_CONFIG"] = "1"
        env["UV_SYSTEM_CERTS"] = "1"
        return SessionSpec(
            executable: store.helper, arguments: arguments, environment: env,
            workingDirectory: store.root,
            inheritedDescriptors: lock.map { [$0.descriptor] } ?? [], output: .separate)
    }

    func helperProbe() -> SessionSpec { uv(["--version"], lock: nil) }

    func makeVenv(_ directory: URL, lock: any RuntimeLock) -> SessionSpec {
        uv(
            ["venv", "--python", "3.12", "--python-preference", "only-managed",
             directory.appendingPathComponent("venv").path], lock: lock)
    }

    func installPackages(
        _ directory: URL, addons: [RuntimeAddon], sourceBuilds: [String], lock: any RuntimeLock
    ) -> SessionSpec {
        let resources = store.bundle.resources
        var arguments = [
            "pip", "install", "--python", RuntimeStore.python(in: directory).path,
            "--require-hashes", "--build-constraints",
            resources.appendingPathComponent("runtime-build-constraints.txt").path,
            "--only-binary", ":all:",
        ]
        for name in sourceBuilds { arguments += ["--no-binary", name] }
        for file in ["requirements-runtime.txt"] + addons.map(\.requirementsResource) {
            arguments += ["-r", resources.appendingPathComponent(file).path]
        }
        return uv(arguments, lock: lock)
    }

    func installOnoats(_ directory: URL, version: String, lock: any RuntimeLock) -> SessionSpec {
        uv(
            ["pip", "install", "--python", RuntimeStore.python(in: directory).path,
             "--no-deps", "--only-binary", ":all:"]
                + localWheelArguments + ["onoats==\(version)"], lock: lock)
    }

    /// A build with `DEBUG_INSTALLER` can take the unpublished wheel from a folder.
    private var localWheelArguments: [String] {
        #if DEBUG_INSTALLER
        if let folder = source["ONOATS_INSTALL_FIND_LINKS"], !folder.isEmpty {
            return ["--no-index", "--find-links", folder]
        }
        #endif
        return []
    }

    /// `HOME` as the working directory, because an explicit CLI has no `<runtime>`.
    func versionProbe(_ cli: URL, lock: (any RuntimeLock)? = nil) -> SessionSpec {
        SessionSpec(
            executable: cli, arguments: ["--version"], environment: baseEnvironment,
            workingDirectory: URL(fileURLWithPath: home, isDirectory: true),
            inheritedDescriptors: lock.map { [$0.descriptor] } ?? [], output: .separate)
    }
}

// MARK: Requests

/// Config keys that go in together after the verified install.
struct RuntimeConfigChange: Equatable, Sendable {
    let edits: [ConfigEdit]
    /// A Settings pick replaces the old value. A first-run choice never does.
    var replacesExisting = false
}

struct RuntimeInstallRequest: Equatable, Sendable {
    enum Kind: Sendable { case firstInstall, update, addon, reinstall }
    let kind: Kind
    /// The effective speech-to-text service the runtime is for.
    let service: String
    let addons: [RuntimeAddon]
    var config: [RuntimeConfigChange] = []

    /// Add-ons accumulate: the ones `installed` has, and the one `service` needs.
    init(
        kind: Kind, service: String, installed: InstalledRuntime?,
        config: [RuntimeConfigChange] = []
    ) {
        self.kind = kind
        self.service = service
        self.config = config
        let wanted = Set(installed?.addons ?? []).union([RuntimeAddon.needed(by: service)].compactMap { $0 })
        addons = RuntimeAddon.allCases.filter(wanted.contains)
    }
}

enum RuntimePreflight: Equatable, Sendable {
    case ok
    case unsupported(String)
    case lowSpace(String)

    /// Twice the largest footprint (every add-on, the interpreter and `uv`'s cache:
    /// 2.68 GB after a clean install with Whisper, measured 2026-12-28), rounded up.
    static let requiredBytes: Int64 = 5_400_000_000

    init(_ machine: RuntimeMachine) {
        let version = (machine.system.majorVersion, machine.system.minorVersion)
        if !machine.isAppleSilicon {
            self = .unsupported("Onoats needs a Mac with Apple Silicon.")
        } else if version < (14, 4) {
            self = .unsupported("Onoats needs macOS 14.4 or later.")
        } else if let free = machine.freeBytes, free < Self.requiredBytes {
            let format = { (bytes: Int64) in
                String(format: "%.1f GB", locale: Locale(identifier: "en_US_POSIX"), Double(bytes) / 1e9)
            }
            self = .lowSpace(
                "Onoats needs \(format(Self.requiredBytes)) of free disk space to install. "
                    + "This Mac has \(format(free)).")
        } else {
            self = .ok
        }
    }
}

enum RuntimeInstallStep: Equatable, Sendable {
    case preparing, checkingHelper, makingEnvironment, installingPackages, installingOnoats
    case verifying, publishing, cancelling
}

enum RuntimeInstallerState: Equatable, Sendable {
    case unsupported(String)
    case notInstalled, outdated, needsAddon(RuntimeAddon), ready
    case needsConsent(RuntimeInstallRequest)
    case installing(RuntimeInstallStep)
    case failed(String)
}

enum RuntimeInstallOutcome: Equatable, Sendable {
    case published(RuntimeInstallRequest)
    case failed(String)
    case cancelled
}

// MARK: State machine

@MainActor
final class RuntimeInstaller: ObservableObject {
    /// The hosts an install contacts, and the ones a model download does. Equal to
    /// `native/runtime-hosts.txt` and `native/model-hosts.txt`.
    nonisolated static let consentHosts = ["files.pythonhosted.org", "pypi.org", "releases.astral.sh"]
    nonisolated static let modelHosts = ["huggingface.co", "us.aws.cdn.hf.co"]
    /// A helper that macOS blocks never starts and never fails, so its probe is bounded.
    nonisolated static let helperProbeTimeout: TimeInterval = 60
    nonisolated static let versionProbeTimeout: TimeInterval = 5
    nonisolated static let helperBlocked =
        "macOS did not let Onoats start its installer. The app may still be in quarantine: "
        + "move Onoats to the Applications folder, open it from there and try again."
    nonisolated static let recorderShown = "Stop the recording first. Onoats cannot install while one runs."

    /// How the installer reaches the rest of the app.
    struct Host {
        /// The one no-recorder condition. nil before the first settled poll.
        var isRecorderFree: @MainActor () -> Bool?
        /// A command of the app runs: it can still be reading a runtime that `current` no
        /// longer names, so nothing is deleted meanwhile.
        var isCommandRunning: @MainActor () -> Bool = { false }
        /// The files changed: a gather that started before this must be dropped.
        var runtimeChanged: @MainActor (RuntimeStatus) -> Void
        var isConfigKeySet: @MainActor (_ section: String, _ key: String) -> Bool = {
            if case .absent = ConfigStore.readValuePresence(section: $0, key: $1) { return false }
            return true
        }
        var writeConfig: @MainActor ([ConfigEdit]) throws -> Void = { try ConfigStore.writeValues($0) }
    }

    /// One install from the consent click to its end. Its identity is the token: a
    /// result that belongs to another session is dropped.
    private final class Session {
        let request: RuntimeInstallRequest
        let generation: Int
        let cancel = CancelFlag()
        var lock: (any RuntimeLock)?
        var name: RuntimeDirectoryName?
        /// The new `current`, until it is in its place.
        var link: URL?
        /// The request's, and what another copy of the app added after the question.
        var addons: [RuntimeAddon]
        init(request: RuntimeInstallRequest, generation: Int) {
            self.request = request
            addons = request.addons
            self.generation = generation
        }
    }

    private enum Overlay: Equatable {
        case unsupported(String), needsConsent(RuntimeInstallRequest)
        case installing(RuntimeInstallStep), failed(String)
    }

    /// What the installer itself says; it hides `status` while set.
    @Published private var overlay: Overlay?
    /// What the disk says, from the model's gather. nil before the first one.
    @Published private(set) var status: RuntimeStatus?

    let store: RuntimeStore
    let appVersion: String
    private let commands: RuntimeCommands
    private let host: Host
    private let admission: AdmissionGate
    private let hop: MainActorHop
    /// Short file work, in order. A child is never waited for here.
    private let files: BackgroundRunner
    private let waiter: BackgroundRunner
    private let helperTimeout: TimeInterval
    private let versionTimeout: TimeInterval

    private var session: Session?
    /// What follows the check of the Mac that runs now; nil while none does.
    private var afterCheck: (@MainActor () -> Void)?
    private var cleanupPending = true
    private var isCleaning = false
    private var retryAction: (@MainActor () -> Void)?
    private var onEnd: (@MainActor (RuntimeInstallOutcome) -> Void)?

    init(
        store: RuntimeStore, appVersion: String, host: Host, admission: AdmissionGate,
        home: String = NSHomeDirectory(),
        environment: [String: String] = ProcessInfo.processInfo.environment,
        hop: MainActorHop = .mainQueue,
        files: BackgroundRunner = .serial(label: "net.varunsingh.onoats.runtime"),
        waiter: BackgroundRunner = .ownThread,
        helperTimeout: TimeInterval = RuntimeInstaller.helperProbeTimeout,
        versionTimeout: TimeInterval = RuntimeInstaller.versionProbeTimeout
    ) {
        self.store = store
        self.appVersion = appVersion
        self.host = host
        self.admission = admission
        self.hop = hop
        self.files = files
        self.waiter = waiter
        self.helperTimeout = helperTimeout
        self.versionTimeout = versionTimeout
        commands = RuntimeCommands(store: store, home: home, source: environment)
    }

    /// nil until the disk has been read once.
    var state: RuntimeInstallerState? {
        switch overlay {
        case .unsupported(let reason): return .unsupported(reason)
        case .needsConsent(let request): return .needsConsent(request)
        case .installing(let step): return .installing(step)
        case .failed(let reason): return .failed(reason)
        case nil: break
        }
        switch status {
        case nil: return nil
        case .notInstalled: return .notInstalled
        case .outdated: return .outdated
        case .needsAddon(let addon, _): return .needsAddon(addon)
        case .ready: return .ready
        }
    }

    /// Start is refused while this holds.
    var isInstalling: Bool { session != nil }

    /// Publishing is quick and must not stop half-way.
    var canCancel: Bool {
        switch overlay {
        case .needsConsent: return true
        case .installing(let step): return step != .publishing && step != .cancelling
        default: return false
        }
    }

    /// Why no install can begin now, or nil.
    var refusal: String? {
        host.isRecorderFree() == true ? nil : Self.recorderShown
    }

    /// The settings may be written and `current` not moved yet, so Quit waits for the end.
    var isPublishing: Bool { overlay == .installing(.publishing) }

    private var mayDelete: Bool { host.isRecorderFree() == true && !host.isCommandRunning() }

    /// The model's gather settled. Also the moment to clean up, once no recorder runs.
    func noteStatus(_ new: RuntimeStatus) {
        if status != new { status = new }
        cleanUpIfDue()
    }

    // MARK: Before the install

    /// Check the machine; nothing is downloaded or started. `then` runs only when it
    /// is good enough. Asked again during a check, the last `then` gets its answer.
    func preflight(then: @escaping @MainActor () -> Void) {
        guard session == nil, refusal == nil else { return }
        let isChecking = afterCheck != nil
        afterCheck = then
        guard !isChecking else { return }
        overlay = nil
        retryAction = nil
        let store = store
        let hop = hop
        files.submit {
            let result = RuntimePreflight(store.ops.machine(storageAt: store.root))
            hop.submit { [self] in
                guard let then = self.afterCheck else { return }
                self.afterCheck = nil
                switch result {
                case .ok: then()
                case .unsupported(let reason): self.overlay = .unsupported(reason)
                case .lowSpace(let reason):
                    self.overlay = .failed(reason)
                    self.retryAction = { [weak self] in self?.preflight(then: then) }
                }
            }
        }
    }

    /// Show the consent screen. `onEnd` hears each end of the install; a failed one can
    /// be followed by a Retry and another end.
    func askConsent(
        _ request: RuntimeInstallRequest,
        onEnd: (@MainActor (RuntimeInstallOutcome) -> Void)? = nil
    ) {
        guard session == nil else { return }
        self.onEnd = onEnd
        overlay = .needsConsent(request)
    }

    /// The update, add-on and reinstall flow: preflight, then consent.
    func begin(
        _ request: RuntimeInstallRequest,
        onEnd: (@MainActor (RuntimeInstallOutcome) -> Void)? = nil
    ) {
        preflight { [weak self] in self?.askConsent(request, onEnd: onEnd) }
    }

    func consent() {
        guard case .needsConsent(let request) = overlay, refusal == nil else { return }
        install(request)
    }

    func retry() {
        guard session == nil, case .failed = overlay, refusal == nil, let action = retryAction else { return }
        action()
    }

    /// Before the install this only drops the question. During it, the running
    /// command's group is signalled and the new directory deleted.
    func cancel() {
        guard canCancel else { return }
        if let session {
            overlay = .installing(.cancelling)
            session.cancel.cancel()
        } else {
            overlay = nil
            end(.cancelled)
        }
    }

    /// Put a failure away. What the disk says shows again.
    func dismissFailure() {
        switch overlay {
        case .failed, .unsupported: (overlay, retryAction) = (nil, nil)
        default: break
        }
    }

    private func end(_ outcome: RuntimeInstallOutcome) {
        let handler = onEnd
        if case .failed = outcome {} else { onEnd = nil }
        handler?(outcome)
    }

    // MARK: The install

    private func install(_ request: RuntimeInstallRequest) {
        guard session == nil, refusal == nil else { return }
        retryAction = { [weak self] in self?.install(request) }
        guard let generation = admission.openGeneration else {
            overlay = .failed(SttCommands.spawnFailure(SttAppQuitting()))
            return
        }
        let session = Session(request: request, generation: generation)
        self.session = session
        overlay = .installing(.preparing)
        let store = store
        let version = appVersion
        onFiles(session, {
            guard RuntimeVersion.isValid(version) else {
                throw RuntimeError(description: "The app has no usable version number.")
            }
            try store.ops.makeDirectory(store.root)
            let lock = try store.acquireLock()
            do {
                // Read again under the lock: the question can have been open for long.
                let present = store.status(appVersion: version, service: "").installed?.addons ?? []
                return (lock, try store.makeVersionDirectory(version: version), present)
            } catch {
                lock.release()
                throw error
            }
        }, always: { (made: (any RuntimeLock, RuntimeDirectoryName, [RuntimeAddon])) in
            // Even for a cancelled install: `abandon` needs both.
            session.lock = made.0
            session.name = made.1
            session.addons = RuntimeAddon.allCases.filter { session.addons.contains($0) || made.2.contains($0) }
        }) { [weak self] made in
            self?.checkHelper(session, lock: made.0, directory: store.directory(made.1))
        }
    }

    private func checkHelper(_ session: Session, lock: any RuntimeLock, directory: URL) {
        runHelper(session, .checkingHelper, commands.helperProbe(), timeout: helperTimeout) { [weak self] in
            self?.installSteps(session, lock: lock, directory: directory)
        }
    }

    /// No time limit from here on: these commands download, and a slow network is not a
    /// blocked program.
    private func installSteps(_ session: Session, lock: any RuntimeLock, directory: URL) {
        let commands = commands
        let version = appVersion
        runHelper(session, .makingEnvironment, commands.makeVenv(directory, lock: lock)) { [weak self] in
            guard let self else { return }
            let store = self.store
            self.onFiles(session, { try store.sourceBuilds() }) { [weak self] names in
                self?.runHelper(
                    session, .installingPackages,
                    commands.installPackages(
                        directory, addons: session.addons, sourceBuilds: names, lock: lock)
                ) { [weak self] in
                    self?.runHelper(
                        session, .installingOnoats,
                        commands.installOnoats(directory, version: version, lock: lock)
                    ) { [weak self] in
                        self?.verify(session, lock: lock, directory: directory)
                    }
                }
            }
        }
    }

    private func verify(_ session: Session, lock: any RuntimeLock, directory: URL) {
        overlay = .installing(.verifying)
        let probe = commands.versionProbe(RuntimeStore.cli(in: directory), lock: lock)
        run(session, probe, timeout: versionTimeout) { [weak self] result in
            guard let self else { return }
            let found = RuntimeVersion.parse(result)
            guard found == self.appVersion else {
                let problem = found.map { "is version \($0), but this app needs \(self.appVersion)" }
                    ?? "did not report its version"
                return self.abandon(session, .failed("The installed onoats \(problem)."))
            }
            self.publish(session)
        }
    }

    /// From here on the install goes to its end: Quit must not delete a directory that
    /// `current` may already name. The markers come before the settings: a full disk fails
    /// there, and the old runtime must not be left with settings that need the new one.
    private func publish(_ session: Session) {
        guard let name = session.name else { return }
        overlay = .installing(.publishing)
        let store = store
        let addons = session.addons
        onFiles(session, stoppable: false, { try store.complete(name, addons: addons) }) { [weak self] link in
            session.link = link
            self?.saveAndSelect(session, link)
        }
    }

    private func saveAndSelect(_ session: Session, _ link: URL) {
        // On the main actor, so a Settings write cannot interleave with this one. Before
        // `current` moves, so a crash after that cannot lose the user's choices.
        do {
            let edits = session.request.config.filter { change in
                change.replacesExisting
                    || !change.edits.contains { host.isConfigKeySet($0.section, $0.key) }
            }.flatMap(\.edits)
            if !edits.isEmpty { try host.writeConfig(edits) }
        } catch {
            return abandon(session, .failed("Could not save the settings: \(error)"))
        }
        let store = store
        onFiles(session, stoppable: false, { try store.select(link) }) { [weak self] in
            self?.finish(session)
        }
    }

    /// The new runtime is in use. Delete the old one, unless a recorder that was started
    /// outside the app may be running from it.
    private func finish(_ session: Session) {
        let mayPrune = mayDelete
        cleanupPending = !mayPrune
        let store = store
        let version = appVersion
        let service = session.request.service
        onFiles(session, stoppable: false, { () -> RuntimeStatus in
            if mayPrune { store.prune() }
            return store.status(appVersion: version, service: service)
        }) { [weak self] status in
            guard let self else { return }
            session.lock?.release()
            self.session = nil
            self.overlay = nil
            self.retryAction = nil
            self.status = status
            self.host.runtimeChanged(status)
            self.end(.published(session.request))
        }
    }

    /// Delete the incomplete directory, then give up the lock, then say how it ended, so
    /// a Retry never meets this install's own lock.
    private func abandon(_ session: Session, _ outcome: RuntimeInstallOutcome) {
        let store = store
        let hop = hop
        let lock = session.lock
        let name = session.name
        let link = session.link
        files.submit {
            if let link { store.discard(link) }
            if let name { store.removeTree(store.directory(name)) }
            lock?.release()
            hop.submit { [self] in
                guard self.session === session else { return }
                self.session = nil
                if case .failed(let reason) = outcome {
                    self.overlay = .failed(reason)
                } else {
                    self.overlay = nil
                    self.retryAction = nil
                }
                self.end(outcome)
            }
        }
    }

    // MARK: Effects of a session

    /// File work off the main actor; `then` runs only while the install goes on.
    /// `stoppable`: a Cancel or Quit that came meanwhile ends the install.
    private func onFiles<T: Sendable>(
        _ session: Session, stoppable: Bool = true, _ work: @escaping @Sendable () throws -> T,
        always: (@MainActor (T) -> Void)? = nil,
        then: @escaping @MainActor (T) -> Void
    ) {
        let hop = hop
        files.submit {
            let result = Result { try work() }
            hop.submit { [self] in
                guard self.session === session else { return }
                if case .success(let value) = result { always?(value) }
                self.proceed(session, stoppable: stoppable, result, then: then)
            }
        }
    }

    private func proceed<T>(
        _ session: Session, stoppable: Bool = true, _ result: Result<T, Error>,
        then: @MainActor (T) -> Void
    ) {
        if stoppable, session.cancel.isCancelled { return abandon(session, .cancelled) }
        // Quit ends the running command, whose own result then says only that it died.
        if stoppable, admission.openGeneration != session.generation {
            return abandon(session, .failed(SttCommands.spawnFailure(SttAppQuitting())))
        }
        switch result {
        case .success(let value): then(value)
        case .failure(let error):
            abandon(session, .failed(
                error is SttAppQuitting ? SttCommands.spawnFailure(error) : "\(error)"))
        }
    }

    /// Run `uv`, after making sure that it is still the bundle's.
    private func runHelper(
        _ session: Session, _ step: RuntimeInstallStep, _ spec: SessionSpec,
        timeout: TimeInterval? = nil, then: @escaping @MainActor () -> Void
    ) {
        overlay = .installing(step)
        let store = store
        onFiles(session, { try store.refreshHelper() }) { [weak self] in
            self?.run(session, spec, timeout: timeout) { [weak self] result in
                if result.timedOut {
                    self?.abandon(session, .failed(Self.helperBlocked))
                } else if result.status != 0 {
                    self?.abandon(session, .failed(
                        Self.lastErrorLine(result.outputTail)
                            ?? "The installer stopped with an error (\(result.status))."))
                } else {
                    then()
                }
            }
        }
    }

    private func run(
        _ session: Session, _ spec: SessionSpec, timeout: TimeInterval?,
        then: @escaping @MainActor (SessionResult) -> Void
    ) {
        let hop = hop
        let runner = store.ops
        let admission = admission
        let generation = session.generation
        let cancel = session.cancel
        waiter.submit {
            let result = AdmittedCommand.run(
                spec, runner: runner, admission: admission, generation: generation,
                timeout: timeout, onStart: { cancel.attach($0) })
            hop.submit { [self] in
                guard self.session === session else { return }
                self.proceed(session, result, then: then)
            }
        }
    }

    /// The last line with text in what a command wrote to standard error. A proxy
    /// address in it can hold a password, so everything before an `@` goes.
    nonisolated static func lastErrorLine(_ tail: Data) -> String? {
        let text = String(decoding: tail, as: UTF8.self)
            .replacingOccurrences(
                of: "\u{1B}\\[[0-?]*[ -/]*[@-~]", with: "", options: .regularExpression)
            .replacingOccurrences(of: "://\\S*@", with: "://", options: .regularExpression)
        let lines = text.split(whereSeparator: \.isNewline).map { line in
            String(String.UnicodeScalarView(
                line.unicodeScalars.filter { $0.properties.generalCategory != .control
                    && $0.properties.generalCategory != .format }))
                .trimmingCharacters(in: .whitespaces)
        }
        return lines.last { !$0.isEmpty }.map { String($0.prefix(300)) }
    }

    // MARK: Launch cleanup

    /// Once per launch, and again after an install that had to leave the old directory.
    private func cleanUpIfDue() {
        guard cleanupPending, !isCleaning, session == nil, mayDelete else { return }
        isCleaning = true
        let store = store
        let hop = hop
        files.submit {
            var problem: String?
            if store.hasLeftovers {
                do {
                    let lock = try store.acquireLock()
                    store.prune()
                    lock.release()
                } catch { problem = "\(error)" }
            }
            let failure = problem
            hop.submit { [self] in
                self.isCleaning = false
                self.cleanupPending = false
                guard let failure, self.session == nil, self.overlay == nil else { return }
                self.overlay = .failed(failure)
                self.retryAction = { [weak self] in
                    self?.overlay = nil
                    self?.cleanupPending = true
                    self?.cleanUpIfDue()
                }
            }
        }
    }
}

// MARK: Settings' sink

/// Settings: a service that needs an add-on the app's runtime lacks is saved by the install
/// of that add-on, after its version check. Every other choice goes on to `next`.
@MainActor
final class AddonSink: SttCommitSink {
    typealias End = @MainActor (RuntimeInstallOutcome) -> Void
    private let next: any SttCommitSink
    private let request: @MainActor (_ service: String) -> RuntimeInstallRequest?
    /// Returns why the install cannot begin, or nil.
    private let install: @MainActor (RuntimeInstallRequest, @escaping End) -> String?
    /// Why no service can be picked now: an install is running.
    private let busy: @MainActor () -> String?
    /// Drop the question or the failed install of an earlier pick: its Retry would write
    /// that service over this one.
    private let drop: @MainActor () -> Void

    init(
        next: any SttCommitSink, busy: @escaping @MainActor () -> String?,
        drop: @escaping @MainActor () -> Void,
        request: @escaping @MainActor (_ service: String) -> RuntimeInstallRequest?,
        install: @escaping @MainActor (RuntimeInstallRequest, @escaping End) -> String?
    ) {
        self.next = next
        self.busy = busy
        self.drop = drop
        self.request = request
        self.install = install
    }

    @discardableResult
    func commit(
        _ choice: SttChoice, completion: @escaping @MainActor (CommitState) -> Void
    ) -> SttCommitHandle? {
        guard case .service(let service) = choice else {
            return next.commit(choice, completion: completion)
        }
        // The install writes its own service at the end, over whatever is saved meanwhile.
        if let reason = busy() {
            completion(.failed(reason))
            return nil
        }
        guard var wanted = request(service) else {
            drop()
            return next.commit(choice, completion: completion)
        }
        wanted.config = [RuntimeConfigChange(
            edits: [ConfigEdit(section: "stt", key: "service", value: service)],
            replacesExisting: true)]
        completion(.saving)
        let refusal = install(wanted) { outcome in
            switch outcome {
            case .published: completion(.saved)
            case .cancelled: completion(.idle)
            case .failed(let reason): completion(.failed(reason))
            }
        }
        if let refusal { completion(.failed(refusal)) }
        return nil
    }
}
