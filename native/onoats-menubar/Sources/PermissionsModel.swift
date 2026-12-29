// The permissions step (`PermissionsView.swift`): run the embedded capturer in its
// level-only mode and say, for each side, whether anything was heard. The capturer and not
// the app captures, so the prompts come from the binary that records. Nothing is saved.
//
// macOS never says that system audio was refused: the capture then delivers silence. So
// only this test shows whether it works.
import Combine
import Foundation

/// One `LEVEL <mic> <system>` line of `onoats-capturer --levels`, or nil for any other text.
struct LevelReading: Equatable, Sendable {
    enum Side: Equatable, Sendable {
        case level(Double)
        /// The permission is off. The microphone only.
        case refused
        case failed
    }
    let mic: Side
    let system: Side

    init?(_ line: String) {
        let fields = line.split(separator: " ", omittingEmptySubsequences: false)
        guard fields.count == 3, fields[0] == "LEVEL",
            let mic = Self.side(fields[1], canBeRefused: true),
            let system = Self.side(fields[2], canBeRefused: false)
        else { return nil }
        self.mic = mic
        self.system = system
    }

    private static func side(_ field: Substring, canBeRefused: Bool) -> Side? {
        if field == "failed" { return .failed }
        if field == "refused" { return canBeRefused ? .refused : nil }
        // `Double` alone also takes "nan", "0x1p-2" and " 1".
        guard field.allSatisfy({ $0.isASCII && ($0.isNumber || $0 == ".") }),
            let level = Double(field), (0...1).contains(level)
        else { return nil }
        return .level(level)
    }
}

@MainActor
final class PermissionsModel: ObservableObject {
    nonisolated static let flag = "--levels"
    /// A side is heard when this many readings are above this level. The level is the
    /// by-hand gate's; the pre-tag run on a real microphone sets both.
    nonisolated static let heardLevel = 0.003
    nonisolated static let heardReadings = 3
    /// From the first reading, so the time a prompt is open does not count.
    nonisolated static let testSeconds: TimeInterval = 5
    nonisolated static let microphonePage =
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
    nonisolated static let systemAudioPage =
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"

    enum Phase: Equatable {
        case ask
        /// The capturer runs and has not written a reading: a prompt can be open.
        case waiting
        case testing
        case done
        case failed(String)
    }

    struct Side: Equatable {
        enum Verdict: Equatable { case heard, silent, refused, failed }
        fileprivate(set) var level = 0.0
        fileprivate var loud = 0
        fileprivate var problem: Verdict?
        var verdict: Verdict { problem ?? (loud >= PermissionsModel.heardReadings ? .heard : .silent) }

        fileprivate mutating func add(_ reading: LevelReading.Side) {
            switch reading {
            case .level(let level):
                self.level = level
                // A slow microphone can start after the capturer stopped waiting for it.
                problem = nil
                if level > PermissionsModel.heardLevel { loud += 1 }
            case .refused: problem = .refused
            case .failed: problem = .failed
            }
        }
    }

    struct Host {
        /// As for an install: nil before the first settled poll.
        var isRecorderFree: @MainActor () -> Bool?
        var isInstalling: @MainActor () -> Bool
        var capturerPath: @MainActor () -> String
        var schedule: @MainActor (TimeInterval, @escaping @MainActor () -> Void) -> PollHandle
        /// Heard through the system-audio side, so the test needs no call.
        var playSound: @MainActor () -> Void
    }

    @Published private(set) var phase = Phase.ask
    @Published private(set) var mic = Side()
    @Published private(set) var system = Side()
    /// Tests that ended with a side that was not heard, in a row.
    @Published private(set) var misses = 0

    private let host: Host
    private let runner: @MainActor () -> any SttCommandRunning
    private let admission: AdmissionGate
    private let hop: MainActorHop
    private let waiter: BackgroundRunner

    /// One run of the capturer. Its identity is the token: what belongs to another one is
    /// dropped.
    private final class Session: @unchecked Sendable {
        let cancel = CancelFlag()
        /// Ended by a Skip, a closed window or a recorder, so it has no result.
        var isDropped = false
    }
    /// Lets a background closure hold the model without keeping it alive.
    private final class Weak: @unchecked Sendable {
        weak var value: PermissionsModel?
        init(_ value: PermissionsModel) { self.value = value }
    }
    @Published private var session: Session?
    /// Fires before `isRunning` changes, and not for each reading.
    var runningWillChange: AnyPublisher<Void, Never> { $session.dropFirst().map { _ in }.eraseToAnyPublisher() }
    private var timer: PollHandle?

    init(
        host: Host, admission: AdmissionGate,
        runner: @escaping @MainActor () -> any SttCommandRunning = { SessionCommandRunner() },
        hop: MainActorHop = .mainQueue, waiter: BackgroundRunner = .ownThread
    ) {
        self.host = host
        self.admission = admission
        self.runner = runner
        self.hop = hop
        self.waiter = waiter
    }

    /// Until the capturer is gone. Start is refused meanwhile.
    var isRunning: Bool { session != nil }

    var refusal: String? {
        if host.isInstalling() { return StartRefusal.installing.message }
        return host.isRecorderFree() == true
            ? nil : "Stop the recording first. The test cannot run beside one."
    }

    var passed: Bool { phase == .done && mic.verdict == .heard && system.verdict == .heard }

    func start() {
        guard session == nil, refusal == nil else { return }
        guard let generation = admission.openGeneration else {
            phase = .failed(SttCommands.spawnFailure(SttAppQuitting()))
            return
        }
        let session = Session()
        self.session = session
        (mic, system, phase) = (Side(), Side(), .waiting)
        let hop = hop
        let model = Weak(self)
        let spec = SessionSpec(
            executable: URL(fileURLWithPath: host.capturerPath()), arguments: [Self.flag],
            environment: [
                "HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
            ],
            workingDirectory: URL(fileURLWithPath: NSHomeDirectory()),
            output: .lines { line in
                guard let reading = LevelReading(line) else { return }
                hop.submit { model.value?.note(reading, session) }
            })
        let (runner, admission) = (runner(), admission)
        waiter.submit {
            let result = AdmittedCommand.run(
                spec, runner: runner, admission: admission, generation: generation, timeout: nil,
                onStart: { session.cancel.attach($0) })
            hop.submit { model.value?.ended(result, session) }
        }
    }

    /// Skip, or a closed window: end the capturer and forget the run.
    func stop() {
        guard let session, !session.isDropped else { return }
        session.isDropped = true
        phase = .ask
        finish(session)
    }

    /// A recorder started elsewhere takes over. The poll says so too, because there are no
    /// readings while a prompt is open and the microphone is already listening.
    func noteRecorder() {
        if session != nil, host.isRecorderFree() == false { stop() }
    }

    /// The step is opened again: a pass from before says nothing about now. A side that was
    /// not heard keeps its advice, which comes with "Test again".
    func askAfterPass() {
        if session == nil, passed { phase = .ask }
    }

    private func note(_ reading: LevelReading, _ session: Session) {
        guard self.session === session, !session.isDropped else { return }
        noteRecorder()
        guard !session.isDropped else { return }
        if phase == .waiting {
            phase = .testing
            host.playSound()
            timer = host.schedule(Self.testSeconds) { [weak self] in self?.finish(session) }
        }
        mic.add(reading.mic)
        system.add(reading.system)
    }

    private func finish(_ session: Session) {
        guard self.session === session else { return }
        timer?.cancel()
        timer = nil
        session.cancel.cancel()
    }

    private func ended(_ result: Result<SessionResult, Error>, _ session: Session) {
        guard self.session === session else { return }
        timer?.cancel()
        (timer, self.session) = (nil, nil)
        if session.isDropped { return }
        switch (phase, result) {
        case (_, .failure(let error)):
            phase = .failed(error is SttAppQuitting
                ? SttCommands.spawnFailure(error) : "The test could not start: \(error)")
        case (.testing, _):
            // Readings count also when the capturer ended before the time was over.
            phase = .done
            misses = passed ? 0 : misses + 1
        default:
            phase = .failed("The test ended before it could listen. Try again, and answer the question if macOS shows one.")
        }
    }
}
