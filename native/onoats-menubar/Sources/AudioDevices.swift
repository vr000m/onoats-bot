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

/// How the latest mic pick ended, as a Start waiting for it reports it.
enum MicChangeOutcome: Equatable, Sendable {
    /// A read after the latest set reports the picked device as the default
    /// (or no pick was waiting to be confirmed).
    case confirmed
    /// The latest set returned an error, or the default moved to a third device
    /// before the pick showed: the pick did not take.
    case failed
    /// The Start's deadline passed first (the model's, never the monitor's).
    case timedOut
}

/// The latest pick and whether it is resolved: `outcome` is nil while the pick
/// may still change the default (`.confirmed` or `.failed` otherwise).
struct MicChangeStatus: Equatable, Sendable {
    let epoch: Int
    let outcome: MicChangeOutcome?
}

/// Keeps an `AudioDeviceSnapshot` current without ever touching CoreAudio on the
/// caller's thread. The menu bar used to read the devices on the main actor
/// every second, so one slow coreaudiod answer froze the menu (and the polling
/// itself added load while the capturer was starting).
///
/// Reads and sets share one serial queue (the pick pin relies on a set running
/// after every earlier read has published) and are coalesced: any number of
/// `requestRefresh()` calls while a read is in flight produce exactly one more
/// read. A refresh is requested at start, when CoreAudio reports a change to
/// the device list or the default input/output, after a default-input change
/// made here, and on a slow fallback timer in case a notification is missed.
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

    private let readQueue = DispatchQueue(
        label: "net.varunsingh.onoats.audio-read", qos: .userInitiated)
    private let eventQueue = DispatchQueue(
        label: "net.varunsingh.onoats.audio-events", qos: .utility)
    private let read: Reader
    private let publish: @Sendable (AudioDeviceSnapshot) -> Void
    private let observeSystem: Bool
    private let setDefault: Setter

    private let lock = NSLock()
    private var pending = false
    // The input the user just picked, until the set has completed and a fresh read
    // has been requested. Reads in between (a stuck one ahead of the set on
    // readQueue) still describe the old default and would flip the picker back.
    // The name is kept with the ID: such a read may not list the picked device.
    private var pinned: AudioInputDevice?
    private var pickEpoch = 0
    private var started = false
    private var stopped = false
    /// The one record of whether the latest pick (`pickEpoch`) is resolved.
    /// A set returning is not the change being applied (the HAL may apply it
    /// asynchronously), so only reads after the latest set move it on.
    private enum Resolution {
        /// The latest pick's set is queued or running.
        case setting
        /// The latest set has returned; no read has run since.
        case awaitingRead(target: AudioObjectID, accepted: Bool)
        /// Accepted, but a read after the set still reported `from`. Stays
        /// unresolved until a read reports `target` (applied late, as the
        /// default-input listener reports it) or a third device (the default
        /// moved elsewhere, so the pick did not take).
        case awaitingVisibility(target: AudioObjectID, from: AudioObjectID)
        case resolved(MicChangeOutcome)
    }
    private var resolution = Resolution.resolved(.confirmed)
    private var resolveWaiters: [UUID: @Sendable () -> Void] = [:]
    private var listeners: [(address: AudioObjectPropertyAddress, block: AudioObjectPropertyListenerBlock)] = []
    private var fallbackTimer: DispatchSourceTimer?

    /// `observeSystem: false` skips the CoreAudio listeners and the fallback
    /// timer (tests drive `requestRefresh()` directly with a fake `read`).
    init(
        read: @escaping Reader = { AudioDevices.snapshot() },
        observeSystem: Bool = true,
        setDefault: @escaping Setter = { AudioDevices.setDefaultInput($0) },
        publish: @escaping @Sendable (AudioDeviceSnapshot) -> Void
    ) {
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
        let installed = listeners
        listeners = []
        let timer = fallbackTimer
        fallbackTimer = nil
        lock.unlock()
        timer?.cancel()
        eventQueue.async { [eventQueue] in
            for entry in installed {
                var address = entry.address
                AudioObjectRemovePropertyListenerBlock(
                    AudioObjectID(kAudioObjectSystemObject), &address, eventQueue, entry.block)
            }
        }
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
        readQueue.async { [weak self] in
            guard let self else { return }
            // Clear BEFORE reading so an event that lands mid-read schedules
            // exactly one more read instead of being swallowed.
            self.lock.lock()
            self.pending = false
            let done = self.stopped
            self.lock.unlock()
            if done { return }
            var snapshot = self.read()
            // Read the pin AFTER the read: a read already running when the user
            // picks (the stuck one) must still publish the pick, not the old
            // default it started with. The set block runs on this same serial
            // queue, so it clears the pin only after every earlier read published.
            self.lock.lock()
            let pinned = self.pinned
            snapshot.pickEpoch = self.pickEpoch
            self.lock.unlock()
            let reportedDefault = snapshot.defaultInputID
            if let pinned {
                snapshot.defaultInputID = pinned.id
                snapshot.micDevice = pinned.name
            }
            self.publish(snapshot)
            for waiter in self.advance(reportedDefault: reportedDefault) { waiter() }
        }
    }

    /// Moves the latest pick on by a read that just published. Reads and sets
    /// share this serial queue, and a pick enters `.setting` before its set is
    /// queued, so a read that ran before the latest set leaves it untouched.
    /// Returns the waiters to wake if the pick is now resolved.
    private func advance(reportedDefault: AudioObjectID) -> [@Sendable () -> Void] {
        lock.lock()
        defer { lock.unlock() }
        // A failed default read proves nothing about the pick.
        guard reportedDefault != kAudioObjectUnknown else { return [] }
        switch resolution {
        case .setting, .resolved:
            return []
        case .awaitingRead(let target, let accepted):
            if !accepted {
                resolution = .resolved(.failed)
            } else if reportedDefault == target {
                resolution = .resolved(.confirmed)
            } else {
                // The picker now shows the real default; a waiting Start keeps
                // waiting for the default-input listener's read.
                resolution = .awaitingVisibility(target: target, from: reportedDefault)
                return []
            }
        case .awaitingVisibility(let target, let from):
            if reportedDefault == target {
                resolution = .resolved(.confirmed)
            } else if reportedDefault != from {
                resolution = .resolved(.failed)
            } else {
                return []
            }
        }
        let waiters = Array(resolveWaiters.values)
        resolveWaiters = [:]
        return waiters
    }

    /// Set the system default input off the caller's thread, then refresh.
    /// Returns this pick's epoch; snapshots stamped with a lower one were decided
    /// before the pick (they may already be queued on the main queue).
    @discardableResult
    func setDefaultInput(_ device: AudioInputDevice) -> Int {
        lock.lock()
        if stopped {
            let epoch = pickEpoch
            lock.unlock()
            return epoch
        }
        pickEpoch += 1
        let epoch = pickEpoch
        pinned = device
        resolution = .setting
        lock.unlock()
        let id = device.id
        readQueue.async { [weak self] in
            guard let self else { return }
            let accepted = self.setDefault(id)
            if !accepted {
                NSLog("onoats: setting the default input device to %u failed; the picker will revert",
                      UInt32(id))
            }
            // Reads run in order on this queue, so every read that could still
            // describe the old default has already published (pinned) by now.
            // Only the latest pick unpins and records its result: an earlier pick
            // (A, B, A) must not drop the pin or resolve while later sets are
            // still queued.
            self.lock.lock()
            if self.pickEpoch == epoch {
                self.pinned = nil
                self.resolution = .awaitingRead(target: id, accepted: accepted)
            }
            self.lock.unlock()
            // Always queued behind this block, so it observes the set's effect.
            self.requestRefresh()
        }
        return epoch
    }

    /// The latest pick and its resolution. Never blocks on CoreAudio.
    var micChange: MicChangeStatus {
        lock.lock()
        defer { lock.unlock() }
        if case .resolved(let outcome) = resolution {
            return MicChangeStatus(epoch: pickEpoch, outcome: outcome)
        }
        return MicChangeStatus(epoch: pickEpoch, outcome: nil)
    }

    /// Calls `wake` (on an arbitrary thread) once the latest pick, whichever it
    /// is by then, is resolved: at once if it already is, returning nil. The
    /// caller re-reads `micChange` to learn which pick and how; there is no
    /// timeout here (the caller owns its deadline). Returns a key for
    /// `cancelWake`.
    @discardableResult
    func whenMicChangeResolves(_ wake: @escaping @Sendable () -> Void) -> UUID? {
        lock.lock()
        if case .resolved = resolution {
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

    private func installObservers() {
        let system = AudioObjectID(kAudioObjectSystemObject)
        for selector in Self.selectors {
            var address = AudioObjectPropertyAddress(
                mSelector: selector,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain)
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.requestRefresh()
            }
            guard AudioObjectAddPropertyListenerBlock(system, &address, eventQueue, block) == noErr
            else { continue }
            lock.lock()
            let late = stopped
            if !late { listeners.append((address, block)) }
            lock.unlock()
            if late {
                AudioObjectRemovePropertyListenerBlock(system, &address, eventQueue, block)
            }
        }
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
