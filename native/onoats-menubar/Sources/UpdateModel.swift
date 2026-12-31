import Combine
import Foundation

/// Sparkle keeps its installer alive independently of the check and notification UI.
@MainActor
final class UpdateModel: ObservableObject {
    enum CycleOutcome {
        case finished
        case rejectedArchive
        case installerDidNotLaunch
        case interrupted
    }

    static let hosts = [
        "github.com",
        "onoats.dev",
        "release-assets.githubusercontent.com",
    ]

    @Published private(set) var offeredVersion: String?
    @Published private(set) var mayInstallOnExit = false
    @Published private(set) var automaticChecks = false
    @Published private(set) var lastCheck: Date?
    @Published private(set) var canCheck = false
    @Published private(set) var isConfigured = false
    @Published private(set) var moveNotice: String?
    @Published private(set) var duplicateNotice: String?

    private var downloading: String?
    private var prepared: Set<String> = []
    private var extracting: (id: String, installerStarted: Bool)?
    private var pendingDiscard: String?
    private var postponed: (id: String, run: @MainActor () -> Void)?
    private var checkAction: (@MainActor () -> Void)?
    private var preferencesAction: (@MainActor (Bool) -> Void)?
    var restartRequested: (@MainActor () -> Void)?

    func configure(
        configured: Bool, moveNotice: String?, duplicateNotice: String?,
        check: @escaping @MainActor () -> Void, setAutomatic: @escaping @MainActor (Bool) -> Void
    ) {
        isConfigured = configured
        self.moveNotice = moveNotice
        self.duplicateNotice = duplicateNotice
        checkAction = check
        preferencesAction = setAutomatic
    }

    func updatePreferences(automatic: Bool, lastCheck: Date?, canCheck: Bool) {
        automaticChecks = automatic
        self.lastCheck = lastCheck
        self.canCheck = canCheck && moveNotice == nil
    }

    func checkForUpdates() {
        if canCheck { checkAction?() }
    }

    func setAutomaticChecks(_ enabled: Bool) {
        if isConfigured, moveNotice == nil { preferencesAction?(enabled) }
    }

    func offer(_ version: String) { offeredVersion = version }

    func beginDownload(_ id: String) {
        downloading = id
        publishGuard()
    }

    func endDownload(_ id: String) {
        if downloading == id { downloading = nil }
        publishGuard()
    }

    func beginExtraction(_ id: String) {
        extracting = (id, false)
        prepared.insert(id)
        endDownload(id)
    }

    func installerStarted(_ id: String) {
        if extracting?.id == id { extracting?.installerStarted = true }
    }

    func resumeInstallation(_ id: String) {
        if extracting?.id == id { extracting = nil }
        prepared.insert(id)
        endDownload(id)
    }

    func confirmDiscard(_ id: String) {
        prepared.remove(id)
        if postponed?.id == id { postponed = nil }
        endDownload(id)
    }

    func cycleFinished() { offeredVersion = nil }

    func requestDiscard(_ id: String) { pendingDiscard = id }

    func finishUpdateCycle(_ outcome: CycleOutcome) {
        switch outcome {
        case .finished:
            if let pendingDiscard { confirmDiscard(pendingDiscard) }
        case .rejectedArchive:
            if let extracting { confirmDiscard(extracting.id) }
        case .installerDidNotLaunch:
            if let extracting, !extracting.installerStarted { confirmDiscard(extracting.id) }
        case .interrupted:
            break
        }
        pendingDiscard = nil
        extracting = nil
    }

    var hasPostponedRelaunch: Bool { postponed != nil }

    func postponeRelaunch(_ id: String, continuation: @escaping @MainActor () -> Void) {
        resumeInstallation(id)
        postponed = (id, continuation)
        restartRequested?()
    }

    func continueRelaunch() {
        let request = postponed
        postponed = nil
        request?.run()
    }

    private func publishGuard() {
        let guarded = downloading != nil || !prepared.isEmpty
        if mayInstallOnExit != guarded { mayInstallOnExit = guarded }
    }
}
