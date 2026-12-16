#!/bin/bash
# Live-run check for the capturer's startup paths (mic bind, rebind, stall retry).
#
# Source-pin tests (tests/test_capturer_mic_liveness.py) cannot trigger a slow
# coreaudiod, so this is the manual evidence step. Two modes:
#
#   ./live_run_check.sh run [logfile]     build + sign the capturer, run a session
#                                         with it, tee everything to logfile
#                                         (default ~/onoats-live-run-<yymmddHHMM>.log)
#   ./live_run_check.sh report <logfile>  say which paths that log exercised
#
# During `run`: speak, play audio, switch the default input (AirPods in/out) a
# few times, then Ctrl-C. For the slow-coreaudiod paths, start the session while
# connecting AirPods or with several apps playing audio: the Start must take
# more than 5 s to show the stall WARNING, retry hold and retries.
#
# Run from a LOCAL terminal (mic TCC; no SSH). Builds only the capturer
# (`make sign-cli`), never `setup-cli`, so your installed `onoats` is not
# re-pointed at this checkout. Needs `onoats` on PATH.
set -u
cd "$(dirname "$0")"

mode="${1:-}"

case "$mode" in
run)
    log="${2:-$HOME/onoats-live-run-$(date +%y%m%d%H%M).log}"
    echo "→ building + signing the capturer (make sign-cli)…"
    make -s sign-cli || { echo "✗ make sign-cli failed (try: make cert)"; exit 1; }
    bin="$(pwd)/build/onoats-capturer"
    echo "→ running a session; log: $log   (Ctrl-C to stop)"
    AUDIO_SOURCE=socket ONOATS_CAPTURER_BIN="$bin" onoats bot 2>&1 | tee "$log"
    echo
    "$0" report "$log"
    ;;
report)
    log="${2:-}"
    [ -f "$log" ] || { echo "usage: $0 report <logfile>"; exit 2; }
    count() { grep -cE "$1" "$log"; }
    show() { # label, pattern: print the label and the first matching lines
        local n
        n="$(count "$2")"
        if [ "$n" -gt 0 ]; then
            printf '  HIT   %-34s x%s\n' "$1" "$n"
        else
            printf '  --    %-34s (not exercised)\n' "$1"
        fi
    }
    echo "== quiet start =="
    grep -E "startup: (mic start returned|streaming)" "$log" | sed 's/^/  /' | cut -c1-120
    echo "== paths exercised =="
    show "mic bound"                   "mic: capturing from"
    show "default-input rebind"        "mic: rebound after default input device changed"
    show "slow bind step (>=50 ms)"    "mic: bind step '"
    show "stall WARNING (5 s)"         "mic: bind still blocked in"
    show "first CoreAudio call slow"   "first CoreAudio call .* still pending"
    show "retry held (bind in flight)" "mic: retry bind held"
    show "stall retry"                 "mic: not bound yet; retry"
    show "retry exhausted ERROR"       "ERROR mic: still not bound after"
    show "60 s cap (Start failed)"     "still pending after 60s"
    show "no-listener retry"           "no device-change listener is installed; retrying"
    show "slow-start status note"      "capturer still starting"
    show "clean shutdown"              "shutting down \("
    echo "== problems =="
    if grep -nE "ERROR|Traceback|exited unexpectedly|capturer-start" "$log" | grep -v ttfs_p99 | cut -c1-200 | grep .; then :; else echo "  none"; fi
    ;;
*)
    sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
