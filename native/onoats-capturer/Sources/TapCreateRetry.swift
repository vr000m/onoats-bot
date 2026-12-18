import Foundation

/// Retry schedule for `AudioHardwareCreateProcessTap`.
///
/// The call intermittently returns an instant `noErr` + `kAudioObjectUnknown`.
/// With a healthy `coreaudiod` three attempts 0.5 s apart recover it, and that
/// fast path is unchanged here. When `coreaudiod` is lock-bound (the mic bind
/// is stuck in a HAL call at the same time) every attempt in that 1 s window
/// fails and the Start used to die with rc=11 although the service answered a
/// few seconds later. So after the three fast attempts the delay doubles up to
/// `maxDelaySec`, until `budgetSec` has passed since the first attempt.
///
/// A TCC denial is never what this retries: a denied tap succeeds and delivers
/// zeros, and a pending prompt blocks inside the call. A persistent failure
/// still fails loud (rc=11) once the budget is spent, well inside the
/// supervisor's 10 s + 120 s permission-wait window.
enum TapCreateRetry {
    static let fastAttempts = 3
    static let fastDelaySec = 0.5
    static let maxDelaySec = 4.0
    static let budgetSec = 45.0

    /// Seconds to wait before the next attempt, or nil to stop retrying.
    /// `attempt` is the 1-based number of the attempt that just failed and
    /// `elapsedSec` the time since the first attempt began.
    static func delay(afterAttempt attempt: Int, elapsedSec: Double) -> Double? {
        let wait: Double
        if attempt < fastAttempts {
            wait = fastDelaySec
        } else {
            wait = min(fastDelaySec * pow(2.0, Double(attempt - fastAttempts + 1)), maxDelaySec)
        }
        return elapsedSec + wait <= budgetSec ? wait : nil
    }
}
