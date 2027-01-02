import AppKit
import Sparkle

@MainActor
// Sparkle invokes the Objective-C user-driver delegate on the main thread.
final class SparkleUpdater: NSObject, SPUUpdaterDelegate, @preconcurrency SPUStandardUserDriverDelegate {
    private let model: UpdateModel
    private var controller: SPUStandardUpdaterController?
    private var observations: [NSKeyValueObservation] = []
    private var downloading: String?

    init(model: UpdateModel, bundle: Bundle = .main) {
        self.model = model
        super.init()
        let location = bundle.bundleURL
        let translocated = location.pathComponents.contains("AppTranslocation")
        let readOnly = (try? location.resourceValues(forKeys: [.volumeIsReadOnlyKey]))?
            .volumeIsReadOnly != false
        let move = translocated || readOnly
            ? "Move Onoats to Applications to enable app updates." : nil
        let feed = bundle.object(forInfoDictionaryKey: "SUFeedURL") as? String
        let key = bundle.object(forInfoDictionaryKey: "SUPublicEDKey") as? String
        let configured = feed.flatMap(URL.init(string:))?.host != nil
            && key.flatMap { Data(base64Encoded: $0) }?.count == 32
        model.configure(
            configured: configured, moveNotice: move,
            duplicateNotice: Self.duplicateNotice(for: bundle),
            check: { [weak self] in self?.controller?.checkForUpdates(nil) },
            setAutomatic: { [weak self] enabled in
                self?.controller?.updater.automaticallyChecksForUpdates = enabled
            })
        guard configured, move == nil else { return }

        let controller = SPUStandardUpdaterController(
            startingUpdater: false, updaterDelegate: self, userDriverDelegate: self)
        self.controller = controller
        controller.updater.sendsSystemProfile = false
        observations = [
            controller.updater.observe(\.automaticallyChecksForUpdates) { [weak self] _, _ in
                DispatchQueue.main.async { self?.publishPreferences() }
            },
            controller.updater.observe(\.lastUpdateCheckDate) { [weak self] _, _ in
                DispatchQueue.main.async { self?.publishPreferences() }
            },
            controller.updater.observe(\.canCheckForUpdates) { [weak self] _, _ in
                DispatchQueue.main.async { self?.publishPreferences() }
            },
        ]
        controller.startUpdater()
        publishPreferences()
    }

    private func publishPreferences() {
        guard let updater = controller?.updater else { return }
        model.updatePreferences(
            automatic: updater.automaticallyChecksForUpdates,
            lastCheck: updater.lastUpdateCheckDate, canCheck: updater.canCheckForUpdates)
    }

    private static func duplicateNotice(for bundle: Bundle) -> String? {
        let system = URL(fileURLWithPath: "/Applications", isDirectory: true)
        let user = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Applications", isDirectory: true)
        let parent = bundle.bundleURL.deletingLastPathComponent().resolvingSymlinksInPath()
        let other: URL
        if parent == system.resolvingSymlinksInPath() { other = user }
        else if parent == user.resolvingSymlinksInPath() { other = system }
        else { return nil }
        let candidate = other.appendingPathComponent("Onoats.app", isDirectory: true)
        guard candidate.resolvingSymlinksInPath() != bundle.bundleURL.resolvingSymlinksInPath(),
              let bundleID = bundle.bundleIdentifier, Bundle(url: candidate)?.bundleIdentifier == bundleID
        else { return nil }
        return "Another copy of Onoats is at \((candidate.path as NSString).abbreviatingWithTildeInPath)."
    }

    let supportsGentleScheduledUpdateReminders = true

    func standardUserDriverShouldHandleShowingScheduledUpdate(
        _ update: SUAppcastItem, andInImmediateFocus immediateFocus: Bool
    ) -> Bool { false }

    func standardUserDriverWillHandleShowingUpdate(
        _ handleShowingUpdate: Bool, forUpdate update: SUAppcastItem, state: SPUUserUpdateState
    ) {
        // A resumed installer can return a fresh appcast item for the same build.
        if state.stage == .installing { model.resumeInstallation(update.versionString) }
        model.offer(update.displayVersionString)
    }

    func standardUserDriverWillFinishUpdateSession() {
        model.cycleFinished()
    }

    func updater(
        _ updater: SPUUpdater, userDidMake choice: SPUUserUpdateChoice,
        forUpdate update: SUAppcastItem, state: SPUUserUpdateState
    ) {
        if state.stage == .installing && choice == .skip {
            model.requestDiscard(update.versionString)
        } else if state.stage == .installing || (choice == .install && state.stage == .downloaded) {
            model.resumeInstallation(update.versionString)
        } else if choice == .install {
            startDownload(update)
        }
    }

    func updater(_ updater: SPUUpdater, shouldDownloadReleaseNotesForUpdate update: SUAppcastItem) -> Bool {
        false
    }

    func updater(
        _ updater: SPUUpdater, didFinishUpdateCycleFor updateCheck: SPUUpdateCheck, error: (any Error)?
    ) {
        model.finishUpdateCycle(Self.cycleOutcome(for: error as NSError?))
    }

    private static func cycleOutcome(for error: NSError?) -> UpdateModel.CycleOutcome {
        guard let error else { return .finished }
        guard error.domain == SUSparkleErrorDomain else { return .interrupted }

        switch error.code {
        case Int(SUError.unarchivingError.rawValue), Int(SUError.validationError.rawValue):
            return .rejectedArchive
        case Int(SUError.installationCanceledError.rawValue), Int(SUError.installationAuthorizeLaterError.rawValue):
            return .installerDidNotLaunch
        case Int(SUError.installationError.rawValue):
            // This code is shared by launch failure and a wrapped installer validation error.
            if let installerError = error.userInfo[NSUnderlyingErrorKey] as? NSError,
               let validationError = installerError.userInfo[NSUnderlyingErrorKey] as? NSError,
               validationError.domain == SUSparkleErrorDomain,
               validationError.code == SUError.validationError.rawValue {
                return .rejectedArchive
            }
            return .installerDidNotLaunch
        default:
            return .interrupted
        }
    }

    private func startDownload(_ item: SUAppcastItem) {
        let id = item.versionString
        downloading = id
        model.beginDownload(id)
    }

    func updater(_ updater: SPUUpdater, willDownloadUpdate item: SUAppcastItem, with request: NSMutableURLRequest) {
        startDownload(item)
    }

    func updater(_ updater: SPUUpdater, failedToDownloadUpdate item: SUAppcastItem, error: any Error) {
        endDownload(item.versionString)
    }

    func userDidCancelDownload(_ updater: SPUUpdater) {
        if let downloading { endDownload(downloading) }
    }

    private func endDownload(_ id: String) {
        if downloading == id { downloading = nil }
        model.endDownload(id)
    }

    func updater(_ updater: SPUUpdater, willExtractUpdate item: SUAppcastItem) {
        let id = item.versionString
        if downloading == id { downloading = nil }
        model.beginExtraction(id)
    }

    func updater(_ updater: SPUUpdater, didExtractUpdate item: SUAppcastItem) {
        // In Sparkle 2.11.2 this callback acknowledges launch of the installer.
        model.installerStarted(item.versionString)
    }

    func updater(
        _ updater: SPUUpdater, shouldPostponeRelaunchForUpdate item: SUAppcastItem,
        untilInvokingBlock installHandler: @escaping () -> Void
    ) -> Bool {
        model.postponeRelaunch(item.versionString, continuation: installHandler)
        return true
    }
}
