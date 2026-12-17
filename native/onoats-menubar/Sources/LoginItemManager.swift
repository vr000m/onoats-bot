import Foundation
import ServiceManagement

enum LoginItemManager {
    struct Registration: Sendable {
        let status: SMAppService.Status
        var operationWarning: String? = nil

        var isRegistered: Bool? {
            switch status {
            case .enabled, .requiresApproval: return true
            case .notRegistered: return false
            default: return nil
            }
        }

        var warning: String? {
            operationWarning ?? (isRegistered == nil ? "Open at Login status is unavailable." : nil)
        }
        var requiresApproval: Bool { status == .requiresApproval }
    }

    struct Service {
        let status: () -> SMAppService.Status
        let register: () throws -> Void
        let unregister: () throws -> Void

        static var mainApp: Service {
            let service = SMAppService.mainApp
            return Service(status: { service.status }, register: service.register,
                           unregister: service.unregister)
        }
    }

    /// After the first successful in-app change, macOS owns the saved choice.
    /// Legacy TOML applies only until that handoff.
    static func sync(
        usesSystemRegistration: Bool,
        readLegacy: () -> ConfigStore.ReadResult = {
            ConfigStore.readValuePresence(section: "app", key: "launch_at_login")
        },
        service: Service = .mainApp
    ) -> Registration {
        if usesSystemRegistration { return current(service: service) }
        switch readLegacy() {
        case .absent:
            return current(service: service)
        case .malformed:
            return current(
                warning: "launch_at_login: empty or malformed value in config.toml (expected true/false)",
                service: service)
        case .value("true"):
            return setEnabled(true, service: service)
        case .value("false"):
            return setEnabled(false, service: service)
        case .value:
            return current(
                warning: "launch_at_login: unrecognized value in config.toml (expected true/false)",
                service: service)
        }
    }

    static func current(warning: String? = nil, service: Service = .mainApp) -> Registration {
        Registration(status: service.status(), operationWarning: warning)
    }

    static func setEnabled(_ enabled: Bool, service: Service = .mainApp) -> Registration {
        let before = current(service: service)
        guard let registered = before.isRegistered, registered != enabled else { return before }
        do {
            if enabled {
                try service.register()
            } else {
                try service.unregister()
            }
        } catch {
            let after = current(service: service)
            // System Settings can make the same change between the status read
            // and the request, leaving the service already in the wanted state.
            if after.isRegistered == enabled { return after }
            let action = enabled ? "enable" : "disable"
            return Registration(
                status: after.status,
                operationWarning: "Could not \(action) Open at Login: \(error.localizedDescription)")
        }
        let after = current(service: service)
        if after.isRegistered != enabled {
            let verb = enabled ? "register" : "unregister"
            return Registration(status: after.status, operationWarning: "macOS did not confirm that it could \(verb) Onoats.")
        }
        return after
    }
}
