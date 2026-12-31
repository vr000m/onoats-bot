# Task: `onoats start` starts a recording through Onoats.app

**Status**: Not Started
**Component**: recorder, macos
**Plan format**: 2
**Assigned to**: Claude
**Priority**: Medium
**Branch**: feature/onoats-start
**Created**: 2026-12-30
**Completed**: YYYY-MM-DD (fill when done)
**Review Gates**: full

## Objective

Add `onoats start`, which asks Onoats.app to start a recording, so that the panel and the terminal are two front doors to one recorder.

## Context

- `status`, `flush` and `stop` already work from a terminal against the app's recording. Starting one does not: the app has no URL scheme, AppIntent, AppleScript command or socket.
- `onoats bot` is a different workflow. The terminal runs the recorder and needs its own microphone and system-audio grants. It stays as it is. The CLI that the app installs has no PyAudio, so a plain `onoats bot` fails there.
- The app holds the grants, picks the microphone, checks the runtime and shows the state. A Start from a terminal has to go through it, not around it.
- This plan owns `SetupModel.installApproved` for explicit, request-scoped terminal consent. The [Sparkle updater](20261230-feature-dmg-and-updater.md) uses the existing recorder setup prompt.

### Decisions made with the owner (2026-12-30)

| Topic | Decision |
|---|---|
| Permission | A switch in Settings, off by default |
| When it returns | When the recorder records; `--no-wait` returns once the app accepts; after a time limit it says that the Start is still in progress |
| Options | `--seminar`, for that recording only. Everything else comes from the app's settings |
| Outdated recorder | In a terminal the command asks and then goes on; in a script it refuses without `--update`. The app does the install |
| Existing commands | None is removed or changed |

## Requirements

- R1. `onoats start [--seminar] [--no-wait] [--update]` opens the app if it does not run and asks it to start. It works with every `onoats` of this version or later, not only the app's own.
- R2. The app decides with the checks of the Start button (`startRefusal`, `userStartAllowed`), and shows the same states.
- R3. While the switch is off, each request is refused with the name of the switch and where it is.
- R4. Only a process of the same user can connect. Both sides check the peer's uid with the kernel.
- R5. The result is about this Start. A recorder that somebody else started, or an older one, never counts as success.
- R6. Every accepted request ends with exactly one of `recording`, `failed` or `refused`, or with a closed connection when the app exits.
- R7. Closing the connection (Ctrl+C, `--no-wait`) never stops or undoes a Start. The command says how to stop it.
- R8. `--update` installs only what `.outdated` needs. A first install, an add-on, a reinstall and a missing model are refused with the app's own text.
- R9. A CLI and an app of different versions understand each other or say that they do not. This is normal: right after an app update the CLI is still the old one.
- R10. No socket I/O on the main actor, and Quit does not wait for a client.

Exit codes: 0 recording (or accepted, with `--no-wait`); 1 refused, failed or no app; 2 usage, or not macOS; 3 still starting at the time limit; 130 Ctrl+C.

## Review Focus

- R5 and R6 over every way in which a Start can end: a waiting Start that is retired, a recorder that the poll adopts, a failed spawn, an exit before the PID, Stop while starting, Quit.
- The socket: directory mode, stale file, two copies of the app, a client that sends nothing, too much or never reads.
- What the switch does and does not protect (see Architecture Decisions).
- `advancePendingStart` stays the one decision point, with no blocking read before the spawn. The rules are in AGENTS.md, "The menu bar never calls CoreAudio on the main actor".

## Implementation Checklist

Run the phases in order by hand on `feature/onoats-start` from `main`. Coordinate changes to shared Swift files with the updater branch.

### Phase 1: The contract and the command

**Impl files:** `docs/app-control-contract.md, src/onoats/app_control.py, src/onoats/cli.py`
**Test files:** `tests/test_app_control.py, tests/test_app_control_contract_parity.py, tests/test_cli.py`
**Test command:** `uv run --extra portaudio pytest tests/test_app_control.py tests/test_app_control_contract_parity.py tests/test_cli.py -q`
**Goal:** The whole client is testable against a fake app on any POSIX system.

- `docs/app-control-contract.md` is the versioned contract, and a parity test compares it with the Python constants, as for the recorder's control socket.
- `app_control.py`: standard library only, no other `onoats` import but `control_socket` for the peer check. It connects, opens the app if needed, sends one request, reads events and returns a result. The platform, the opener, the clock and the path can be passed in.
- `_cmd_start` maps a result to text and exit code. `start` joins `_NO_DATA_DIR_COMMANDS`, because the app's settings name the folder. The command warns if `ONOATS_DATA_DIR` is set and names another folder than the one that is used.
- On success it prints the folder. If the CLI's own data folder is another one, it prints `onoats stop --data-dir …`, because a plain `onoats stop` would not find that recorder.
- It asks "Update it now?" only if standard input and standard error are terminals. Yes sends a second request with `update`.

### Phase 2: The app's side of a Start

**Impl files:** `native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/CommandLineChecks.swift, native/onoats-menubar/Sources/SetupModel.swift, native/onoats-menubar/Sources/RuntimeInstaller.swift`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, native/onoats-menubar/Tests/RuntimeInstallerHarness.swift`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_runtime_installer.sh`
**Goal:** One Start path. The button and the command differ only in who hears the end.

- `start()` becomes a call of `requestStart(seminar:onEnd:)`, which returns a refusal or a ticket. The button passes the toggle and no listener.
- A ticket follows its Start: the `PendingStart` token, then the process that it spawned. It ends once: `recording` with PID and folder when `state` is `.running(ours: true)` for that process; `refused` when the waiting Start is retired without a spawn; `failed` with the text that the panel shows when the spawn fails or the process exits first; `stopped` when the user stops it.
- `StartRefusal` gets a stable `code` for each case. The refusals that have no case today get one too: a recorder is shown, recovery is active, a Start waits already, the app quits.
- A request that arrives before the first settled poll, or while the version check runs, waits up to 20 s. Before that poll the app cannot tell "not installed" from "not read yet".
- `--seminar` sets the choice of this Start only. The toggle resets after each recording already.
- Add `SetupModel.installApproved` for an outdated managed runtime and the terminal user's explicit approval for that request. Reuse `RuntimeInstaller` preflight and admission. Revalidate that request and eligibility after preflight, then consume approval when admitting it. After installation and the new version check, request Start again from the beginning.

### Phase 3: The socket and the switch

**Impl files:** `native/onoats-menubar/Sources/AppControlServer.swift, native/onoats-menubar/Sources/OnoatsMenuBarApp.swift, native/onoats-menubar/Sources/SettingsPanelView.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/test_app_control.sh`
**Test files:** `native/onoats-menubar/Tests/AppControlHarness.swift, tests/test_native_contract_parity.py`
**Test command:** `bash native/test_app_control.sh && uv run --extra portaudio pytest tests/test_native_contract_parity.py -q`
**Goal:** A client can be slow, broken or hostile without the panel or a recording noticing.

- The socket is `~/Library/Application Support/Onoats/control/app.sock`. The folder is made with mode 0700 and refused if it is a symlink, has another owner or is open to others. A `flock` on `control/lock` decides which copy of the app serves; only its holder removes a stale socket.
- One background queue accepts and reads; the main actor only decides. Limits: 4 clients, 4096 bytes and 5 s for a request, and a client that does not read is closed.
- The server always runs, so that a refusal can say that the switch is off. The switch, "Allow recording to be started from the command line", is in Settings under General. Its default is `allowCommandLineStart`, false.
- The path length is checked. If the socket cannot be served, Settings says so beside the switch.
- Quit closes the server first. Clients then read the end of the stream.
- The harness runs the real Python client against the real server, with a fake model.

### Phase 4: Docs and the hint in `onoats bot`

**Impl files:** `src/onoats/config/audio_devices.py, README.md, docs/menu-bar.md, docs/installation.md, docs/configuration.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_portaudio_extra.py`
**Test command:** `uv run --extra portaudio pytest tests/test_portaudio_extra.py -q`

- On macOS, the message about the missing PyAudio also names `onoats start` for people who use Onoats.app. It adds no install command, because `_install_advice` owns those.
- The docs compare `onoats start` and `onoats bot`, and say what the switch does not protect against.
- By hand: app closed, open, recording, outdated, not set up; microphone prompt; Ctrl+C while starting; a script without a terminal; an SSH session.

## Technical Specifications

### Files to Modify

- `src/onoats/cli.py` - `_HANDLERS`, `_NO_DATA_DIR_COMMANDS` and `_build_parser` (about lines 2098-2150).
- `native/onoats-menubar/Sources/RecorderModel.swift` - `start()` (877), `advancePendingStart()`, `retirePendingStart()`, `handleExit`, `quitApp()`.
- `native/onoats-menubar/Sources/CommandLineChecks.swift` - `StartRefusal` (239) gets `code`.

### New Files to Create

- `src/onoats/app_control.py`, `docs/app-control-contract.md`
- `native/onoats-menubar/Sources/AppControlServer.swift`, `native/onoats-menubar/Tests/AppControlHarness.swift`, `native/test_app_control.sh`
- `tests/test_app_control.py`, `tests/test_app_control_contract_parity.py`

### Protocol v1

One JSON line from the client, then JSON lines from the app until one that ends it.

Request: `{"version":1,"command":"start","seminar":false,"update":false}`

| Event | Keys besides `version` and `event` | Ends |
|---|---|---|
| `accepted` | - | no |
| `waiting` | `code`, `message` (checking, a permission prompt, a model download, a recorder install) | no |
| `recording` | `pid`, `data_dir` | yes |
| `refused` | `code`, `message` | yes |
| `failed` | `code`, `message` | yes |

- Unknown keys and unknown events that do not end the stream are ignored. An unknown version or command is `refused` with `unsupported`.
- `code` is for programs and is pinned; `message` is for people and may change.
- No event holds a secret, a transcript or a device name.
- The time limit is 180 s from `accepted`. A recorder install does not count, because it can take minutes. A model download does, and the command then says that it goes on in the app.

### Architecture Decisions

- **A socket of the app, not the recorder's.** `onoats-control.sock` belongs to one running recorder and one data folder. Before a Start there is neither.
- **Not a URL scheme or AppleScript.** A URL scheme can be opened by any website and returns no result. AppleScript needs a macOS prompt for each calling program and gives no progress.
- **What the switch protects.** It keeps a program from starting a recording on a Mac whose owner never asked for this feature. It is not a barrier against malware: a program that runs as the same user can change the app's defaults and turn it on. macOS offers no store for this that only the app can write without a Developer ID entitlement or a Keychain prompt. The docs say this plainly, and the menu bar icon always shows a recording.
- **`open -g -b net.varunsingh.onoats`** starts the app, only after a failed connect. With two copies macOS picks one; the updater plan adds the notice about a second copy.
- **`already_recording` is a refusal (exit 1).** The command promises a new recording with the given options, which did not happen.
- **No fallback to `onoats bot`.** It would record with other permissions, another microphone choice and perhaps another folder.

### Dependencies

- None.

### Integration Seams

| Seam | Writer | Caller | Contract |
|------|--------|--------|----------|
| App socket | `AppControlServer` | `app_control.py` | `docs/app-control-contract.md`, both directions pinned |
| Ticket | `RecorderModel` | `AppControlServer` | Ends exactly once, on the main actor; dropping it changes nothing |
| Recorder update | `SetupModel.installApproved` | `RecorderModel.requestStart` | Request-scoped terminal approval for `.update` only. Report its end once |
| Refusal codes | `StartRefusal.code` | CLI text and scripts | Stable strings, listed in the contract |

## Architecture & Call Flow

```mermaid
graph LR
    T[Terminal or script] --> C["onoats start"]
    C -->|"open, if not running"| A[Onoats.app]
    C -->|"app.sock"| A
    B[Start button] --> A
    A -->|"if outdated and agreed"| I[RuntimeInstaller]
    A -->|"spawns onoats bot"| R[Recorder and capturer]
    R -->|"status and PID files"| A
    X["onoats stop / flush / status"] --> R
```

```mermaid
sequenceDiagram
    participant C as onoats start
    participant A as Onoats.app
    participant R as Recorder
    C->>A: connect (open the app and retry if nobody answers)
    C->>A: start
    alt switch off or a check refuses
        A-->>C: refused, code and text
    else outdated
        A-->>C: refused, outdated
        C->>C: ask, or stop without --update
        C->>A: start with update
        A->>A: install the recorder
    end
    A-->>C: accepted
    A->>R: spawn
    A-->>C: waiting (prompt, model download)
    R-->>A: running status of this process
    A-->>C: recording, PID and folder
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | Connect | Peer uid | Nothing stored | Uid equals ours |
| 2 | Request | Seminar and update flags | In memory, for this Start | Refused or a ticket |
| 3 | Install (optional) | Approval by the request | Used once, not stored | New version check passes |
| 4 | Spawn | Process, folder | As for the button | `state` is running, or the process exits |
| 5 | End event | PID and folder | Connection closed | The command exits |

## Testing Notes

### Test Approach

- Harness, tickets as a state space: (who starts) x (mic pick pending) x (retired, adopted, spawn fails, exits before the PID, exits with a reason, runs) x (Stop, Quit) x (client gone or not). Each ticket ends once and with the right end; without a client the model behaves as today.
- Harness the terminal install across explicit consent, runtime or admission changes during preflight, repeat requests and failure. Only the approved request can claim one managed update.
- The existing interleaving test runs unchanged.
- Python, against a fake app: each event and order, a cut-off line, an unknown version, an old app without a socket, an app that starts slowly, the time limit, Ctrl+C in each phase, another uid.
- Harness, socket: permissions, a stale socket, two servers, 5 clients, a request of 4097 bytes, a client that never reads.

### Test Results

- (fill in)

### Edge Cases Tested

- (fill in)

## Acceptance Criteria

- With the switch off, `onoats start` starts nothing and says where the switch is.
- With it on, a closed app opens and records, the panel shows it, and the command prints the folder and exits 0. `onoats stop` then ends that recording.
- With an outdated recorder, the command asks, the app installs, and the recording starts.
- `onoats bot` and every other command behave as before.
- The full suite, all native harnesses and `ruff` pass; the contract page and both sides agree.

<!-- /review-plan writes the marker line here. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: The contract and the command
- [ ] Phase 2: The app's side of a Start
- [ ] Phase 3: The socket and the switch
- [ ] Phase 4: Docs and the hint in `onoats bot`

## Findings

## Promoted Decisions

## Issues & Solutions

## Final Results
