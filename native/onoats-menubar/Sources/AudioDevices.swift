// Device display + mic picker for the menu bar — the same devices the
// capturer will bind (it captures the SYSTEM DEFAULT input; the tap follows
// default output). Shown in the UI because the first A/B parity attempt
// failed from silent wrong-device selection (dev plan ## Findings,
// 2026-06-10).
//
// The picker deliberately sets the macOS DEFAULT INPUT DEVICE (system-wide,
// affects other apps) rather than a private per-app selection: the capturer
// has no device-selection argument — it binds whatever the system default is
// at start — so the global default is the only knob that actually applies on
// the socket path (plan "option 2"; a capturer --mic-uid is the follow-up if
// the global side effect ever bothers in practice).
import AVFoundation
import CoreAudio
import Foundation

struct AudioInputDevice: Identifiable, Equatable, Sendable {
    let id: AudioObjectID
    let name: String
}

/// The app's microphone privacy (TCC) state. macOS gives no prompt-free way to
/// read the system-audio grant (there is no public preflight), so only the
/// microphone is checked here.
enum MicAccess: Equatable, Sendable {
    case granted, denied, restricted, notDetermined
}

/// Everything the menu shows about audio devices, read in one pass.
struct AudioDeviceSnapshot: Equatable, Sendable {
    var micDevice = "—"
    var outputDevice = "—"
    var inputDevices: [AudioInputDevice] = []
    var defaultInputID = AudioObjectID(kAudioObjectUnknown)
    var micAccess = MicAccess.notDetermined
    /// Stamped by `AudioDeviceMonitor` when it publishes: how many picks had been
    /// made by then. A snapshot older than the model's latest pick still
    /// describes the previous default and must not overwrite the pick.
    var pickEpoch = 0
}

enum AudioDevices {
    /// Number of CoreAudio round trips made through this type, so a test can
    /// prove a code path (the 1 s `refresh()` poll) makes none.
    private static let calls = NSLock()
    nonisolated(unsafe) private static var callTotal = 0
    private static func bump() {
        calls.lock()
        callTotal += 1
        calls.unlock()
    }
    static var coreAudioCallCount: Int {
        calls.lock()
        defer { calls.unlock() }
        return callTotal
    }

    /// One blocking read of every CoreAudio value the menu displays. Every
    /// call here is a round trip to coreaudiod and can stall for seconds
    /// (observed 2026-12: 3-8 s), so it must only run off the main thread —
    /// see `AudioDeviceMonitor`.
    static func snapshot() -> AudioDeviceSnapshot {
        let inputID = defaultDeviceID(input: true)
        let outputID = defaultDeviceID(input: false)
        return AudioDeviceSnapshot(
            micDevice: deviceName(inputID),
            outputDevice: deviceName(outputID),
            inputDevices: inputDevices(),
            defaultInputID: inputID,
            micAccess: micAccess())
    }

    /// Non-blocking, but read here with the rest so the main actor never asks.
    static func micAccess() -> MicAccess {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return .granted
        case .denied: return .denied
        case .restricted: return .restricted
        case .notDetermined: return .notDetermined
        @unknown default: return .notDetermined
        }
    }

    /// All devices with at least one input channel, sorted by name.
    static func inputDevices() -> [AudioInputDevice] {
        bump()
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var size: UInt32 = 0
        let system = AudioObjectID(kAudioObjectSystemObject)
        guard AudioObjectGetPropertyDataSize(system, &addr, 0, nil, &size) == noErr,
              size > 0
        else { return [] }
        var ids = [AudioObjectID](
            repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
        guard AudioObjectGetPropertyData(system, &addr, 0, nil, &size, &ids) == noErr
        else { return [] }
        return ids.filter(hasInputChannels)
            .map { AudioInputDevice(id: $0, name: deviceName($0)) }
            .sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
    }

    /// Set the macOS default input device (system-wide). Returns false on error.
    @discardableResult
    static func setDefaultInput(_ id: AudioObjectID) -> Bool {
        bump()
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var device = id
        return AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil,
            UInt32(MemoryLayout<AudioObjectID>.size), &device) == noErr
    }

    // ------------------------------------------------------------- internals

    private static func defaultDeviceID(input: Bool) -> AudioObjectID {
        bump()
        var addr = AudioObjectPropertyAddress(
            mSelector: input
                ? kAudioHardwarePropertyDefaultInputDevice
                : kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var deviceID = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        let err = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &deviceID)
        return err == noErr ? deviceID : AudioObjectID(kAudioObjectUnknown)
    }

    private static func hasInputChannels(_ id: AudioObjectID) -> Bool {
        bump()
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr,
              size > 0
        else { return false }
        let raw = UnsafeMutableRawPointer.allocate(
            byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr
        else { return false }
        let abl = UnsafeMutableAudioBufferListPointer(
            raw.assumingMemoryBound(to: AudioBufferList.self))
        return abl.reduce(0) { $0 + Int($1.mNumberChannels) } > 0
    }

    private static func deviceName(_ deviceID: AudioObjectID) -> String {
        guard deviceID != kAudioObjectUnknown else { return "<none>" }
        bump()
        var nameAddr = AudioObjectPropertyAddress(
            mSelector: kAudioObjectPropertyName,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var cfStr: CFString?
        var strSize = UInt32(MemoryLayout<CFString?>.size)
        let err = withUnsafeMutablePointer(to: &cfStr) {
            AudioObjectGetPropertyData(deviceID, &nameAddr, 0, nil, &strSize, $0)
        }
        guard err == noErr, let s = cfStr else { return "<unknown>" }
        return s as String
    }
}

/// How the latest mic pick stands, from what the monitor has seen so far.
enum MicChangeOutcome: Equatable, Sendable {
    /// The latest settled read (no device change overlapped it) after both the
    /// pick's set returned and the latest device change reports the picked
    /// device as the default (or no pick was made).
    case confirmed
    /// The set returned an error and no read since shows the picked device.
    case failed
}

/// The latest pick and its outcome: nil while a later read may still show the
/// pick (`.confirmed` or `.failed` otherwise).
struct MicChangeStatus: Equatable, Sendable {
    let epoch: Int
    let outcome: MicChangeOutcome?
}

/// Keeps an `AudioDeviceSnapshot` current without ever touching CoreAudio on the
/// caller's thread. The menu bar used to read the devices on the main actor
/// every second, so one slow coreaudiod answer froze the menu (and the polling
/// itself added load while the capturer was starting).
///
/// Reads and sets run in order on one serial runner (the pick pin relies on a
/// set running after every earlier read has published) and reads are
/// coalesced: any number of `requestRefresh()` calls while a read is queued
/// produce exactly one read. A refresh is requested at start, when CoreAudio
/// reports a change to the device list or the default input/output, after a
/// default-input change made here, and on a slow fallback timer in case a
/// notification is missed.
final class AudioDeviceMonitor: @unchecked Sendable {
    typealias Reader = @Sendable () -> AudioDeviceSnapshot
    typealias Setter = @Sendable (AudioObjectID) -> Bool

    static let fallbackInterval: TimeInterval = 30

    private static let selectors: [AudioObjectPropertySelector] = [
        kAudioHardwarePropertyDevices,
        kAudioHardwarePropertyDefaultInputDevice,
        kAudioHardwarePropertyDefaultOutputDevice,
        // coreaudiod restarted: everything known about the devices is stale.
        kAudioHardwarePropertyServiceRestarted,
    ]

    /// Must run blocks one at a time in submission order.
    private let runSerially: BackgroundRunner
    private let eventQueue = DispatchQueue(
        label: "net.varunsingh.onoats.audio-events", qos: .utility)
    private let read: Reader
    private let publish: @Sendable (AudioDeviceSnapshot) -> Void
    private let observeSystem: Bool
    private let setDefault: Setter

    private let lock = NSLock()
    private var pending = false
    private var started = false
    private var stopped = false
    /// The latest pick, kept as facts. Its outcome is derived from them each
    /// time it is asked for, so a read that lands after the pick resolved (the
    /// picked device unplugged) still counts.
    private struct PickRecord {
        var epoch = 0
        var target = AudioObjectID(kAudioObjectUnknown)
        /// Kept with the ID: a read may not list the picked device.
        var name = ""
        /// nil until this pick's own set returns. A set returning is not the
        /// change being applied (the HAL may apply it asynchronously).
        var accepted: Bool? = true
        /// The default reported by the latest readable, settled read after the
        /// set returned and after the latest device change. Reads before
        /// either describe a default that may be gone.
        var seen = Seen.nothing
        enum Seen: Equatable {
            case nothing
            /// A device change since the pick took back what reads showed, so
            /// even a rejected set stays unresolved until a settled read.
            case withdrawn
            case shown(AudioObjectID)
        }

        var outcome: MicChangeOutcome? {
            if epoch == 0 { return .confirmed }
            guard let accepted else { return nil }
            switch seen {
            case .shown(target): return .confirmed
            case .withdrawn: return nil
            case .nothing, .shown: return accepted ? nil : .failed
            }
        }
        /// Until its own set returns, reads (a stuck one ahead of the set on
        /// the runner) still describe the old default and would flip the
        /// picker back, so they publish the pick instead.
        var pin: AudioInputDevice? {
            accepted == nil ? AudioInputDevice(id: target, name: name) : nil
        }
    }
    private var record = PickRecord()
    /// Bumped by every CoreAudio device notification. A read one overlapped
    /// may report the default from before the change, so it records nothing
    /// about the pick; the read that notification queued decides instead.
    private var deviceChanges = 0
    private var resolveWaiters: [UUID: @Sendable () -> Void] = [:]
    /// The addresses currently registered with `listenerProc`.
    private var listeners: [AudioObjectPropertyAddress] = []
    /// The client data handed to CoreAudio with every registration (one
    /// `ListenerContext`, created on first use). Touched on `eventQueue` only.
    /// Retained once and never released: CoreAudio may still be running a
    /// callback when a removal returns, and the context is a few bytes.
    private var listenerContext: UnsafeMutableRawPointer?
    private var fallbackTimer: DispatchSourceTimer?

    /// `observeSystem: false` skips the CoreAudio listeners and the fallback
    /// timer (tests drive `requestRefresh()` directly with a fake `read`).
    /// `runSerially` defaults to one `.userInitiated` serial queue.
    init(
        read: @escaping Reader = { AudioDevices.snapshot() },
        observeSystem: Bool = true,
        setDefault: @escaping Setter = { AudioDevices.setDefaultInput($0) },
        runSerially: BackgroundRunner? = nil,
        publish: @escaping @Sendable (AudioDeviceSnapshot) -> Void
    ) {
        self.runSerially = runSerially ?? .serial(label: "net.varunsingh.onoats.audio-read")
        self.read = read
        self.observeSystem = observeSystem
        self.setDefault = setDefault
        self.publish = publish
    }

    func start() {
        lock.lock()
        let first = !started && !stopped
        started = true
        lock.unlock()
        guard first else { return }
        if observeSystem {
            eventQueue.async { [weak self] in self?.installObservers() }
        }
        requestRefresh()
    }

    func stop() {
        lock.lock()
        stopped = true
        resolveWaiters = [:]
        let installed = listeners
        listeners = []
        let timer = fallbackTimer
        fallbackTimer = nil
        lock.unlock()
        timer?.cancel()
        // Held strongly: `stop()` runs from the model's `deinit`, and a removal
        // skipped because the monitor was already gone would leave the
        // registrations in CoreAudio for good.
        eventQueue.async { self.removeListeners(installed) }
    }

    /// Never blocks: flags a read and returns. Safe from any thread.
    func requestRefresh() {
        lock.lock()
        if stopped || pending {
            lock.unlock()
            return
        }
        pending = true
        lock.unlock()
        runSerially.submit { [weak self] in
            guard let self else { return }
            // Cleared BEFORE reading, so an event that lands mid-read schedules
            // exactly one more read.
            self.lock.lock()
            self.pending = false
            let done = self.stopped
            let changesBefore = self.deviceChanges
            self.lock.unlock()
            if done { return }
            var snapshot = self.read()
            // Read the pin AFTER the read: a read already running when the user
            // picks (the stuck one) must still publish the pick, not the old
            // default it started with. The set block runs on this same serial
            // runner, so it drops the pin only after every earlier read published.
            self.lock.lock()
            let pin = self.record.pin
            snapshot.pickEpoch = self.record.epoch
            self.lock.unlock()
            let reportedDefault = snapshot.defaultInputID
            if let pin {
                snapshot.defaultInputID = pin.id
                snapshot.micDevice = pin.name
            }
            self.publish(snapshot)
            let waiters = self.observe(reportedDefault: reportedDefault, changesBefore: changesBefore)
            for waiter in waiters { waiter() }
        }
    }

    /// A CoreAudio device or default-device notification (the listeners; tests
    /// with `observeSystem: false` call it directly). Never blocks. What any
    /// earlier read showed may be gone now (the picked mic unplugged), so the
    /// pick is unresolved again until a read this notification did not
    /// overlap settles; a pick a recording already noted is not waited for
    /// again, so this never holds back a later Start.
    func noteDeviceChange() {
        lock.lock()
        deviceChanges &+= 1
        record.seen = .withdrawn
        lock.unlock()
        requestRefresh()
    }

    /// Records what a read that just published reports. Reads and sets share
    /// the serial runner and a pick resets `accepted` before its set is queued,
    /// so a read that ran before the latest set returned changes nothing.
    private func observe(
        reportedDefault: AudioObjectID, changesBefore: Int
    ) -> [@Sendable () -> Void] {
        lock.lock()
        defer { lock.unlock() }
        if stopped { return [] }
        // An unreadable default proves nothing about the pick, and neither does
        // a read a device change overlapped: it read the default first and the
        // slow device list after, so the default may already be gone.
        if reportedDefault != kAudioObjectUnknown, record.accepted != nil,
           deviceChanges == changesBefore {
            record.seen = .shown(reportedDefault)
        }
        return takeWaitersIfResolved()
    }

    /// Caller holds `lock`.
    private func takeWaitersIfResolved() -> [@Sendable () -> Void] {
        guard record.outcome != nil, !resolveWaiters.isEmpty else { return [] }
        let waiters = Array(resolveWaiters.values)
        resolveWaiters = [:]
        return waiters
    }

    /// Set the system default input off the caller's thread, then refresh.
    /// Returns this pick's epoch; snapshots stamped with a lower one were decided
    /// before the pick (they may already be queued on the main queue). One
    /// caller at a time (the model, on the main actor): the epoch is taken under
    /// the lock but the set is submitted after it, so concurrent callers could
    /// queue an older pick's set last.
    @discardableResult
    func setDefaultInput(_ device: AudioInputDevice) -> Int {
        lock.lock()
        if stopped {
            let epoch = record.epoch
            lock.unlock()
            return epoch
        }
        let epoch = record.epoch + 1
        record = PickRecord(
            epoch: epoch, target: device.id, name: device.name, accepted: nil, seen: .nothing)
        lock.unlock()
        let id = device.id
        runSerially.submit { [weak self] in
            guard let self else { return }
            // A set queued before `stop()` must not change the default after it.
            self.lock.lock()
            let done = self.stopped
            self.lock.unlock()
            if done { return }
            let accepted = self.setDefault(id)
            if !accepted {
                NSLog("onoats: setting the default input device to %u failed; the picker will revert",
                      UInt32(id))
            }
            // Every read that could still describe the old default has already
            // published (pinned) by now. Only the record's own pick takes its set
            // result, which drops the pin: an earlier pick's set (A, B, A) must
            // not while a later set is still queued.
            self.lock.lock()
            var waiters: [@Sendable () -> Void] = []
            if self.record.epoch == epoch, !self.stopped {
                self.record.accepted = accepted
                waiters = self.takeWaitersIfResolved()
            }
            self.lock.unlock()
            for waiter in waiters { waiter() }
            // Always queued behind this block, so it observes the set's effect.
            self.requestRefresh()
        }
        return epoch
    }

    /// The latest pick and its outcome as of now. Never blocks on CoreAudio.
    var micChange: MicChangeStatus {
        lock.lock()
        defer { lock.unlock() }
        return MicChangeStatus(epoch: record.epoch, outcome: record.outcome)
    }

    /// Calls `wake` (on an arbitrary thread) once the latest pick, whichever it
    /// is by then, has an outcome: at once if it already has, returning nil. A
    /// wake is only a prompt; the outcome can change again before the caller
    /// runs, so the caller re-reads `micChange` when it acts. There is no
    /// timeout here (the caller owns its deadline). Returns a key for
    /// `cancelWake`. A stopped monitor never calls a wake: `stop()` drops the
    /// registered ones, and this registers none after it, returning nil.
    @discardableResult
    func whenMicChangeResolves(_ wake: @escaping @Sendable () -> Void) -> UUID? {
        lock.lock()
        if stopped {
            lock.unlock()
            return nil
        }
        if record.outcome != nil {
            lock.unlock()
            wake()
            return nil
        }
        let key = UUID()
        resolveWaiters[key] = wake
        lock.unlock()
        return key
    }

    func cancelWake(_ key: UUID) {
        lock.lock()
        resolveWaiters[key] = nil
        lock.unlock()
    }

    /// Wakes still registered; the harness proves a decided or cancelled Start
    /// leaves none behind.
    var registeredWakeCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return resolveWaiters.count
    }

    /// What CoreAudio hands back to `listenerProc`. A class apart from the monitor
    /// so a callback still running when the monitor goes away reads a live object.
    private final class ListenerContext: @unchecked Sendable {
        weak var monitor: AudioDeviceMonitor?
        init(_ monitor: AudioDeviceMonitor) { self.monitor = monitor }
    }

    /// Registered with `AudioObjectAddPropertyListener` (a C function pointer
    /// plus client data), not the block API: on macOS 27
    /// `AudioObjectRemovePropertyListenerBlock` returns `noErr` and leaves the
    /// block registered (measured against a live HAL, with the block kept as one
    /// object, with and without a queue), so `stop()` and a re-registration
    /// built on it would stack listeners. Removal by (proc, client data) does
    /// stop deliveries. Called on a CoreAudio thread; everything it reaches is
    /// non-blocking.
    private static let listenerProc: AudioObjectPropertyListenerProc = {
        _, count, addresses, clientData in
        guard let clientData,
              let monitor = Unmanaged<ListenerContext>.fromOpaque(clientData)
                .takeUnretainedValue().monitor
        else { return noErr }
        var restarted = false
        for index in 0..<Int(count)
        where addresses[index].mSelector == kAudioHardwarePropertyServiceRestarted {
            restarted = true
        }
        if restarted { monitor.serviceRestarted() } else { monitor.noteDeviceChange() }
        return noErr
    }

    /// Adds one listener per selector. Runs on `eventQueue` only.
    private func installListeners() {
        let system = AudioObjectID(kAudioObjectSystemObject)
        let context: UnsafeMutableRawPointer
        if let existing = listenerContext {
            context = existing
        } else {
            context = Unmanaged.passRetained(ListenerContext(self)).toOpaque()
            listenerContext = context
        }
        for selector in Self.selectors {
            var address = AudioObjectPropertyAddress(
                mSelector: selector,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain)
            guard AudioObjectAddPropertyListener(system, &address, Self.listenerProc, context)
                == noErr
            else { continue }
            lock.lock()
            let late = stopped
            if !late { listeners.append(address) }
            lock.unlock()
            if late { removeListeners([address]) }
        }
    }

    /// Runs on `eventQueue` only.
    private func removeListeners(_ addresses: [AudioObjectPropertyAddress]) {
        guard let context = listenerContext else { return }
        for entry in addresses {
            var address = entry
            AudioObjectRemovePropertyListener(
                AudioObjectID(kAudioObjectSystemObject), &address, Self.listenerProc, context)
        }
    }

    /// `coreaudiod` restarted. CoreAudio documents that a client's added
    /// listeners (this one included) are gone after a restart and "must be
    /// re-established by the client", so besides treating it as a device change
    /// the monitor registers them again. Without that, every later device
    /// notification is lost and only the slow fallback timer refreshes.
    private func serviceRestarted() {
        noteDeviceChange()
        eventQueue.async { [weak self] in self?.reinstallListeners() }
    }

    /// Runs on `eventQueue`, after the restart notification's callback returned.
    private func reinstallListeners() {
        lock.lock()
        let old = listeners
        listeners = []
        let done = stopped
        lock.unlock()
        // Best effort: the restarted HAL may already have dropped them, and one
        // it kept must not be registered twice.
        removeListeners(old)
        guard !done else { return }
        installListeners()
        // A change between the restart and the new registrations went unseen.
        requestRefresh()
    }

    private func installObservers() {
        installListeners()
        // `start()` queued its first read before these listeners existed, so a
        // change in between went unseen; a read queued now (one already queued
        // serves) covers it.
        requestRefresh()
        // Create, store and resume under one lock hold, and only if not
        // stopped: libdispatch traps when an inactive (never-resumed) source
        // is released, so a timer must never exist without being resumed.
        lock.lock()
        defer { lock.unlock() }
        guard !stopped else { return }
        let timer = DispatchSource.makeTimerSource(queue: eventQueue)
        timer.schedule(
            deadline: .now() + Self.fallbackInterval, repeating: Self.fallbackInterval)
        timer.setEventHandler { [weak self] in self?.requestRefresh() }
        fallbackTimer = timer
        timer.resume()
    }
}
