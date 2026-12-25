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
//     or /dev/null, and standard output and error on one pipe that is drained
//     all the time, so a chatty child can never block on a full pipe;
//   - an output tail bounded to `maxOutputBytes`: only the last bytes are kept.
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
    var maxOutputBytes: Int = 4096
}

struct SessionResult: Sendable, Equatable {
    /// The exit code, or 128 + the signal that ended the child.
    var status: Int32
    /// The last `maxOutputBytes` of standard output and error together.
    var outputTail: Data
    /// More output was written than `outputTail` holds.
    var outputTruncated: Bool
    var wasSignaled: Bool
    var timedOut: Bool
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

    fileprivate init(pid: pid_t, output: BoundedOutputPump) {
        self.pid = pid
        self.output = output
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
        let tail = output.finish()
        let final = SessionResult(
            status: code, outputTail: tail.data, outputTruncated: tail.truncated,
            wasSignaled: signaled, timedOut: didTimeOut)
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

    /// Signal each child's group, wait up to `grace` for the leaders, kill the
    /// groups of those still running and reap them all. Blocking: call it off
    /// the main actor. Returns once the registry is empty.
    func terminateAll(grace: TimeInterval) {
        let snapshot: [SessionChild] = {
            lock.lock()
            defer { lock.unlock() }
            return Array(children.values)
        }()
        let group = DispatchGroup()
        for child in snapshot {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                child.terminate(grace: grace)
                group.leave()
            }
        }
        group.wait()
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
        var nullInput: Int32 = -1
        func closeAll() {
            for fd in [stdinPipe[0], stdinPipe[1], outputPipe[0], outputPipe[1], nullInput]
            where fd >= 0 { Darwin.close(fd) }
        }
        guard pipe(&outputPipe) == 0 else { throw SessionSpawnError.failed("pipe", errno) }
        // Both ends close-on-exec in the parent: only the dup2 copies reach the child.
        for fd in outputPipe { _ = fcntl(fd, F_SETFD, FD_CLOEXEC) }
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
        posix_spawn_file_actions_adddup2(&actions, outputPipe[1], 1)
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
        guard rc == 0 else {
            closeAll()
            throw SessionSpawnError.failed("spawn", rc)
        }

        let pump = BoundedOutputPump(descriptor: outputPipe[0], maxBytes: max(1, spec.maxOutputBytes))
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
        let child = SessionChild(pid: pid, output: pump)
        SessionRegistry.shared.add(child)
        pump.start()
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

/// Drains one pipe on its own thread and keeps only the last `maxBytes`.
final class BoundedOutputPump: @unchecked Sendable {
    private let descriptor: Int32
    private let maxBytes: Int
    private let lock = NSLock()
    private var tail = Data()
    private var total = 0
    private let finished = DispatchSemaphore(value: 0)
    private var thread: Thread?

    init(descriptor: Int32, maxBytes: Int) {
        self.descriptor = descriptor
        self.maxBytes = maxBytes
    }

    func start() {
        let thread = Thread { [self] in
            var chunk = [UInt8](repeating: 0, count: 16 * 1024)
            while true {
                let n = Darwin.read(descriptor, &chunk, chunk.count)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { break }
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

    /// Wait for the end of the stream, at most a bound after the leader exited:
    /// a helper in the group may still hold the pipe, so the wait is limited
    /// and what has been read so far is returned.
    func finish() -> (data: Data, truncated: Bool) {
        _ = finished.wait(timeout: .now() + 2)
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
