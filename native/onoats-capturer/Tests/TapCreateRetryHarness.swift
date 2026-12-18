import Foundation

private func require(_ condition: @autoclosure () -> Bool, _ message: String) {
    if !condition() {
        FileHandle.standardError.write("FAIL: \(message)\n".data(using: .utf8)!)
        exit(1)
    }
}

@main
struct TapCreateRetryHarness {
    static func main() {
        // Fast path: the first two failures wait 0.5 s, exactly as before.
        require(TapCreateRetry.delay(afterAttempt: 1, elapsedSec: 0.0) == 0.5, "attempt 1 delay")
        require(TapCreateRetry.delay(afterAttempt: 2, elapsedSec: 0.5) == 0.5, "attempt 2 delay")

        // Past the fast attempts the delay doubles and is capped.
        let tail = (3...8).map { TapCreateRetry.delay(afterAttempt: $0, elapsedSec: 1.0) }
        require(tail == [1.0, 2.0, 4.0, 4.0, 4.0, 4.0], "backoff tail was \(tail)")

        // Walk the schedule with instant failures: it must stop inside the
        // budget, retry for most of it, and never sleep past it.
        var elapsed = 0.0
        var attempt = 1
        while let wait = TapCreateRetry.delay(afterAttempt: attempt, elapsedSec: elapsed) {
            elapsed += wait
            attempt += 1
            require(attempt < 100, "schedule never ended")
        }
        require(elapsed <= TapCreateRetry.budgetSec, "slept \(elapsed)s past the budget")
        require(elapsed > TapCreateRetry.budgetSec - TapCreateRetry.maxDelaySec,
                "gave up early at \(elapsed)s")
        require(attempt > TapCreateRetry.fastAttempts, "never went past the fast attempts")

        // A slow attempt that already used the budget is not retried.
        require(TapCreateRetry.delay(afterAttempt: 2, elapsedSec: 44.9) == nil, "over-budget retry")
        require(TapCreateRetry.delay(afterAttempt: 2, elapsedSec: 44.5) == 0.5, "exact budget edge")

        print("TapCreateRetryHarness: ok")
    }
}
