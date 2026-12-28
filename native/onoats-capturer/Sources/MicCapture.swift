// Mic ("me") branch: direct HAL IOProc on the default input device →
// resample → 20 ms frames.
//
// Deliberately NOT AVAudioEngine: on this machine AVAudioEngine's inputNode
// reports running=true yet delivers ZERO tap callbacks from a Focusrite
// Scarlett Solo (verified with --selftest-mic: engine callbacks=0 while a raw
// HAL IOProc on the same device streams fine). PortAudio — the Milestone A
// path that works daily — also uses raw HAL. So the mic branch uses the same
// copy-only IOProc + worker-thread pattern as SystemCapture.
//
// Device-change survival (contract MUST): a listener on
// kAudioHardwarePropertyDefaultInputDevice rebinds the IOProc to the new
// default device (AirPods disconnect etc.) and keeps streaming to the same
// socket. The chunker's silence pacer covers the rebind gap so the timeline
// stays continuous.

import AVFoundation
import CoreAudio
import Foundation

func requestMicGrantBlocking() -> Bool {
    let pre = AVCaptureDevice.authorizationStatus(for: .audio)
    if pre == .authorized { return true }
    if pre == .denied || pre == .restricted { return false }
    let sem = DispatchSemaphore(value: 0)
    var granted = false
    AVCaptureDevice.requestAccess(for: .audio) { ok in
        granted = ok
        sem.signal()
    }
    sem.wait()
    return granted
}

func defaultInputDeviceID() -> AudioObjectID {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var deviceID = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    let err = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &deviceID)
    return err == noErr ? deviceID : AudioObjectID(kAudioObjectUnknown)
}

/// id + name + UID of the system default INPUT device, or nil when none.
func defaultInputDeviceIdentity() -> (id: AudioObjectID, name: String, uid: String)? {
    let deviceID = defaultInputDeviceID()
    guard deviceID != kAudioObjectUnknown else { return nil }
    return deviceIdentity(deviceID)
}

/// id + name + UID of one device. Each string is a round trip to coreaudiod,
/// so a caller that needs both the log text and the status-file text reads
/// this once and formats twice (see `inputDeviceDescription`).
func deviceIdentity(_ deviceID: AudioObjectID) -> (id: AudioObjectID, name: String, uid: String) {
    func stringProp(_ selector: AudioObjectPropertySelector) -> String {
        var propAddr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var cfStr: CFString?
        var strSize = UInt32(MemoryLayout<CFString?>.size)
        let err = withUnsafeMutablePointer(to: &cfStr) {
            AudioObjectGetPropertyData(deviceID, &propAddr, 0, nil, &strSize, $0)
        }
        guard err == noErr, let s = cfStr else { return "?" }
        return s as String
    }
    return (deviceID, stringProp(kAudioObjectPropertyName), stringProp(kAudioDevicePropertyDeviceUID))
}

/// Name + UID of the system default INPUT device — logged at mic start so a
/// wrong default (e.g. a leftover virtual loopback device) is diagnosable at
/// a glance.
func defaultInputDeviceDescription() -> String {
    guard let dev = defaultInputDeviceIdentity() else { return "<no default input device>" }
    return inputDeviceDescription(dev)
}

func inputDeviceDescription(_ dev: (id: AudioObjectID, name: String, uid: String)) -> String {
    "\"\(dev.name)\" (uid=\(dev.uid), id=\(dev.id))"
}

/// Status-file field shape for the device event: `<name> (uid=<uid>)` —
/// the flat string the supervisor stores verbatim in `mic_device`
/// (status schema v2; release-plan Phase 5).
func inputDeviceFieldDescription(_ dev: (id: AudioObjectID, name: String, uid: String)) -> String {
    "\(dev.name) (uid=\(dev.uid))"
}

/// Times the steps of `MicCapture.bind()` so a HAL stall is attributable.
///
/// `bind()` can block for 40+ s inside a CoreAudio call (observed 2026-09-25:
/// default input = built-in mic, no `capturing from` line until the default
/// input changed), and the capturer's log carried no timestamps then (it does
/// now, see `clockStamp`), so the stall was visible only as a long run of
/// `pacing silence`. This logs (a) any step slower than `slowStepSec` when it
/// finishes, and (b) a WARNING naming the step still in flight once
/// `stallWarnSec` passes, which is the only signal when a call never returns.
/// Diagnostic only: it never changes bind behaviour.
private final class BindWatch {
    static let slowStepSec = 0.05
    static let stallWarnSec = 5.0

    private let lock = NSLock()
    private let begin = MonotonicClock.nowNanos()
    private var stepStart = MonotonicClock.nowNanos()
    private var current = "start"
    private var finished = false

    init() {
        DispatchQueue.global().asyncAfter(deadline: .now() + Self.stallWarnSec) { [self] in
            lock.lock()
            defer { lock.unlock() }
            if !finished {
                logLine(
                    "WARNING mic: bind still blocked in '\(current)' after "
                        + "\(Int(Self.stallWarnSec))s")
            }
        }
    }

    /// Close the previous step (logging it if slow) and open `name`.
    func step(_ name: String) {
        lock.lock()
        defer { lock.unlock() }
        closeStep()
        current = name
    }

    /// Idempotent; returns total seconds spent in bind().
    @discardableResult
    func finish() -> Double {
        lock.lock()
        defer { lock.unlock() }
        if !finished {
            closeStep()
            finished = true
        }
        return Self.seconds(since: begin)
    }

    private func closeStep() {
        let sec = Self.seconds(since: stepStart)
        if sec >= Self.slowStepSec {
            // Two decimals: slowStepSec is 50 ms, which "%.1f" would print as 0.0/0.1.
            logLine("mic: bind step '\(current)' took \(String(format: "%.2f", sec))s")
        }
        stepStart = MonotonicClock.nowNanos()
    }

    private static func seconds(since start: UInt64) -> Double {
        Double(MonotonicClock.nowNanos() - start) / 1e9
    }
}

/// Cross-thread result of the first bind attempt (see MicCapture.start()).
private final class InitialBindOutcome {
    private let lock = NSLock()
    private var finishedError: Error?
    private var finishedBound = true
    private var timedOut = false

    var error: Error? {
        lock.lock()
        defer { lock.unlock() }
        return finishedError
    }

    /// False when the bind returned without committing (discarded as stale).
    var bound: Bool {
        lock.lock()
        defer { lock.unlock() }
        return finishedBound
    }

    func markTimedOut() {
        lock.lock()
        timedOut = true
        lock.unlock()
    }

    /// Records the result. A failure that lands after start() already gave up
    /// waiting can no longer fail the capturer, so it is logged instead.
    func finish(error: Error?, bound: Bool = true) {
        lock.lock()
        finishedError = error
        finishedBound = bound
        let late = timedOut
        lock.unlock()
        if late, let error {
            logLine("mic: first bind failed after start() stopped waiting (\(error))")
        }
    }
}

final class MicCapture {
    private var deviceID = AudioObjectID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private let chunker: FrameChunker
    private let rebindQueue = DispatchQueue(label: "onoats.mic.rebind")
    private let announceQueue = DispatchQueue(label: "onoats.mic.announce")
    private var running = false
    private var listenerInstalled = false
    private var retryTimer: DispatchSourceTimer?

    // bind() can now run on several threads at once (the initial attempt, a
    // device-change rebind, stall retries), so committing/clearing the bound
    // IOProc goes through bindLock, and a bind that finishes after another one
    // already committed (or after stop()) discards itself instead of leaving a
    // second IOProc feeding duplicate chunks.
    private let bindLock = NSLock()
    private var bindClosed = false
    // Bumped on every commit and every unbind (bindLock). The off-path device
    // announcement carries the generation of its commit and checks it before
    // and after the identity read; announcements run serially, so one can never
    // report an older device after a newer bind's. The first check skips the
    // reads for a bind already superseded or unbound; an unbind landing during
    // the reads can still let them hit a removed device ("?"), but the second
    // check then drops that announcement. Both checks also drop on bindClosed:
    // stop() closes before its final unbind bumps the generation.
    private var bindGeneration: UInt64 = 0
    // Default-input change notifications seen (bindLock). A bind compares the
    // count at its device lookup with the count at commit (under the commit
    // lock) and yields to the rebind a changed count implies, so no bind needs
    // a second round trip to coreaudiod while a listener is installed.
    private var defaultChangeCount: UInt64 = 0
    // Binds running or queued to run, token -> start time (bindLock).
    // retryStalledBind uses it so a merely slow bind is not duplicated. rebind() calls
    // bind() untracked: that is safe only because rebind and the retry tick
    // share the serial rebindQueue, so a tick never runs while a rebind's bind
    // is in flight. Moving either off rebindQueue requires rebind() to register
    // a token.
    private var inFlightBinds: [UInt64: UInt64] = [:]
    private var nextBindToken: UInt64 = 0
    private var loggedRetryHold = false  // rebindQueue only

    /// How long start() waits for the first bind before carrying on without it.
    /// AudioDeviceStart has been seen blocked >60 s in coreaudiod's IO-thread
    /// start (2026-09-25); start() must not wedge the whole capturer on it.
    private static let startTimeoutSec = 5.0
    private static let stallRetryIntervalSec = 10.0
    private static let maxStallRetries = 3
    /// A bind older than this counts as stuck and may be duplicated by a retry;
    /// a younger one is only slow. Under a contended coreaudiod (2026-12: 36-40 s
    /// Starts; the binds that finished took 3-12 s) a second concurrent bind
    /// sends its own requests into the same lock and finishes later than the
    /// first. Genuine stalls (40-60 s, 2026-09-25) still get a retry at 15 s.
    /// Because this exceeds stallRetryIntervalSec, a retry bind still in flight
    /// at the next tick is the youngest and that tick is held: retries land at about
    /// 15, 35 and 55 s, and the "still not bound" ERROR at about 75 s, all
    /// counted from the first bind's start (after the first CoreAudio call
    /// returned), not from Start.
    private static let stuckBindSec = 12.0
    /// Hard cap on how long start() holds the system-audio start for the first
    /// CoreAudio call (HAL client initialisation). Seen 10-27 s under load.
    private static let halInitCapSec = 60.0

    // IOProc → worker handoff (same realtime constraint as SystemCapture:
    // the IO callback only memcpys; the worker resamples/chunks).
    //
    // Each chunk carries the format + resampler of the device GENERATION it was
    // captured under (both captured by that generation's IOProc closure). A
    // rebind swaps devices on rebindQueue while the worker may still be
    // draining old-device chunks — decoding those with the new device's
    // format/converter would corrupt them, so the worker must never read a
    // shared "current format"; it uses what travelled with the chunk.
    private let lock = NSCondition()
    private var queue:
        [(
            bytes: Data, frames: AVAudioFrameCount, endNs: UInt64,
            format: AVAudioFormat, resampler: Resampler16k
        )] = []
    private var workerClosed = false
    private var worker: Thread?
    private var droppedChunks: UInt64 = 0
    private let maxQueuedChunks = 128

    private lazy var deviceListener: AudioObjectPropertyListenerBlock = {
        [weak self] _, _ in
        guard let self else { return }
        self.bindLock.lock()
        self.defaultChangeCount &+= 1
        self.bindLock.unlock()
        self.rebindQueue.async { self.rebind(reason: "default input device changed") }
    }

    init(emit: @escaping (Data, UInt64) -> Void) {
        chunker = FrameChunker(
            label: "mic",
            zeroHint: "if you expect mic audio, check the input device is not "
                + "hardware-muted (gain at zero) and the right device is selected",
            emit: emit)
    }

    /// Whether a device is capturing, waiting for it up to `seconds`. For the level-only
    /// mode; a recording goes on with paced silence instead.
    func waitUntilBound(seconds: Double) -> Bool {
        let deadline = MonotonicClock.nowNanos() + UInt64(seconds * 1e9)
        while true {
            bindLock.lock()
            let bound = ioProcID != nil
            bindLock.unlock()
            if bound { return true }
            if MonotonicClock.nowNanos() >= deadline { return false }
            usleep(50_000)
        }
    }

    func start() throws {
        let workerThread = Thread { [weak self] in self?.runWorker() }
        workerThread.name = "mic-capture-worker"
        worker = workerThread
        workerThread.start()

        // Pacer BEFORE bind (live finding, 2026-06-11 22:26 smoke): the HAL
        // bind/start calls below can block >10 s — observed with the
        // system-audio TCC dialog still pending and a Bluetooth default input
        // (AirPods) activating — and the recorder's read-idle clock is already
        // running by the time start() is called. The system branch survived
        // that exact window only because its pacer was already emitting
        // silence; activating the mic chunker first gives this branch the
        // same protection (paced silence until the device delivers data).
        // Liveness: a bound mic input delivers callbacks continuously (zeros if
        // muted), so 10 s with no real data means the IOProc/device silently
        // stopped. Rebind — but only when a bind is already committed: the
        // never-bound case is retryStalledBind's, and running rebind() there
        // could park rebindQueue inside a stuck AudioDeviceStart.
        chunker.onStale = { [weak self] in
            guard let self else { return }
            self.bindLock.lock()
            let bound = self.ioProcID != nil
            self.bindLock.unlock()
            guard bound else { return }
            self.rebindQueue.async { self.rebind(reason: "no capture data for 10 s") }
        }
        chunker.activate()

        running = true

        // First bind on a fresh thread with a bounded wait. A bind that is still
        // blocked after startTimeoutSec (observed: AudioDeviceStart waiting on
        // coreaudiod for 60+ s on the built-in mic, healed only by an unrelated
        // device change) no longer wedges the main thread: start() returns,
        // the capturer reaches "streaming", and retries run in the background.
        //
        // Two phases, in this order, because the mic must reach AudioDeviceStart
        // BEFORE main.swift creates the system tap (2026-09-26 bisect: tap first
        // stalls the mic start for minutes):
        //  1. The device-change listener install goes in first, on this thread, so
        //     a default input change during a stalled bind can still trigger a
        //     rebind. It is the capturer's first CoreAudio call and pays for the
        //     HAL client's initialisation (a round trip per device; 10-27 s under
        //     load, 2026-12-14). start() waits for it, logging every
        //     startTimeoutSec so the stall is visible, up to halInitCapSec.
        //  2. Only then does the startTimeoutSec bound on the bind itself begin,
        //     exactly as when the install ran on the main thread.
        let outcome = InitialBindOutcome()
        let halReady = DispatchSemaphore(value: 0)
        let done = DispatchSemaphore(value: 0)
        DispatchQueue.global().async { [self] in
            installDeviceListener()
            // In flight BEFORE halReady: registered after it, a pause here lets the
            // 5 s bound expire and the first retry tick see no bind, and start one
            // alongside this bind.
            bindLock.lock()
            let firstToken = registerBindLocked()
            bindLock.unlock()
            halReady.signal()
            runTrackedBind(token: firstToken) {
                do {
                    let bound = try bind()
                    outcome.finish(error: nil, bound: bound)
                } catch {
                    outcome.finish(error: error)
                }
            }
            done.signal()
        }
        let halWaitStart = MonotonicClock.nowNanos()
        while halReady.wait(timeout: .now() + Self.startTimeoutSec) == .timedOut {
            let waited = Double(MonotonicClock.nowNanos() &- halWaitStart) / 1e9
            if waited >= Self.halInitCapSec {
                // Fail loud (the supervisor surfaces the start failure) rather
                // than let the tap start ahead of the mic and leave a silent "me"
                // branch. Checked BEFORE the warning below, which promises a
                // hold that this iteration is not going to make.
                throw CapturerError(
                    "first CoreAudio call (device-change listener install) still "
                        + "pending after \(Int(Self.halInitCapSec))s")
            }
            logLine(
                "WARNING mic: first CoreAudio call (device-change listener install) "
                    + "still pending after \(Int(waited))s; holding the system-audio "
                    + "start so the mic reaches AudioDeviceStart first")
        }
        if done.wait(timeout: .now() + Self.startTimeoutSec) == .timedOut {
            outcome.markTimedOut()
            logLine(
                "WARNING mic: first bind has not finished after "
                    + "\(Int(Self.startTimeoutSec))s; continuing on paced silence "
                    + "and retrying in the background")
            rebindQueue.async { [self] in retryStalledBind(attempt: 1) }
        } else if let error = outcome.error {
            throw error
        } else if !outcome.bound {
            // The first bind was discarded as stale and committed nothing. With
            // a listener installed, the default-change notification that made it
            // stale queues a rebind; without one nothing would ever rebind, and
            // the branch would sit on paced silence for the whole session.
            bindLock.lock()
            let listening = listenerInstalled
            let closed = bindClosed
            bindLock.unlock()
            if !listening && !closed {
                logLine("WARNING mic: first bind was superseded and no device-change listener is installed; retrying")
                rebindQueue.async { [self] in retryStalledBind(attempt: 1) }
            }
        }
    }

    /// Runs on rebindQueue only. While nothing is bound, start another bind on
    /// a FRESH thread (the stuck one keeps its own) every stallRetryIntervalSec,
    /// up to maxStallRetries. Whichever bind commits first wins; the others
    /// discard themselves (see bind()). A device-change rebind cancels this loop
    /// (it clears retryTimer) and takes over; a tick that reschedules replaces a
    /// pending rebind retry the same way (setRetryTimer), so one timer is live.
    private func retryStalledBind(attempt: Int) {
        // One snapshot, one decision: read apart, a young bind could commit and
        // drop its in-flight entry in between, and this tick would start a
        // redundant bind. A retry is registered in the same locked section that
        // decides it, before its block is queued, so the next tick sees it in
        // flight even while that block is still waiting to run.
        enum Tick { case settled, held, exhausted(listening: Bool), retry(token: UInt64) }
        bindLock.lock()
        let tick: Tick
        if ioProcID != nil || bindClosed || !running {
            tick = .settled
        } else if let youngest = inFlightBinds.values.max(),
            Double(MonotonicClock.nowNanos() &- youngest) / 1e9 < Self.stuckBindSec
        {
            // A bind that is slow but not stuck is left to finish: duplicating it
            // adds load to a coreaudiod that is already the bottleneck. Judged by
            // the YOUNGEST in-flight bind, so a retry that has just been started is
            // also left to finish instead of being piled on every tick. Decided
            // BEFORE exhaustion, so the last retry gets the same window as the
            // others: the ERROR lands at about 75 s, not 65 s while that retry is
            // only 10 s old and may still commit.
            tick = .held
        } else if attempt > Self.maxStallRetries {
            tick = .exhausted(listening: listenerInstalled)
        } else {
            tick = .retry(token: registerBindLocked())
        }
        bindLock.unlock()
        switch tick {
        case .settled:
            return
        case .held:
            if !loggedRetryHold {
                loggedRetryHold = true
                logLine(
                    "mic: retry bind held while a bind under "
                        + "\(Int(Self.stuckBindSec))s is still running")
            }
            scheduleStallRetry(attempt: attempt)  // same attempt, re-checked next tick
        case .exhausted(let listening):
            // A bind stuck past stuckBindSec may still commit late, so this is not
            // final. Without a listener nothing else rebinds (the stale-data rebind
            // needs a committed bind).
            let unless =
                listening
                ? "a bind still in flight completes or the default input changes"
                : "a bind still in flight completes (no device-change listener)"
            logLine(
                "ERROR mic: still not bound after \(Self.maxStallRetries) retries; "
                    + "the branch stays on paced silence unless \(unless)")
        case .retry(let retryToken):
            logLine("WARNING mic: not bound yet; retry \(attempt)/\(Self.maxStallRetries)")
            DispatchQueue.global().async { [weak self] in
                do { _ = try self?.runTrackedBind(token: retryToken) { try self?.bind() } } catch {
                    logLine("mic: stall retry failed (\(error))")
                }
            }
            scheduleStallRetry(attempt: attempt + 1)
        }
    }

    /// Runs on rebindQueue only.
    private func scheduleStallRetry(attempt: Int) {
        let timer = DispatchSource.makeTimerSource(queue: rebindQueue)
        timer.schedule(deadline: .now() + Self.stallRetryIntervalSec)
        timer.setEventHandler { [weak self] in self?.retryStalledBind(attempt: attempt) }
        timer.resume()
        setRetryTimer(timer)
    }

    /// Runs on rebindQueue only, like every retryTimer access. The only writer of
    /// retryTimer: it cancels the previous timer before replacing it, and
    /// stop() and rebind() cancel through it too, because a timer overwritten
    /// without cancel would still fire and nothing could cancel it any more.
    private func setRetryTimer(_ timer: DispatchSourceTimer?) {
        retryTimer?.cancel()
        retryTimer = timer
    }

    /// Caller holds bindLock.
    private func registerBindLocked() -> UInt64 {
        nextBindToken &+= 1
        inFlightBinds[nextBindToken] = MonotonicClock.nowNanos()
        return nextBindToken
    }

    /// Runs body as the in-flight bind the caller registered under `token`
    /// (registerBindLocked); the token is removed on every exit.
    private func runTrackedBind<T>(token: UInt64, _ body: () throws -> T) rethrows -> T {
        defer {
            bindLock.lock()
            inFlightBinds[token] = nil
            bindLock.unlock()
        }
        return try body()
    }

    private func installDeviceListener() {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        let err = AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject), &addr, rebindQueue, deviceListener)
        guard err == noErr else {
            logLine("WARNING mic: could not install device-change listener (\(fourCC(err)))")
            return
        }
        bindLock.lock()
        let closed = bindClosed
        if !closed { listenerInstalled = true }
        bindLock.unlock()
        if closed {
            // stop() ran while the install was blocked: nothing will remove it later.
            AudioObjectRemovePropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject), &addr, rebindQueue, deviceListener)
            return
        }
        StartupClock.mark("mic device-change listener installed")
    }

    /// Bind an IOProc to the CURRENT default input device.
    @discardableResult
    private func bind() throws -> Bool {
        let watch = BindWatch()
        defer { watch.finish() }
        // Read the change counter BEFORE the lookup: a change that lands between
        // the lookup and the commit then always shows as a changed count. Reading
        // it after the lookup could miss a change that was notified in between,
        // and the rebind that notification queued would discard itself behind
        // this bind, leaving the mic on the old device.
        bindLock.lock()
        let closed = bindClosed
        let alreadyBound = ioProcID != nil
        let changeAtLookup = defaultChangeCount
        let listening = listenerInstalled
        bindLock.unlock()
        // stop() already ran (e.g. the Start failed while the first CoreAudio call
        // was pending, so this thread only now reaches its bind), or another bind
        // committed after this one was launched (a stall retry queued just before
        // the first bind landed): do not start a second IOProc just to discard it
        // at the commit check. rebind() unbinds first, so it only stops here when a
        // bind committed after that unbind, which the commit check would discard it
        // for anyway.
        if closed || alreadyBound { return false }
        watch.step("default input lookup")
        let device = defaultInputDeviceID()
        guard device != kAudioObjectUnknown else {
            throw CapturerError("no default input device")
        }

        // The device's input-side stream format (what the IOProc will deliver).
        watch.step("stream format")
        var fmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamFormat,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        let fmtErr = AudioObjectGetPropertyData(device, &fmtAddr, 0, nil, &size, &asbd)
        guard fmtErr == noErr else {
            throw CapturerError("get input stream format failed (OSStatus \(fourCC(fmtErr)))")
        }
        guard let format = AVAudioFormat(streamDescription: &asbd) else {
            throw CapturerError("input format not representable as AVAudioFormat")
        }
        // One resampler per bind generation, owned by this generation's IOProc
        // closure and travelling with each chunk it enqueues — never stored on
        // the instance, so a rebind cannot retroactively change how chunks
        // already in the queue are decoded.
        watch.step("resampler init")
        let resampler = try Resampler16k(inputFormat: format)

        let sampleRate = format.sampleRate
        let bytesPerFrame = asbd.mBytesPerFrame
        var newProcID: AudioDeviceIOProcID?
        watch.step("create IOProc")
        let procErr = AudioDeviceCreateIOProcIDWithBlock(&newProcID, device, nil) {
            [weak self] _, inInputData, inInputTime, _, _ in
            guard let self else { return }
            let abl = inInputData.pointee
            guard abl.mNumberBuffers >= 1 else { return }
            let buf = abl.mBuffers
            guard let src = buf.mData, buf.mDataByteSize > 0, bytesPerFrame > 0 else { return }
            let bytes = Data(bytes: src, count: Int(buf.mDataByteSize))
            let frames = AVAudioFrameCount(Int(buf.mDataByteSize) / Int(bytesPerFrame))
            let ts = inInputTime.pointee
            let startNs =
                ts.mFlags.contains(.hostTimeValid)
                ? MonotonicClock.nanos(fromHostTime: ts.mHostTime) : MonotonicClock.nowNanos()
            let endNs = startNs + UInt64(Double(frames) / sampleRate * 1e9)
            self.enqueueChunk(
                bytes: bytes, frames: frames, endNs: endNs,
                format: format, resampler: resampler)
        }
        guard procErr == noErr, let proc = newProcID else {
            throw CapturerError(
                "mic AudioDeviceCreateIOProcIDWithBlock failed (OSStatus \(fourCC(procErr)))")
        }
        watch.step("AudioDeviceStart")
        let startErr = AudioDeviceStart(device, proc)
        guard startErr == noErr else {
            AudioDeviceDestroyIOProcID(device, proc)
            throw CapturerError("mic AudioDeviceStart failed (OSStatus \(fourCC(startErr)))")
        }
        // Commit only if nothing else has bound (or stop() ran) meanwhile and the
        // default input is still the device we bound; otherwise this is a late
        // straggler and must tear its own IOProc down.
        // Without a listener (not installed yet, or the install failed) nothing
        // reports a change, so ask coreaudiod.
        let defaultMoved = !listening && defaultInputDeviceID() != device
        bindLock.lock()
        // The counter is compared under the commit lock, not before it: every
        // notification counted since the lookup has queued a rebind, which may
        // already have unbound; its bind would then find this commit's ioProcID
        // and discard itself, leaving capture on the old device. Yielding here
        // lets it bind the new default. The count only moves while a listener is
        // installed, so this also covers one installed after the snapshot above.
        let stale =
            bindClosed || ioProcID != nil || defaultMoved
            || defaultChangeCount != changeAtLookup
        var announceGeneration: UInt64 = 0
        if !stale {
            deviceID = device
            ioProcID = proc
            bindGeneration &+= 1
            announceGeneration = bindGeneration
        }
        bindLock.unlock()
        if stale {
            AudioDeviceStop(device, proc)
            AudioDeviceDestroyIOProcID(device, proc)
            logLine("mic: discarded a superseded bind after \(String(format: "%.1f", watch.finish()))s")
            return false
        }
        // The identity read (name + UID, a coreaudiod round trip each) runs on
        // announceQueue, NOT here: this bind is already committed and capturing,
        // and start() waits (up to startTimeoutSec) on bind() before it lets the
        // system tap start, so a slow coreaudiod must not hold either. Submission
        // happens outside bindLock, so two commits' announcements can reach the
        // queue out of commit order; the generation checks drop any announcement
        // whose bind was superseded or unbound by the time it runs or emits (the
        // later bind announces itself), and the first also skips the identity
        // round trips.
        let bindSec = watch.finish()
        let sampleRateHz = Int(format.sampleRate)
        let channels = format.channelCount
        announceQueue.async { [weak self] in
            guard let self else { return }
            self.bindLock.lock()
            let current = self.bindGeneration == announceGeneration && !self.bindClosed
            self.bindLock.unlock()
            guard current else { return }
            let identity = deviceIdentity(device)
            // Again: a rebind or stop() can land while the reads block.
            self.bindLock.lock()
            let stillCurrent = self.bindGeneration == announceGeneration && !self.bindClosed
            self.bindLock.unlock()
            guard stillCurrent else { return }
            logLine(
                "mic: capturing from \(inputDeviceDescription(identity)) at "
                    + "\(sampleRateHz) Hz / \(channels) ch "
                    + "(bind \(String(format: "%.2f", bindSec))s)")
            // Emitted for every bind still current here (initial + rebind) so a
            // mid-session default-input change updates the status file's mic_device.
            emitEvent("device", "branch=mic hint=\(inputDeviceFieldDescription(identity))")
        }
        return true
    }

    private func unbind() {
        bindLock.lock()
        let device = deviceID
        let proc = ioProcID
        deviceID = AudioObjectID(kAudioObjectUnknown)
        ioProcID = nil
        bindGeneration &+= 1
        bindLock.unlock()
        if device != kAudioObjectUnknown, let proc {
            AudioDeviceStop(device, proc)
            AudioDeviceDestroyIOProcID(device, proc)
        }
    }

    /// Runs on rebindQueue only. MUST NOT exit on a recoverable device change —
    /// on failure (e.g. no input device for a moment) retry in 2 s; the silence
    /// pacer keeps the branch alive meanwhile.
    private func rebind(reason: String) {
        guard running else { return }
        setRetryTimer(nil)
        unbind()
        do {
            if try bind() { logLine("mic: rebound after \(reason)") }
        } catch {
            logLine("mic: rebind after \(reason) failed (\(error)); retrying in 2s")
            let timer = DispatchSource.makeTimerSource(queue: rebindQueue)
            timer.schedule(deadline: .now() + 2)
            timer.setEventHandler { [weak self] in self?.rebind(reason: "retry") }
            timer.resume()
            setRetryTimer(timer)
        }
    }

    private func enqueueChunk(
        bytes: Data, frames: AVAudioFrameCount, endNs: UInt64,
        format: AVAudioFormat, resampler: Resampler16k
    ) {
        lock.lock()
        defer { lock.unlock() }
        if workerClosed { return }
        if queue.count >= maxQueuedChunks {
            // Count only — NO logging here: this runs on the realtime thread,
            // and string formatting + log IO is exactly the deadline overrun
            // the header warns about. The worker thread reports drops.
            queue.removeFirst()
            droppedChunks += 1
        }
        queue.append((bytes, frames, endNs, format, resampler))
        lock.signal()
    }

    private func runWorker() {
        var loggedDropped: UInt64 = 0
        while true {
            lock.lock()
            while queue.isEmpty && !workerClosed { lock.wait() }
            if workerClosed {
                lock.unlock()
                return
            }
            let item = queue.removeFirst()
            let dropped = droppedChunks
            lock.unlock()

            if dropped > loggedDropped, loggedDropped == 0 || dropped - loggedDropped >= 100 {
                loggedDropped = dropped
                logLine(
                    "WARNING mic: capture queue full; dropping oldest chunks "
                        + "(total dropped \(dropped))")
            }

            guard item.frames > 0,
                let buffer = AVAudioPCMBuffer(pcmFormat: item.format, frameCapacity: item.frames)
            else { continue }
            buffer.frameLength = item.frames
            item.bytes.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
                let dst = buffer.audioBufferList.pointee.mBuffers
                if let dstData = dst.mData, let src = raw.baseAddress {
                    memcpy(dstData, src, min(Int(dst.mDataByteSize), raw.count))
                }
            }
            guard let out = item.resampler.convert(buffer) else { continue }
            chunker.append(out, endNs: item.endNs)
        }
    }

    func quiesce() {
        chunker.stop()
    }

    func stop() {
        quiesce()
        bindLock.lock()
        bindClosed = true
        let hadListener = listenerInstalled
        listenerInstalled = false
        bindLock.unlock()
        rebindQueue.sync {
            running = false
            setRetryTimer(nil)
        }
        if hadListener {
            var addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain)
            AudioObjectRemovePropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject), &addr, rebindQueue, deviceListener)
        }
        // Serialize the final unbind with any in-flight rebind() — both touch
        // deviceID/ioProcID, and an unbind racing a rebind on another thread
        // could double-destroy the IOProcID or act on a stale device.
        rebindQueue.sync { unbind() }
        lock.lock()
        workerClosed = true
        queue.removeAll()
        lock.signal()
        lock.unlock()
    }
}
