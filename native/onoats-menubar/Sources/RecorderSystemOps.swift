// Process, filesystem, clock and polling boundaries for RecorderModel.
import AppKit
import Darwin
import Foundation

protocol ProcessHandle: AnyObject {
    var pid: Int32 { get }
    var isRunning: Bool { get }
    var terminationStatus: Int32 { get }
    func terminate()
}

protocol PollHandle: AnyObject { func cancel() }

/// Retained authority for one exclusively-created app-owned run log. The URL
/// is presentation metadata only; child output and machine reads stay on the
/// reserved inode through duplicated descriptors.
protocol RunLogSink: AnyObject {
    var url: URL { get }
    func duplicateOutputHandle() throws -> FileHandle?
    func readTail(maxBytes: Int) -> String?
    func closeOwner()
}

/// Compatibility sink for injected SystemOps implementations. Production
/// NativeSystemOps overrides reservation with DescriptorRunLogSink below.
private final class URLRunLogSink: RunLogSink {
    let url: URL
    private let tailReader: (Int) -> String?
    init(url: URL, tailReader: @escaping (Int) -> String?) {
        self.url = url
        self.tailReader = tailReader
    }
    func duplicateOutputHandle() throws -> FileHandle? { nil }
    func readTail(maxBytes: Int) -> String? {
        tailReader(maxBytes)
    }
    func closeOwner() {}
}

struct ProcessRequest {
    let executable: URL
    let arguments: [String]
    let environment: [String: String]?
    let outputSink: RunLogSink?
    var appendOutputTo: URL? { outputSink?.url }

    init(
        executable: URL, arguments: [String], environment: [String: String]?,
        outputSink: RunLogSink?
    ) {
        self.executable = executable
        self.arguments = arguments
        self.environment = environment
        self.outputSink = outputSink
    }
}

/// Keeps optional Process.arguments construction semantics while process
/// creation itself remains wholly behind SystemOps.
struct ProcessArguments {
    var arguments: [String]?
}

/// Outcome of one bounded process-identity probe. A timeout, overflow or launch
/// failure is `unknown`, never `absent`: a slow `ps` says nothing about whether
/// the recorder is alive, so callers keep their last proven verdict instead of
/// reading it as "dead".
enum CommandLineProbe: Equatable {
    /// The process exists and this is its full command line.
    case command(String)
    /// `ps` proved no such process (exit 1, no output).
    case absent
    /// The probe did not prove either; the caller must not infer liveness.
    case unknown
}

/// The reads a lifecycle refresh makes, so one gather serves both the 1 s poll
/// (off the main actor) and the inline `refresh()` (on it).
protocol RefreshReading {
    func read(_ url: URL, maxBytes: Int) -> Data?
    func isAlive(_ pid: Int32) -> Bool
    func command(of pid: Int32) -> CommandLineProbe
    /// What the app's own runtime folder holds.
    func runtime(appVersion: String, service: String) -> RuntimeStatus
}

/// The reads for the 1 s poll, callable from any thread (the poll's queue), so a
/// slow disk or a stalled `ps` cannot freeze the menu. Supplied by
/// `SystemOps.backgroundReader`.
struct RefreshReader: RefreshReading, Sendable {
    let readData: @Sendable (URL, Int) -> Data?
    let processIsAlive: @Sendable (Int32) -> Bool
    let commandLine: @Sendable (Int32) -> CommandLineProbe
    let runtimeStatus: @Sendable (_ appVersion: String, _ service: String) -> RuntimeStatus

    func read(_ url: URL, maxBytes: Int) -> Data? { readData(url, maxBytes) }
    func isAlive(_ pid: Int32) -> Bool { processIsAlive(pid) }
    func command(of pid: Int32) -> CommandLineProbe { commandLine(pid) }
    func runtime(appVersion: String, service: String) -> RuntimeStatus {
        runtimeStatus(appVersion, service)
    }
}

/// Hands work to the main actor from any thread, delivered in the order it was
/// handed over. Supplied by `SystemOps.mainActorHop`.
struct MainActorHop: Sendable {
    let submit: @Sendable (@escaping @Sendable @MainActor () -> Void) -> Void

    static let mainQueue = MainActorHop { work in
        DispatchQueue.main.async { MainActor.assumeIsolated { work() } }
    }
}

/// Where work runs off the main actor: the lifecycle reads
/// (`SystemOps.backgroundRunner`) and the audio-device monitor's reads and sets.
struct BackgroundRunner: Sendable {
    let submit: @Sendable (@escaping @Sendable () -> Void) -> Void

    /// Concurrent, so a read stuck on an unresponsive volume does not hold up a
    /// read of another directory or of a newly spawned recorder.
    static let concurrent: BackgroundRunner = {
        let queue = DispatchQueue(
            label: "net.varunsingh.onoats.refresh", qos: .userInitiated,
            attributes: .concurrent)
        return BackgroundRunner { queue.async(execute: $0) }
    }()

    /// One `.userInitiated` serial queue: blocks run one at a time, in order.
    static func serial(label: String) -> BackgroundRunner {
        let queue = DispatchQueue(label: label, qos: .userInitiated)
        return BackgroundRunner { queue.async(execute: $0) }
    }
}

extension BackgroundRunner {
    /// A thread for each block, for work that waits for minutes: in a queue's pool it
    /// would hold a thread that short reads need.
    static let ownThread = BackgroundRunner { work in
        let thread = Thread(block: work)
        thread.name = "onoats-waiter"
        thread.start()
    }
}

/// All process, signal, file, clock, polling and main-actor delivery effects
/// used by the model.
@MainActor
protocol SystemOps: AnyObject {
    /// Off-main-actor versions of `readData`/`processIsAlive`/`commandLine`/`runtimeStatus`.
    var backgroundReader: RefreshReader { get }
    /// Where `backgroundReader` reads run.
    var backgroundRunner: BackgroundRunner { get }
    /// How device snapshots, mic-change wakes and the poll's results reach the
    /// main actor.
    var mainActorHop: MainActorHop { get }
    func spawn(
        _ request: ProcessRequest,
        onExit: @escaping @MainActor (ProcessHandle) -> Void
    ) throws -> ProcessHandle
    func processIsAlive(_ pid: Int32) -> Bool
    func commandLine(_ pid: Int32) -> CommandLineProbe
    func runtimeStatus(appVersion: String, service: String) -> RuntimeStatus
    /// The app's own runtime, for the installer, and where its short file work runs, in
    /// order.
    var runtimeStore: RuntimeStore { get }
    var runtimeRunner: BackgroundRunner { get }
    /// One short check of the CLI (`CommandLineChecks`), its standard output alone.
    func runCheck(
        _ arguments: [String], timeout: TimeInterval, through commands: () -> SttCommands,
        completion: @escaping SttCommands.Completion)
    /// Every read is bounded and no-follow; there is deliberately no unbounded
    /// read requirement, so a conformer cannot silently regress to one.
    func readData(at url: URL, maxBytes: Int) -> Data?
    func readTail(at url: URL, maxBytes: Int) -> String?
    func write(_ data: Data, to url: URL) throws
    func reserveFile(at url: URL) throws -> Bool
    func reserveRunLogSink(at url: URL) throws -> RunLogSink?
    func deleteRegularFile(at url: URL) throws
    func fileExists(at url: URL) -> Bool
    func isRegularFile(at url: URL) -> Bool
    func isExecutable(at url: URL) -> Bool
    func contentsOfDirectory(at url: URL) -> [URL]
    func open(_ url: URL)
    /// False when macOS refuses, as it does while a dialog is open. Otherwise the app ends.
    func terminateApplication() -> Bool
    func now() -> Date
    func schedule(every interval: TimeInterval, _ action: @escaping @MainActor () -> Void)
        -> PollHandle
    func schedule(after interval: TimeInterval, _ action: @escaping @MainActor () -> Void)
        -> PollHandle
}

extension SystemOps {
    var backgroundRunner: BackgroundRunner { .concurrent }
    var mainActorHop: MainActorHop { .mainQueue }
    func terminateApplication() -> Bool {
        NSApp.terminate(nil)
        return false
    }
    func contentsOfDirectory(at url: URL) -> [URL] {
        (try? FileManager.default.contentsOfDirectory(
            at: url, includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles])) ?? []
    }
    func reserveFile(at url: URL) throws -> Bool {
        guard !fileExists(at: url) else { return false }
        try write(Data(), to: url)
        return true
    }
    func reserveRunLogSink(at url: URL) throws -> RunLogSink? {
        guard try reserveFile(at: url) else { return nil }
        return URLRunLogSink(url: url) { [weak self] maxBytes in
            self?.readTail(at: url, maxBytes: maxBytes)
        }
    }
    func open(_ url: URL) { NSWorkspace.shared.open(url) }
}

private final class NativeProcessHandle: ProcessHandle {
    let process: Process
    private var output: FileHandle?
    init(_ process: Process, output: FileHandle? = nil) {
        self.process = process
        self.output = output
    }
    var pid: Int32 { process.processIdentifier }
    var isRunning: Bool { process.isRunning }
    var terminationStatus: Int32 { process.terminationStatus }
    func terminate() { process.terminate() }
    func closeOutput() {
        try? output?.close()
        output = nil
    }
}

private final class DescriptorRunLogSink: RunLogSink {
    let url: URL
    private var descriptor: Int32

    init(url: URL, descriptor: Int32) {
        self.url = url
        self.descriptor = descriptor
    }

    deinit { closeOwner() }

    func duplicateOutputHandle() throws -> FileHandle? {
        guard descriptor >= 0 else { throw POSIXError(.EBADF) }
        let duplicate = Darwin.fcntl(descriptor, F_DUPFD_CLOEXEC, 0)
        guard duplicate >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        return FileHandle(fileDescriptor: duplicate, closeOnDealloc: true)
    }

    func readTail(maxBytes: Int) -> String? {
        guard descriptor >= 0, maxBytes > 0 else { return nil }
        let duplicate = Darwin.dup(descriptor)
        guard duplicate >= 0 else { return nil }
        let handle = FileHandle(fileDescriptor: duplicate, closeOnDealloc: true)
        defer { try? handle.close() }
        guard let size = try? handle.seekToEnd() else { return nil }
        let offset = size > UInt64(maxBytes) ? size - UInt64(maxBytes) : 0
        do {
            try handle.seek(toOffset: offset)
            guard let data = try handle.read(upToCount: maxBytes) else { return nil }
            return String(decoding: data, as: UTF8.self)
        } catch {
            return nil
        }
    }

    func closeOwner() {
        if descriptor >= 0 {
            Darwin.close(descriptor)
            descriptor = -1
        }
    }
}

/// Reads a child's pipe to EOF on a background queue, keeping at most
/// `maxBytes`; `nil` from `wait(until:)` means EOF missed the deadline or the
/// output overflowed the bound.
private final class BoundedPipeDrain: @unchecked Sendable {
    private let lock = NSLock()
    private let finished = DispatchSemaphore(value: 0)
    private var data = Data()
    private var overflowed = false

    init(_ handle: FileHandle, maxBytes: Int) {
        DispatchQueue.global(qos: .userInitiated).async { [self] in
            while true {
                let chunk = handle.availableData
                if chunk.isEmpty { break }
                lock.lock()
                if data.count + chunk.count > maxBytes {
                    overflowed = true
                } else {
                    data.append(chunk)
                }
                lock.unlock()
            }
            finished.signal()
        }
    }

    func wait(until deadline: DispatchTime) -> Data? {
        guard finished.wait(timeout: deadline) == .success else { return nil }
        lock.lock()
        defer { lock.unlock() }
        return overflowed ? nil : data
    }
}

private final class NativePollHandle: PollHandle {
    let timer: Timer
    init(_ timer: Timer) { self.timer = timer }
    func cancel() { timer.invalidate() }
}

@MainActor
final class NativeSystemOps: SystemOps {
    var runtimeStore: RuntimeStore { .standard }
    let runtimeRunner = BackgroundRunner.serial(label: "net.varunsingh.onoats.runtime")

    func runCheck(
        _ arguments: [String], timeout: TimeInterval, through commands: () -> SttCommands,
        completion: @escaping SttCommands.Completion
    ) {
        commands().run(arguments, output: .separate, timeout: timeout, completion: completion)
    }

    func spawn(
        _ request: ProcessRequest,
        onExit: @escaping @MainActor (ProcessHandle) -> Void
    ) throws -> ProcessHandle {
        let process = Process()
        process.executableURL = request.executable
        process.arguments = request.arguments
        process.environment = request.environment
        var capturedOutput: FileHandle?
        if let sink = request.outputSink,
           let output = try sink.duplicateOutputHandle() {
            capturedOutput = output
            process.standardOutput = output
            process.standardError = output
        }
        let handle = NativeProcessHandle(process, output: capturedOutput)
        process.terminationHandler = { [weak handle] _ in
            guard let handle else { return }
            handle.closeOutput()
            Task { @MainActor in onExit(handle) }
        }
        do {
            try process.run()
        } catch {
            process.terminationHandler = nil
            handle.closeOutput()
            throw error
        }
        return handle
    }

    func processIsAlive(_ pid: Int32) -> Bool { Self.signalProbe(pid) }

    private nonisolated static func signalProbe(_ pid: Int32) -> Bool {
        kill(pid, 0) == 0 || errno == EPERM
    }

    /// Built per poll from copies of the probe seams, so the refresh queue never
    /// reads this main-actor object's mutable state.
    var backgroundReader: RefreshReader {
        let executable = commandLineExecutable
        let timeout = commandLineTimeout
        return RefreshReader(
            readData: { url, maxBytes in Self.boundedRead(at: url, maxBytes: maxBytes) },
            processIsAlive: { pid in Self.signalProbe(pid) },
            commandLine: { pid in
                Self.probeCommandLine(pid, executable: executable, timeout: timeout)
            },
            runtimeStatus: { RuntimeStore.standard.status(appVersion: $0, service: $1) })
    }

    func runtimeStatus(appVersion: String, service: String) -> RuntimeStatus {
        RuntimeStore.standard.status(appVersion: appVersion, service: service)
    }

    /// Upper bound on the wait for one `ps` identity probe. A stalled `ps` is
    /// killed and yields `.unknown` (identity unproven: the model keeps its last
    /// proven verdict for that generation) instead of freezing the menu bar; the
    /// next lifecycle refresh probes again.
    var commandLineTimeout: TimeInterval = 1.0
    /// Test seam: the identity probe executable (production: `/bin/ps`).
    var commandLineExecutable = URL(fileURLWithPath: "/bin/ps")
    nonisolated static let commandLineMaxBytes = 64 * 1024

    func commandLine(_ pid: Int32) -> CommandLineProbe {
        Self.probeCommandLine(pid, executable: commandLineExecutable, timeout: commandLineTimeout)
    }

    private nonisolated static func probeCommandLine(
        _ pid: Int32, executable: URL, timeout: TimeInterval
    ) -> CommandLineProbe {
        let process = Process()
        process.executableURL = executable
        process.arguments = ["-p", "\(pid)", "-o", "command="]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }
        do { try process.run() } catch { return .unknown }
        // Drain off the main actor so a full pipe can never stall `ps`, and so
        // neither the read nor the exit wait is unbounded on the main actor.
        let output = BoundedPipeDrain(
            pipe.fileHandleForReading, maxBytes: Self.commandLineMaxBytes)
        let deadline = DispatchTime.now() + timeout
        let exitedInTime = exited.wait(timeout: deadline) == .success
        if !exitedInTime { stopStalledProbe(process, exited: exited) }
        guard exitedInTime, let data = output.wait(until: deadline) else {
            return .unknown
        }
        let value = String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        switch process.terminationStatus {
        case 0:
            return value.isEmpty ? .unknown : .command(value)
        case 1 where value.isEmpty:
            return .absent
        default:
            return .unknown
        }
    }

    /// Terminate, then kill, then reap a probe that missed its deadline, each
    /// step bounded: a `ps` that ignores SIGTERM must not outlive the probe.
    private nonisolated static func stopStalledProbe(_ process: Process, exited: DispatchSemaphore) {
        process.terminate()
        if exited.wait(timeout: .now() + 0.2) == .success { return }
        kill(process.processIdentifier, SIGKILL)
        _ = exited.wait(timeout: .now() + 0.5)
    }

    private nonisolated static func openRegularFile(at url: URL) -> FileHandle? {
        let descriptor = Darwin.open(
            url.path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW)
        guard descriptor >= 0 else { return nil }
        var metadata = Darwin.stat()
        guard Darwin.fstat(descriptor, &metadata) == 0,
              metadata.st_mode & S_IFMT == S_IFREG,
              metadata.st_uid == Darwin.geteuid(),
              metadata.st_mode & (S_IWGRP | S_IWOTH) == 0 else {
            Darwin.close(descriptor)
            return nil
        }
        return FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    }
    func readData(at url: URL, maxBytes: Int) -> Data? {
        Self.boundedRead(at: url, maxBytes: maxBytes)
    }

    private nonisolated static func boundedRead(at url: URL, maxBytes: Int) -> Data? {
        guard maxBytes > 0,
              let handle = openRegularFile(at: url) else { return nil }
        defer { try? handle.close() }
        guard let size = try? handle.seekToEnd(), size <= UInt64(maxBytes) else { return nil }
        do {
            try handle.seek(toOffset: 0)
            guard let data = try handle.read(upToCount: maxBytes) else { return nil }
            var opened = Darwin.stat()
            var current = Darwin.stat()
            guard Darwin.fstat(handle.fileDescriptor, &opened) == 0,
                  opened.st_size <= off_t(maxBytes),
                  opened.st_uid == Darwin.geteuid(),
                  opened.st_mode & (S_IWGRP | S_IWOTH) == 0,
                  Darwin.lstat(url.path, &current) == 0,
                  current.st_mode & S_IFMT == S_IFREG,
                  current.st_uid == Darwin.geteuid(),
                  current.st_mode & (S_IWGRP | S_IWOTH) == 0,
                  opened.st_dev == current.st_dev,
                  opened.st_ino == current.st_ino else { return nil }
            return data
        } catch {
            return nil
        }
    }
    func readTail(at url: URL, maxBytes: Int) -> String? {
        guard maxBytes > 0,
              let handle = Self.openRegularFile(at: url) else { return nil }
        defer { try? handle.close() }
        guard let size = try? handle.seekToEnd() else { return nil }
        let offset = size > UInt64(maxBytes) ? size - UInt64(maxBytes) : 0
        do {
            try handle.seek(toOffset: offset)
            guard let data = try handle.read(upToCount: maxBytes) else { return nil }
            return String(decoding: data, as: UTF8.self)
        } catch {
            return nil
        }
    }
    func write(_ data: Data, to url: URL) throws { try data.write(to: url, options: .atomic) }
    func reserveFile(at url: URL) throws -> Bool {
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let descriptor = Darwin.open(
            url.path, O_WRONLY | O_CREAT | O_EXCL | O_APPEND | O_CLOEXEC,
            S_IRUSR | S_IWUSR)
        if descriptor >= 0 {
            Darwin.close(descriptor)
            return true
        }
        if errno == EEXIST { return false }
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    func reserveRunLogSink(at url: URL) throws -> RunLogSink? {
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let descriptor = Darwin.open(
            url.path, O_RDWR | O_CREAT | O_EXCL | O_APPEND | O_CLOEXEC | O_NOFOLLOW,
            S_IRUSR | S_IWUSR)
        if descriptor >= 0 {
            return DescriptorRunLogSink(url: url, descriptor: descriptor)
        }
        if errno == EEXIST { return nil }
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    // Test seam at the pathname replacement boundary, before atomic quarantine.
    var beforeLogQuarantine: ((URL) -> Void)?
    var afterLogQuarantine: ((URL) -> Void)?
    func deleteRegularFile(at url: URL) throws {
        guard let handle = Self.openRegularFile(at: url) else { throw POSIXError(.EINVAL) }
        defer { try? handle.close() }
        var opened = Darwin.stat()
        guard Darwin.fstat(handle.fileDescriptor, &opened) == 0 else {
            throw POSIXError(.EINVAL)
        }
        let quarantine = url.deletingLastPathComponent().appendingPathComponent(
            ".onoats-prune-\(UUID().uuidString)", isDirectory: true)
        guard Darwin.mkdir(quarantine.path, S_IRWXU) == 0 else {
            throw POSIXError(.EIO)
        }
        defer { _ = Darwin.rmdir(quarantine.path) }
        let moved = quarantine.appendingPathComponent("candidate")
        beforeLogQuarantine?(url)
        guard Darwin.rename(url.path, moved.path) == 0 else { throw POSIXError(.EIO) }
        afterLogQuarantine?(url)
        var current = Darwin.stat()
        guard Darwin.lstat(moved.path, &current) == 0,
              opened.st_dev == current.st_dev, opened.st_ino == current.st_ino,
              current.st_mode & S_IFMT == S_IFREG else {
            // Never replace a new arrival while restoring a raced candidate.
            // If occupied, retain the candidate in quarantine rather than lose it.
            _ = Darwin.renamex_np(moved.path, url.path, UInt32(RENAME_EXCL))
            throw POSIXError(.EINVAL)
        }
        guard Darwin.unlink(moved.path) == 0 else { throw POSIXError(.EIO) }
    }
    func fileExists(at url: URL) -> Bool { FileManager.default.fileExists(atPath: url.path) }
    func isRegularFile(at url: URL) -> Bool {
        guard let values = try? url.resourceValues(forKeys: [
            .isRegularFileKey, .isSymbolicLinkKey,
        ]) else { return false }
        return values.isRegularFile == true && values.isSymbolicLink != true
    }
    func isExecutable(at url: URL) -> Bool {
        FileManager.default.isExecutableFile(atPath: url.path)
    }
    func contentsOfDirectory(at url: URL) -> [URL] {
        (try? FileManager.default.contentsOfDirectory(
            at: url, includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles])) ?? []
    }
    func open(_ url: URL) { NSWorkspace.shared.open(url) }
    func now() -> Date { Date() }
    func schedule(every interval: TimeInterval, _ action: @escaping @MainActor () -> Void)
        -> PollHandle {
        let timer = Timer(timeInterval: interval, repeats: true) { _ in
            Task { @MainActor in action() }
        }
        RunLoop.main.add(timer, forMode: .common)
        return NativePollHandle(timer)
    }
    func schedule(after interval: TimeInterval, _ action: @escaping @MainActor () -> Void)
        -> PollHandle {
        let timer = Timer(timeInterval: interval, repeats: false) { _ in
            Task { @MainActor in action() }
        }
        RunLoop.main.add(timer, forMode: .common)
        return NativePollHandle(timer)
    }
}

// MARK: Runtime installer

private final class DescriptorRuntimeLock: RuntimeLock, @unchecked Sendable {
    let descriptor: Int32
    private let guardLock = NSLock()
    private var isOpen = true

    init(descriptor: Int32) { self.descriptor = descriptor }
    deinit { release() }

    /// Closes and never unlocks: unlocking would also end the hold of a child that
    /// inherited the descriptor and is still writing.
    func release() {
        guardLock.lock()
        defer { guardLock.unlock() }
        guard isOpen else { return }
        isOpen = false
        Darwin.close(descriptor)
    }
}

/// The installer's effects on this Mac. Stateless, so any thread may call it.
struct NativeRuntimeOps: RuntimeInstallerOps {
    private func failure(_ step: String) -> RuntimeError {
        RuntimeError(description: "\(step): \(String(cString: strerror(errno)))")
    }

    func start(_ spec: SessionSpec) throws -> any SttRunningCommand {
        try SessionCommandRunner().start(spec)
    }

    func machine(storageAt url: URL) -> RuntimeMachine {
        var isARM: Int32 = 0
        var size = MemoryLayout<Int32>.size
        // Also 1 in a process that Rosetta runs.
        let known = sysctlbyname("hw.optional.arm64", &isARM, &size, nil, 0) == 0
        return RuntimeMachine(
            isAppleSilicon: known && isARM == 1,
            system: ProcessInfo.processInfo.operatingSystemVersion,
            freeBytes: Self.freeBytes(at: url))
    }

    private static func freeBytes(at url: URL) -> Int64? {
        var place = url
        while !FileManager.default.fileExists(atPath: place.path), place.path != "/" {
            place.deleteLastPathComponent()
        }
        let values = try? place.resourceValues(forKeys: [
            .volumeAvailableCapacityForImportantUsageKey, .volumeAvailableCapacityKey,
        ])
        // The first counts space that macOS can free; some volumes report it as 0.
        if let bytes = values?.volumeAvailableCapacityForImportantUsage, bytes > 0 { return bytes }
        return values?.volumeAvailableCapacity.map(Int64.init)
    }

    func kind(of url: URL) throws -> RuntimeFileKind {
        var metadata = Darwin.stat()
        guard Darwin.lstat(url.path, &metadata) == 0 else {
            if errno == ENOENT || errno == ENOTDIR { return .absent }
            throw failure("Could not read \(url.lastPathComponent)")
        }
        switch metadata.st_mode & S_IFMT {
        case S_IFDIR: return .directory
        case S_IFREG: return .regular
        case S_IFLNK: return .symlink
        default: return .other
        }
    }

    func names(in directory: URL) throws -> [String] {
        try FileManager.default.contentsOfDirectory(atPath: directory.path)
    }

    func readFile(_ url: URL, maxBytes: Int) throws -> Data {
        let step = "Could not read \(url.lastPathComponent)"
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW)
        guard descriptor >= 0 else { throw failure(step) }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        var metadata = Darwin.stat()
        guard Darwin.fstat(descriptor, &metadata) == 0 else { throw failure(step) }
        guard metadata.st_mode & S_IFMT == S_IFREG, metadata.st_size <= off_t(maxBytes) else {
            throw RuntimeError(description: "\(step): not a file of the expected size")
        }
        return try handle.read(upToCount: maxBytes) ?? Data()
    }

    func isNamedByProcess(_ text: String) throws -> Bool {
        let wanted = Data(text.utf8)
        // Some more than there are now, for processes that start meanwhile.
        var pids = [pid_t](repeating: 0, count: Int(max(proc_listallpids(nil, 0), 0)) + 256)
        let count = proc_listallpids(&pids, Int32(pids.count * MemoryLayout<pid_t>.stride))
        guard count > 0 else { throw failure("Could not list the processes") }
        var buffer = [UInt8](repeating: 0, count: Int(ARG_MAX))
        for pid in pids.prefix(Int(count)) where pid > 0 {
            var size = buffer.count
            var name = [CTL_KERN, KERN_PROCARGS2, pid]
            // Fails for another user's process and for one that has just ended.
            guard sysctl(&name, 3, &buffer, &size, nil, 0) == 0 else { continue }
            if Data(buffer.prefix(size)).range(of: wanted) != nil { return true }
        }
        return false
    }

    func linkTarget(of url: URL) throws -> String {
        try FileManager.default.destinationOfSymbolicLink(atPath: url.path)
    }

    func isRunnable(_ url: URL) -> Bool {
        access(url.path, X_OK) == 0
            && getxattr(url.path, "com.apple.quarantine", nil, 0, 0, XATTR_NOFOLLOW) < 0
    }

    func makeDirectory(_ url: URL) throws {
        try FileManager.default.createDirectory(
            at: url, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }

    func makeNewDirectory(_ url: URL) throws -> Bool {
        if Darwin.mkdir(url.path, S_IRWXU) == 0 { return true }
        if errno == EEXIST { return false }
        throw failure("Could not make a folder for the new runtime")
    }

    func writeNewFile(_ data: Data, to url: URL, mode: UInt16) throws {
        let step = "Could not write \(url.lastPathComponent)"
        let descriptor = Darwin.open(
            url.path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, mode)
        guard descriptor >= 0 else { throw failure(step) }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        try handle.write(contentsOf: data)
        // The umask may have taken bits away.
        guard Darwin.fchmod(descriptor, mode) == 0 else { throw failure(step) }
        try handle.close()
    }

    func makeSymlink(at url: URL, to target: String) throws {
        guard Darwin.symlink(target, url.path) == 0 else {
            throw failure("Could not write \(url.lastPathComponent)")
        }
    }

    func rename(_ source: URL, to destination: URL) throws {
        guard Darwin.rename(source.path, destination.path) == 0 else {
            throw failure("Could not write \(destination.lastPathComponent)")
        }
    }

    func remove(_ url: URL) throws { try FileManager.default.removeItem(at: url) }

    func lock(_ url: URL) throws -> (any RuntimeLock)? {
        let step = "Could not lock the runtime folder"
        let descriptor = Darwin.open(
            url.path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw failure(step) }
        let lock = DescriptorRuntimeLock(descriptor: descriptor)
        var opened = Darwin.stat()
        guard Darwin.fstat(descriptor, &opened) == 0 else { throw failure(step) }
        guard opened.st_mode & S_IFMT == S_IFREG, opened.st_uid == Darwin.geteuid() else {
            throw RuntimeError(description: "\(step): .lock is not a file of this user")
        }
        guard flock(descriptor, LOCK_EX | LOCK_NB) == 0 else {
            if errno == EWOULDBLOCK { return nil }
            throw failure(step)
        }
        // A lock on a file that was replaced meanwhile excludes nobody.
        var named = Darwin.stat()
        guard Darwin.lstat(url.path, &named) == 0,
              named.st_dev == opened.st_dev, named.st_ino == opened.st_ino else {
            throw RuntimeError(description: "\(step): .lock was replaced")
        }
        return lock
    }

    func newInstallID() -> String { String(format: "%08x", UInt32.random(in: .min ... .max)) }
}
