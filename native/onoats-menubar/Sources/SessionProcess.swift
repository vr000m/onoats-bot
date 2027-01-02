// The one `posix_spawn` runner for helper commands the app starts: the Deepgram
// key command, the diarizer download and, later, the runtime installer.
//
// What every child gets, whatever the caller:
//   - its own session (`POSIX_SPAWN_SETSID`), so the child is a process-group
//     leader and `kill(-pid, …)` reaches every helper it starts;
//   - an explicit working directory and environment (nothing is inherited);
//   - only descriptors 0, 1 and 2 plus the ones the caller names in
//     `inheritedDescriptors` (`POSIX_SPAWN_CLOEXEC_DEFAULT` closes the rest, so
//     a socket, the run log or a lock the app holds never leaks into a child);
//   - standard input from the caller's payload (a pipe closed after the write)
//     or /dev/null, and its output on pipes that are drained all the time, so a
//     chatty child can never block on a full pipe;
//   - an output tail bounded to `maxOutputBytes`: only the last bytes are kept.
//     `SessionOutput` says whether the two output streams share one pipe.
//
// The registry holds every child that is still running, so Quit can signal each
// group, wait a bounded time, reap them and stay blocked until they are gone.
// A child that outlives the app (a crash) keeps whatever it inherited, which is
// how the runtime's `.lock` descriptor stays held by an orphan until it exits.
//
// Nothing here runs on the main actor: `wait()` blocks, so call it from a
// background queue. Standard input and the environment may hold a secret (the
// Deepgram key): neither is stored in `SessionResult`, logged or described.
import Darwin
import Foundation

/// Where a child's standard output goes. Standard error always ends in `outputTail`.
enum SessionOutput: Sendable {
    /// Into `outputTail`, in the order it was written with standard error.
    case merged
    /// Into `SessionResult.standardOutput` by itself, so a warning on standard error
    /// cannot break a line that is parsed.
    case separate
    /// Each complete line, without its newline, to the handler as it arrives. It is
    /// called on the reading thread, in order, and never after `wait()` returned. A
    /// last line without a newline is dropped, because a killed child can cut a
    /// value short, and so is a line longer than `maxOutputBytes`.
    case lines(@Sendable (String) -> Void)
}

struct SessionSpec: Sendable {
    var executable: URL
    var arguments: [String] = []
    /// The whole environment of the child; nothing is inherited.
    var environment: [String: String] = [:]
    var workingDirectory: URL
    /// Written to the child's standard input, then the pipe is closed. `nil`
    /// gives the child /dev/null.
    var standardInput: Data? = nil
    /// Descriptors the child keeps beyond 0, 1 and 2, at the same numbers.
    var inheritedDescriptors: [Int32] = []
    /// The bound of each captured stream.
    var maxOutputBytes: Int = 4096
    var output: SessionOutput = .merged
}

struct SessionResult: Sendable, Equatable {
    /// The exit code, or 128 + the signal that ended the child.
    var status: Int32
    /// The last `maxOutputBytes` of standard error, and of standard output too when
    /// the output is `.merged`.
    var outputTail: Data
    /// More output was written than `outputTail` holds.
    var outputTruncated: Bool
    var wasSignaled: Bool
    var timedOut: Bool
    /// The last `maxOutputBytes` of standard output (`.separate` only).
    var standardOutput = Data()
    var standardOutputTruncated = false
}

enum SessionSpawnError: Error, CustomStringConvertible {
    case failed(String, Int32)

    var description: String {
        switch self {
        case .failed(let step, let code):
            return "\(step) failed (errno \(code))"
        }
    }
}

/// A child that is running or has not been reaped yet.
final class SessionChild: @unchecked Sendable {
    let pid: pid_t
    /// Guards the three fields below. Never held across a blocking call.
    private let state = NSLock()
    private var exited = false
    private var result: SessionResult?
    private var timedOut = false
    /// Set by `terminate`: whatever ends the leader, the group is killed before
    /// the reap, so a helper cannot outlive a leader that exited on SIGTERM.
    private var killGroupOnExit = false
    /// Serialises `wait()`: a second caller waits for the first and gets its result.
    private let waitLock = NSLock()
    private let output: BoundedOutputPump
    /// Standard output, when it has a pipe of its own.
    private let standardOutput: BoundedOutputPump?

    fileprivate init(pid: pid_t, output: BoundedOutputPump, standardOutput: BoundedOutputPump?) {
        self.pid = pid
        self.output = output
        self.standardOutput = standardOutput
    }

    /// True until the leader's exit has been seen. The group may still hold
    /// helpers after that; `signalGroup` no longer reaches them, because by then
    /// the group id is no longer ours to signal.
    var isRunning: Bool {
        state.lock()
        defer { state.unlock() }
        return !exited
    }

    /// Signal the child's whole process group. Safe at any time: while the
    /// leader has not been seen to exit its pid is the group id (an exited,
    /// unreaped leader keeps it), and once it has the call does nothing, because
    /// a reaped group id can be given to an unrelated process.
    @discardableResult
    func signalGroup(_ signal: Int32) -> Bool {
        state.lock()
        defer { state.unlock() }
        guard !exited else { return false }
        return kill(-pid, signal) == 0
    }

    func markTimedOut() {
        state.lock()
        timedOut = true
        state.unlock()
    }

    /// Block until the leader exits, then reap it and return its result. A
    /// second call returns the first result.
    func wait() -> SessionResult {
        waitLock.lock()
        defer { waitLock.unlock() }
        state.lock()
        if let result {
            state.unlock()
            return result
        }
        state.unlock()
        // Observe the exit without reaping, so the pid (and with it the group
        // id) stays ours while `exited` is set; only then reap.
        var info = siginfo_t()
        var observed: Int32
        repeat {
            observed = waitid(P_PID, id_t(pid), &info, WEXITED | WNOWAIT)
        } while observed < 0 && errno == EINTR
        state.lock()
        exited = true
        let didTimeOut = timedOut
        // The exited leader is not reaped yet, so its pid still names the group
        // and the signal cannot reach an unrelated process.
        if killGroupOnExit { _ = kill(-pid, SIGKILL) }
        var raw: Int32 = 0
        var reaped: pid_t
        repeat { reaped = waitpid(pid, &raw, 0) } while reaped < 0 && errno == EINTR
        state.unlock()
        let known = observed == 0 && reaped == pid
        let signaled = known && (raw & 0x7f) != 0 && (raw & 0x7f) != 0x7f
        let code: Int32 = !known ? -1 : (signaled ? 128 + (raw & 0x7f) : (raw >> 8) & 0xff)
        // One bound for both streams: a helper in the group may still hold a pipe.
        let drained = DispatchTime.now() + 2
        let tail = output.finish(by: drained)
        let own = standardOutput?.finish(by: drained)
        let final = SessionResult(
            status: code, outputTail: tail.data, outputTruncated: tail.truncated,
            wasSignaled: signaled, timedOut: didTimeOut,
            standardOutput: own?.data ?? Data(), standardOutputTruncated: own?.truncated ?? false)
        state.lock()
        result = final
        state.unlock()
        SessionRegistry.shared.remove(self)
        return final
    }

    /// SIGTERM the group, wait up to `grace` for the leader to go, then
    /// SIGKILL the group. Returns once the leader is reaped.
    @discardableResult
    func terminate(grace: TimeInterval) -> SessionResult {
        state.lock()
        killGroupOnExit = true
        state.unlock()
        signalGroup(SIGTERM)
        let deadline = Date().addingTimeInterval(grace)
        while isRunning, Date() < deadline {
            if leaderHasExited() { break }
            usleep(10_000)
        }
        signalGroup(SIGKILL)
        return wait()
    }

    /// True when the leader has exited (observed, not reaped).
    private func leaderHasExited() -> Bool {
        var info = siginfo_t()
        let rc = waitid(P_PID, id_t(pid), &info, WEXITED | WNOHANG | WNOWAIT)
        return rc == 0 && info.si_pid == pid
    }
}

/// Every child that was started and not yet reaped.
final class SessionRegistry: @unchecked Sendable {
    static let shared = SessionRegistry()

    private let lock = NSLock()
    private var children: [pid_t: SessionChild] = [:]

    var isEmpty: Bool {
        lock.lock()
        defer { lock.unlock() }
        return children.isEmpty
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return children.count
    }

    fileprivate func add(_ child: SessionChild) {
        lock.lock()
        children[child.pid] = child
        lock.unlock()
    }

    fileprivate func remove(_ child: SessionChild) {
        lock.lock()
        children[child.pid] = nil
        lock.unlock()
    }

    func snapshot() -> [SessionChild] {
        lock.lock()
        defer { lock.unlock() }
        return Array(children.values)
    }
}

/// Thrown instead of starting a command once Quit has begun.
struct SttAppQuitting: Error, CustomStringConvertible {
    var description: String { "the app is quitting" }
}

/// The app has no `onoats` to run: no `cliPath` and no runtime of its own.
struct SttNoCommandLine: Error {}

/// Stands before every `SessionProcess` spawn; the app has one (`RecorderModel.
/// spawnAdmission`), so Quit closes them all at once. Atomically stops admitting
/// commands and tracks spawns that are still being registered. A timed-out Quit reopens admission for the next generation.
final class AdmissionGate: @unchecked Sendable {
    private let lock = NSLock()
    private var closed = false
    private var generation = 0
    private var pending = 0

    var hasPendingSpawns: Bool {
        lock.lock()
        defer { lock.unlock() }
        return pending > 0
    }

    var openGeneration: Int? {
        lock.lock()
        defer { lock.unlock() }
        return closed ? nil : generation
    }

    func beginSpawn(_ requestedGeneration: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard !closed, requestedGeneration == generation else { return false }
        pending += 1
        return true
    }

    /// True if Quit began after this spawn was admitted. That child may have
    /// missed Quit's snapshot, even if the gate has since reopened.
    @discardableResult
    func finishSpawn(_ admittedGeneration: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        pending -= 1
        return admittedGeneration != generation
    }

    /// An update must never cancel a spawn admitted for ordinary work.
    func closeIfIdle() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard !closed, pending == 0 else { return false }
        closed = true
        generation += 1
        return true
    }

    func close() {
        lock.lock()
        closed = true
        generation += 1
        lock.unlock()
    }

    func reopen() {
        lock.lock()
        closed = false
        lock.unlock()
    }
}

/// An update holds the same public inode as the terminal recorder. Closing
/// these descriptors releases the locks without deleting the recorder's files.
final class RecorderRestartLocks: @unchecked Sendable {
    private static let activeDirectoryName = ".active"
    private static let lockFileName = "onoats.lock"
    private static let releasedMessage = "The update restart reservation expired. Try quitting again."
    static let unverifiedFolderMessage = "Onoats couldn’t verify the configured recorder folder."
    private static let defaultDirectoryComponents = [".local", "share", "onoats"]
    // On Darwin O_SEARCH includes O_DIRECTORY and needs only search permission.
    private static let directoryFlags = O_SEARCH | O_NOFOLLOW | O_CLOEXEC

    private struct Identity: Equatable {
        let device: dev_t
        let inode: ino_t

        init(_ record: stat) {
            device = record.st_dev
            inode = record.st_ino
        }
    }

    private struct Held {
        let descriptor: Int32
        let directory: URL
        let directoryIdentity: Identity
        let activeIdentity: Identity
        let lockIdentity: Identity
    }

    private let mutex = NSLock()
    private var held: [Held] = []
    private var released = false

    deinit { release() }

    static func defaultDirectory(in home: URL) -> URL {
        defaultDirectoryComponents.reduce(home) { $0.appendingPathComponent($1, isDirectory: true) }
    }

    static func createImplicitDefault(in home: URL) -> Bool {
        var record = stat()
        if lstat(defaultDirectory(in: home).path, &record) == 0 { return true }
        guard errno == ENOENT else { return false }

        // Create only these children of the user's home. A missing destination
        // behind an existing symlink is not an uninitialized directory.
        var parent = open(home.resolvingSymlinksInPath().path, directoryFlags)
        guard parent >= 0 else { return false }
        defer { close(parent) }
        for component in defaultDirectoryComponents {
            if mkdirat(parent, component, 0o755) != 0, errno != EEXIST { return false }
            let child = openat(parent, component, directoryFlags)
            guard child >= 0 else { return false }
            close(parent)
            parent = child
        }
        return true
    }

    private static func node(_ url: URL, kind: mode_t) -> stat? {
        var record = stat()
        guard lstat(url.path, &record) == 0, record.st_mode & S_IFMT == kind else { return nil }
        return record
    }

    private static func directoryIdentity(_ url: URL) -> Identity? {
        node(url, kind: S_IFDIR).map(Identity.init)
    }

    private static func directoryIdentity(_ descriptor: Int32) -> Identity? {
        var record = stat()
        guard fstat(descriptor, &record) == 0, record.st_mode & S_IFMT == S_IFDIR else { return nil }
        return Identity(record)
    }

    private static func safeLock(_ record: stat) -> Bool {
        record.st_mode & S_IFMT == S_IFREG && record.st_uid == geteuid()
            && record.st_mode & (S_IWGRP | S_IWOTH) == 0
    }

    private static func lockIdentity(_ url: URL) -> Identity? {
        guard let record = node(url, kind: S_IFREG), safeLock(record) else { return nil }
        return Identity(record)
    }

    private static func directories(_ paths: [URL]) -> [URL] {
        Set(paths.map {
            URL(fileURLWithPath: $0.resolvingSymlinksInPath().standardizedFileURL.path,
                isDirectory: true)
        }).sorted { $0.path < $1.path }
    }

    private func retainWhileActive(_ entry: Held) -> Bool {
        mutex.withLock {
            guard !released else { return false }
            // A timeout can release the flock while pathname validation is pending.
            held.append(entry)
            return true
        }
    }

    private var isReleased: Bool { mutex.withLock { released } }

    func release() {
        mutex.lock()
        released = true
        let descriptors = held
        held.removeAll()
        mutex.unlock()
        for entry in descriptors { close(entry.descriptor) }
    }

    func acquire(
        _ paths: [URL], refreshPaths: (() -> [URL]?)? = nil, legacyBlocker: (URL) -> String?
    ) -> String? {
        let directoryFlags = Self.directoryFlags
        for directory in Self.directories(paths) {
            guard !isReleased else { return Self.releasedMessage }
            let directoryFD = open(directory.path, directoryFlags)
            guard directoryFD >= 0 else { return "The recorder folder is unavailable." }
            defer { close(directoryFD) }
            guard let identity = Self.directoryIdentity(directoryFD) else {
                return "The recorder folder is unavailable."
            }
            if mkdirat(directoryFD, Self.activeDirectoryName, 0o755) != 0, errno != EEXIST {
                return "The recorder’s lock folder is unavailable."
            }
            let activeFD = openat(directoryFD, Self.activeDirectoryName, directoryFlags)
            guard activeFD >= 0 else { return "The recorder’s lock folder changed." }
            defer { close(activeFD) }
            guard let activeIdentity = Self.directoryIdentity(activeFD) else {
                return "The recorder’s lock folder changed."
            }
            let fd = openat(activeFD, Self.lockFileName,
                            O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0o644)
            guard fd >= 0 else { return "The recorder’s lock file is unavailable." }
            var retainDescriptor = false
            defer { if !retainDescriptor { close(fd) } }
            var record = stat()
            guard fstat(fd, &record) == 0, Self.safeLock(record) else {
                return "The recorder’s lock file is unsafe."
            }
            let entry = Held(
                descriptor: fd, directory: directory, directoryIdentity: identity,
                activeIdentity: activeIdentity, lockIdentity: Identity(record))
            // Even LOCK_NB can wait on the filesystem. Until publication only this
            // worker owns the descriptor, so cancellation never waits on this call.
            guard !isReleased else { return Self.releasedMessage }
            guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
                return "A recorder holds the lock. Let it finish before updating Onoats."
            }
            guard retainWhileActive(entry) else { return Self.releasedMessage }
            retainDescriptor = true
            // Check the public names after flock. A rename can leave an open
            // inode locked while another recorder starts on its replacement.
            guard Self.isCurrent(entry) else {
                return "A recorder folder or lock file changed."
            }
        }
        return revalidate(paths, refreshPaths: refreshPaths, legacyBlocker: legacyBlocker)
    }

    func revalidate(
        _ paths: [URL], refreshPaths: (() -> [URL]?)? = nil, legacyBlocker: (URL) -> String?
    ) -> String? {
        mutex.lock()
        let entries = held
        mutex.unlock()
        guard entries.map(\.directory) == Self.directories(paths) else {
            return "The recorder folders changed. Try quitting again."
        }
        for entry in entries {
            if let blocker = legacyBlocker(entry.directory) { return blocker }
        }
        // The PID probes can outlast configuration changes or an alias being moved.
        let currentPaths: [URL]?
        if let refreshPaths {
            currentPaths = refreshPaths()
        } else {
            currentPaths = paths
        }
        guard let currentPaths else { return Self.unverifiedFolderMessage }
        guard entries.map(\.directory) == Self.directories(currentPaths) else {
            return "The recorder folders changed. Try quitting again."
        }
        // Check every public inode after the last PID probe and alias resolution.
        guard entries.allSatisfy(Self.isCurrent) else {
            return "A recorder folder or lock file changed."
        }
        return mutex.withLock { released ? Self.releasedMessage : nil }
    }

    private static func isCurrent(_ entry: Held) -> Bool {
        let active = entry.directory.appendingPathComponent(activeDirectoryName)
        return directoryIdentity(entry.directory) == entry.directoryIdentity
            && directoryIdentity(active) == entry.activeIdentity
            && lockIdentity(active.appendingPathComponent(lockFileName)) == entry.lockIdentity
    }
}

enum SessionProcess {
    /// Start a child. Throws when it cannot be spawned; nothing is left running.
    static func start(_ spec: SessionSpec) throws -> SessionChild {
        var actions: posix_spawn_file_actions_t? = nil
        guard posix_spawn_file_actions_init(&actions) == 0 else {
            throw SessionSpawnError.failed("file actions", errno)
        }
        defer { posix_spawn_file_actions_destroy(&actions) }
        var attributes: posix_spawnattr_t? = nil
        guard posix_spawnattr_init(&attributes) == 0 else {
            throw SessionSpawnError.failed("spawn attributes", errno)
        }
        defer { posix_spawnattr_destroy(&attributes) }

        // Own session, every other descriptor closed, signals reset.
        var flags = Int32(POSIX_SPAWN_SETSID) | Int32(POSIX_SPAWN_CLOEXEC_DEFAULT)
        flags |= Int32(POSIX_SPAWN_SETSIGDEF) | Int32(POSIX_SPAWN_SETSIGMASK)
        posix_spawnattr_setflags(&attributes, Int16(truncatingIfNeeded: flags))
        var defaultSignals = sigset_t()
        sigfillset(&defaultSignals)
        posix_spawnattr_setsigdefault(&attributes, &defaultSignals)
        var noSignals = sigset_t()
        sigemptyset(&noSignals)
        posix_spawnattr_setsigmask(&attributes, &noSignals)

        let cwd = spec.workingDirectory.path
        // `addchdir` (its replacement) exists only on macOS 26 and later.
        guard posix_spawn_file_actions_addchdir_np(&actions, cwd) == 0 else {
            throw SessionSpawnError.failed("working directory", errno)
        }

        // Descriptors the parent keeps: the pipe ends it reads and writes.
        var stdinPipe: [Int32] = [-1, -1]
        var outputPipe: [Int32] = [-1, -1]
        var standardOutputPipe: [Int32] = [-1, -1]
        var nullInput: Int32 = -1
        func closeAll() {
            for fd in [stdinPipe[0], stdinPipe[1], outputPipe[0], outputPipe[1],
                       standardOutputPipe[0], standardOutputPipe[1], nullInput]
            where fd >= 0 { Darwin.close(fd) }
        }
        guard pipe(&outputPipe) == 0 else { throw SessionSpawnError.failed("pipe", errno) }
        // Both ends close-on-exec in the parent: only the dup2 copies reach the child.
        for fd in outputPipe { _ = fcntl(fd, F_SETFD, FD_CLOEXEC) }
        var lineHandler: (@Sendable (String) -> Void)?
        var separate = false
        switch spec.output {
        case .merged: break
        case .separate: separate = true
        case .lines(let handler):
            separate = true
            lineHandler = handler
        }
        if separate {
            guard pipe(&standardOutputPipe) == 0 else {
                let code = errno
                closeAll()
                throw SessionSpawnError.failed("pipe", code)
            }
            for fd in standardOutputPipe { _ = fcntl(fd, F_SETFD, FD_CLOEXEC) }
        }
        if spec.standardInput != nil {
            guard pipe(&stdinPipe) == 0 else {
                let code = errno
                closeAll()
                throw SessionSpawnError.failed("pipe", code)
            }
            for fd in stdinPipe { _ = fcntl(fd, F_SETFD, FD_CLOEXEC) }
            posix_spawn_file_actions_adddup2(&actions, stdinPipe[0], 0)
        } else {
            nullInput = Darwin.open("/dev/null", O_RDONLY | O_CLOEXEC)
            guard nullInput >= 0 else {
                let code = errno
                closeAll()
                throw SessionSpawnError.failed("/dev/null", code)
            }
            posix_spawn_file_actions_adddup2(&actions, nullInput, 0)
        }
        posix_spawn_file_actions_adddup2(&actions, separate ? standardOutputPipe[1] : outputPipe[1], 1)
        posix_spawn_file_actions_adddup2(&actions, outputPipe[1], 2)
        // A descriptor kept at its own number needs an explicit inherit: dup2 to
        // the same number clears close-on-exec, which CLOEXEC_DEFAULT would set.
        for fd in spec.inheritedDescriptors where fd > 2 {
            posix_spawn_file_actions_addinherit_np(&actions, fd)
        }

        let environment = spec.environment.map { "\($0.key)=\($0.value)" }.sorted()
        let argv = [spec.executable.path] + spec.arguments
        var pid: pid_t = 0
        let rc = withCStringArray(argv) { argvPointers in
            withCStringArray(environment) { envPointers in
                posix_spawn(&pid, spec.executable.path, &actions, &attributes, argvPointers, envPointers)
            }
        }
        // The child owns its ends now.
        if stdinPipe[0] >= 0 { Darwin.close(stdinPipe[0]); stdinPipe[0] = -1 }
        if nullInput >= 0 { Darwin.close(nullInput); nullInput = -1 }
        Darwin.close(outputPipe[1])
        outputPipe[1] = -1
        if standardOutputPipe[1] >= 0 { Darwin.close(standardOutputPipe[1]); standardOutputPipe[1] = -1 }
        guard rc == 0 else {
            closeAll()
            throw SessionSpawnError.failed("spawn", rc)
        }

        let bound = max(1, spec.maxOutputBytes)
        let pump = BoundedOutputPump(descriptor: outputPipe[0], maxBytes: bound)
        let standardOutput = separate
            ? BoundedOutputPump(descriptor: standardOutputPipe[0], maxBytes: bound, onLine: lineHandler)
            : nil
        if let payload = spec.standardInput {
            let fd = stdinPipe[1]
            let thread = Thread {
                // A child that never reads must not hold this thread forever: the
                // pipe closes when the child exits, and the write then fails.
                signal(SIGPIPE, SIG_IGN)
                payload.withUnsafeBytes { raw in
                    var offset = 0
                    while offset < raw.count {
                        let n = Darwin.write(fd, raw.baseAddress! + offset, raw.count - offset)
                        if n < 0 && errno == EINTR { continue }
                        if n <= 0 { break }
                        offset += n
                    }
                }
                Darwin.close(fd)
            }
            thread.name = "session-stdin"
            thread.start()
        }
        let child = SessionChild(pid: pid, output: pump, standardOutput: standardOutput)
        SessionRegistry.shared.add(child)
        pump.start()
        standardOutput?.start()
        return child
    }

    /// Start, wait and return, killing the group when `timeout` passes.
    static func run(_ spec: SessionSpec, timeout: TimeInterval?) throws -> SessionResult {
        let child = try start(spec)
        guard let timeout else { return child.wait() }
        let watchdog = DispatchWorkItem { [weak child] in
            guard let child, child.isRunning else { return }
            child.markTimedOut()
            child.signalGroup(SIGKILL)
        }
        DispatchQueue.global(qos: .userInitiated).asyncAfter(
            deadline: .now() + timeout, execute: watchdog)
        let result = child.wait()
        watchdog.cancel()
        return result
    }
}

/// Drains one pipe on its own thread and keeps only the last `maxBytes`, or hands
/// over each complete line of at most `maxBytes` and keeps nothing.
final class BoundedOutputPump: @unchecked Sendable {
    private let descriptor: Int32
    private let maxBytes: Int
    private let lock = NSLock()
    private var tail = Data()
    private var total = 0
    private let finished = DispatchSemaphore(value: 0)
    private var thread: Thread?
    private let onLine: (@Sendable (String) -> Void)?
    /// Serialises line delivery with `finish`, which ends it. Recursive, so a
    /// handler may call `finish` through `wait()` without a deadlock.
    private let delivery = NSRecursiveLock()
    private var closed = false
    /// The start of a line whose newline has not arrived. Only the thread uses it.
    private var partial = Data()
    private var skippingLine = false

    init(descriptor: Int32, maxBytes: Int, onLine: (@Sendable (String) -> Void)? = nil) {
        self.descriptor = descriptor
        self.maxBytes = maxBytes
        self.onLine = onLine
    }

    private func deliver(_ bytes: ArraySlice<UInt8>) {
        var rest = bytes
        while let end = rest.firstIndex(of: 0x0A) {
            append(rest[rest.startIndex..<end])
            if !skippingLine {
                let line = String(decoding: partial, as: UTF8.self)
                delivery.lock()
                if !closed { onLine?(line) }
                delivery.unlock()
            }
            partial.removeAll(keepingCapacity: true)
            skippingLine = false
            rest = rest[(end + 1)...]
        }
        append(rest)
    }

    private func append(_ bytes: ArraySlice<UInt8>) {
        guard !skippingLine else { return }
        if partial.count + bytes.count > maxBytes {
            skippingLine = true
            partial.removeAll(keepingCapacity: true)
        } else {
            partial.append(contentsOf: bytes)
        }
    }

    func start() {
        let thread = Thread { [self] in
            var chunk = [UInt8](repeating: 0, count: 16 * 1024)
            while true {
                let n = Darwin.read(descriptor, &chunk, chunk.count)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { break }
                if onLine != nil {
                    deliver(chunk[0..<n])
                    continue
                }
                lock.lock()
                total += n
                tail.append(chunk, count: n)
                if tail.count > maxBytes { tail = Data(tail.suffix(maxBytes)) }
                lock.unlock()
            }
            Darwin.close(descriptor)
            finished.signal()
        }
        thread.name = "session-output"
        self.thread = thread
        thread.start()
    }

    /// Wait for the end of the stream, at most until `deadline`: a helper in the
    /// group may still hold the pipe after the leader exited, so the wait is limited
    /// and what has been read so far is returned.
    func finish(by deadline: DispatchTime) -> (data: Data, truncated: Bool) {
        _ = finished.wait(timeout: deadline)
        delivery.lock()
        closed = true
        delivery.unlock()
        lock.lock()
        defer { lock.unlock() }
        return (tail, total > maxBytes)
    }
}

private func withCStringArray<R>(
    _ strings: [String], _ body: (UnsafePointer<UnsafeMutablePointer<CChar>?>) -> R
) -> R {
    var pointers: [UnsafeMutablePointer<CChar>?] = strings.map { strdup($0) }
    pointers.append(nil)
    defer { for pointer in pointers { free(pointer) } }
    return pointers.withUnsafeBufferPointer { body($0.baseAddress!) }
}
