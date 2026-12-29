import ServiceManagement
import SwiftUI

/// Serializes access to macOS Login Items and owns the handoff from the
/// legacy config. Recorder lifecycle remains with RecorderModel.
@MainActor
final class LaunchState: ObservableObject {
    private enum Work { case read, change }
    private static let systemRegistrationKey = "usesSystemLoginItemRegistration"

    private let defaults: UserDefaults
    private let makeService: @Sendable () -> LoginItemManager.Service
    private var refreshPending = false

    @Published private(set) var registration: LoginItemManager.Registration?
    @Published private var work: Work? = .read
    @Published private var pendingQuit: (@MainActor () -> Void)?

    var loginItemBusy: Bool { work != nil }
    var isQuitPending: Bool { pendingQuit != nil }
    var loginItemHint: String? {
        registration?.warning ?? (registration?.requiresApproval == true
            ? "Approve Onoats in System Settings → Login Items" : nil)
    }

    init(
        defaults: UserDefaults = .standard,
        makeService: @escaping @Sendable () -> LoginItemManager.Service = { .mainApp }
    ) {
        self.defaults = defaults
        self.makeService = makeService
        let usesSystemRegistration = defaults.bool(forKey: Self.systemRegistrationKey)
        Task.detached { [weak self] in
            let result = LoginItemManager.sync(
                usesSystemRegistration: usesSystemRegistration, service: makeService())
            await self?.applyRegistration(result)
        }
    }

    func refreshLoginItem() {
        guard !loginItemBusy else {
            refreshPending = true
            return
        }
        let warning = registration?.operationWarning
        work = .read
        Task.detached { [weak self, makeService] in
            let result = LoginItemManager.current(warning: warning, service: makeService())
            await self?.applyRegistration(result)
        }
    }

    func setOpenAtLogin(_ enabled: Bool) {
        guard !loginItemBusy else { return }
        work = .change
        Task.detached { [weak self, makeService] in
            let result = LoginItemManager.setEnabled(enabled, service: makeService())
            let confirmed = result.isRegistered == enabled && result.warning == nil
            await self?.applyRegistration(result, saveSystemOwnership: confirmed)
        }
    }

    func quitWhenReady(_ quit: @escaping @MainActor () -> Void) {
        guard work == .change else {
            quit()
            return
        }
        if pendingQuit == nil { pendingQuit = quit }
    }

    /// The wait took too long: the app stays, and its buttons work again.
    func cancelQuit() { pendingQuit = nil }

    func openLoginItems() {
        SMAppService.openSystemSettingsLoginItems()
    }

    private func applyRegistration(
        _ result: LoginItemManager.Registration, saveSystemOwnership: Bool = false
    ) {
        if saveSystemOwnership {
            defaults.set(true, forKey: Self.systemRegistrationKey)
        }
        registration = result
        work = nil

        if let quit = pendingQuit {
            pendingQuit = nil
            refreshPending = false
            quit()
        } else if refreshPending {
            refreshPending = false
            refreshLoginItem()
        }
    }
}
