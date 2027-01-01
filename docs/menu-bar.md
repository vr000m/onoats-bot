# Menu-bar app

[Back to the project README](../README.md)

`make -C native setup` installs **Onoats.app** in `~/Applications`.
Launch it through Finder, Spotlight, or LaunchServices so macOS treats Onoats
as the microphone and system-audio permission subject. The app has no Dock icon;
its stateful menu-bar icon opens a compact control panel.

The plain grain mark means no recording is active. An open ring means Onoats
is starting, recovering, or draining a recording. A solid dot means recording
is active. A triangle flags a warning during recording, and a cross indicates
failure. VoiceOver names the current state, including the separate stages
that share the ring.

## Setup

If the app has no recorder to run, it opens a setup window. The window:

1. asks where to keep recordings and which speech-to-text service to use, unless
   `config.toml` or the environment already says so;
2. says what it will download, and installs the recorder after you agree;
3. saves a Deepgram key and offers model downloads as needed for your choices; and
4. tests the microphone and the sound of your Mac (see
   [First-run permissions](#first-run-permissions)). You can skip this.

### What each speech-to-text option downloads

The menu-bar app sends microphone and system audio to the recorder over two
local Unix sockets. Your speech-to-text choice determines where transcription runs.

| Setup choice | Where transcription runs | What a fresh Onoats install needs |
|---|---|---|
| **Local Whisper** | In the recorder on your Mac | About 1.4 GB for the recorder with the Whisper add-on. Download the default Whisper model separately, about 1.6 GB, if it isn't cached. |
| **WebSocket server** | On the WebSocket server you choose. Pipecat Service Toolbar runs models on your Mac. | About 0.6 GB for the recorder. Download and start the model in the toolbar, then pick it in Onoats. Other WebSocket servers manage their own models. |
| **Deepgram** | On Deepgram's servers | About 0.6 GB for the recorder and a Deepgram API key. Deepgram hosts the speech-to-text model. |

The recorder sizes include Python. The package downloads can use up to another
1.3 GB in cache. Setup checks for 5.4 GB of free disk space before installing.

**Speaker labels** are optional for all three choices. The recorder already
includes the diarizer's packages. Enabling labels downloads its 199 MB model
once if it isn't cached. The model runs on your Mac and labels the **Them**
channel. See [Deepgram with diarization](configuration.md#deepgram-with-diarization)
for how labels change the requests sent to Deepgram.

The confirmation below shows what setup downloads when you choose **Local Whisper**
and turn on **Speaker labels**.

<img width="492" src="../assets/screenshots/onoats-1.9.0-setup-consent.png" alt="The setup confirmation lists the recorder, Whisper, and speaker-label downloads before you click Install">

The recorder goes into `~/Library/Application Support/Onoats/runtime`. The app does not
use a recorder that you installed yourself unless its `cliPath` setting names it; see
[Which `onoats` the app runs](installation.md#which-onoats-the-app-runs).

### Updating the recorder

When the updated app needs a matching managed recorder, the panel offers
recorder setup. Click **Install** there to approve its download separately.
Start remains unavailable until setup finishes. Onoats keeps the old recorder
until it can safely remove it. An explicit `cliPath` still uses its own version checks
and [update steps](installation.md#if-you-already-run-a-command-line-install).

If switching to **Local Whisper** requires the add-on, the
**Install Whisper** window shows what it will download and how much space it needs.

<img width="492" src="../assets/screenshots/onoats-1.9.0-install-whisper.png" alt="The Install Whisper window lists the download sources and sizes before you click Install">

A cancelled model download starts over. The app does not use `HF_ENDPOINT`; to download
the Whisper model from a Hugging Face mirror, run `onoats model download` in a terminal.

## App updates

App update checks are available in the signed release. If you built Onoats with
your own signing certificate, update it by rerunning `make -C native setup` from
the updated checkout.

Automatic checks are on by default in the release. Sparkle checks daily while it has no update
session open. A check can run while you record. In **Settings → General**, you
can turn automatic checks off or on, see the last check time or choose **Check
for Updates…**. When a version is available, choose **View Update…** and then
**Install** to download it. A prepared update can install the next time you quit. If a
recording or other recorder work is active, let it finish before restarting
or quitting. After relaunch, Onoats may ask you to approve the recorder update
separately.

If you skip an update after it has been prepared, Onoats can still defer Quit
until recorder work finishes. On a fresh install, Onoats creates its implicit
default recorder folder if needed. If a folder you configured is unavailable,
reconnect it or choose an available folder before retrying. If Onoats cannot
read the recorder folder setting, restore access to the configuration before
retrying.

The app updates the installed copy in `/Applications` or `~/Applications`.
If it is running from the disk image or a translocated path, move it to an
Applications folder first. The panel identifies a second copy in the other
Applications folder when it finds one. If you use version 1.9.0, download and
copy the new app manually once to get the updater.

## Primary controls

### Start, Stop, and Flush

<img width="360" src="../assets/screenshots/onoats-compact-recording-dark.png" alt="Menu-bar panel while recording in dark appearance">

Start launches `onoats bot` through the socket supervisor and native
capturer. Stop asks the recorder to drain in-flight audio and rotate its final
buffer. While recording, the **Flush** button on the left rotates the current
buffer without ending the session. **Stop Recording** stays on the right.

Normal Stop and Flush requests use the recorder-owned Unix control socket, not
a PID signal. Every request names the complete PID and start-epoch generation,
and the recorder accepts only same-user requests for its current generation.
Missing, legacy, replaced, or recycled endpoints fail closed.

Direct `SIGUSR1` and `SIGTERM` remain compatibility inputs for terminals
and service managers. All control and signal requests enter one lifecycle
controller, so a Stop admitted first rejects later Flush requests, a Flush
admitted first completes before Stop, and a Flush is also rejected once a
termination signal has latched even if its Stop has not yet been processed. See the
[control-socket contract](control-socket-contract.md).

### Seminar

<img width="360" src="../assets/screenshots/onoats-compact-ready-light.png" alt="Menu-bar panel ready to record, with the Seminar toggle">

Before Start, Seminar adds `--category seminars` to the next app-owned
recording. During that session it becomes a read-only lock badge and resets
after exit.

Add `seminars` to `[categories] set` in `config.toml` first. If it is
missing, the failed-Start panel explains the problem and offers **Open Config**.

## Settings

<img width="360" src="../assets/screenshots/onoats-1.9.0-settings-whisper.png" alt="Onoats Settings in light appearance with Local Whisper selected, the model downloaded, and speaker labels enabled">

The gear opens:

- **Appearance** and **Open at Login**;
- the microphone picker, and a test of the microphone and the sound of your Mac;
- **Speech to text**, where you choose Local Whisper, a WebSocket server, or
  Deepgram, set the language, and enable speaker labels. For Whisper, this
  section also shows whether its model is downloaded and offers to download it;
- the data-directory chooser;
- the latest-transcript preview preference;
- **Open Config**; and
- diagnostics (with the state of the app's own runtime), the current run log, and
  the logs folder.

**Appearance** follows macOS by default. Choose **Light** or **Dark** to
override it for the recorder, Settings, and Diagnostics. The open panel
updates immediately, and the choice is saved for the next launch.

**Open at Login** opens the menu-bar app after you sign in. Click **Start
Recording** when you want to record. If macOS needs approval, Settings shows
an **Approve in Login Items…** button.

Selecting a microphone changes the macOS system default input. The native
capturer binds the system default at Start, so a Start made before macOS
reports the picked microphone as the default waits (up to 3 seconds, showing
"Starting…" in the panel and the menu-bar icon). That includes a change macOS
accepted but has not applied yet, and a picked microphone that was unplugged
again: the picker then shows the microphone macOS reports. If you pick another
microphone during the wait, the Start waits for that one instead. If macOS
rejects the change, the recording starts on the microphone macOS reports and
the panel says the change failed (even when macOS already reported the picked
microphone, which the recording then uses); if the change is not confirmed in
time, the recording starts anyway and the panel says it may use the previous
microphone. Only the first recording after a pick waits for it and carries that
note, even when the change had already failed before you clicked Start; later
recordings start at once. A device change (a microphone plugged in or unplugged)
makes a not-yet-used pick count as unconfirmed again until macOS reports the
default once more, even after macOS rejected the change. The check happens when
the Start decides: a microphone unplugged after that, or a pick made while
automatic capture recovery starts its replacement recording, is not waited for
(the capturer records whatever macOS reports as the default when it binds), and
recovery leaves the pick for your next Start to wait for. The waiting Start
records in the data directory that was configured when you clicked it, with the
Seminar choice you had then; a directory chosen while it waits stays the one
Settings shows for the next recording. If the menu starts showing a recorder
while it waits (one started from the CLI), the Start stands down at once and the
panel shows that recorder; if that recorder stops (from the panel or on its
own), click Start again to record. Like any Start, it goes by what the menu
shows, which is at most a second old: a recorder started from the CLI in that
second makes the CLI refuse the new one (its data-directory lock), and the panel
shows the failed start. That refused Start still counts as the first recording
after a pick, so the next Start neither waits for it nor carries its note. Quit
cancels a waiting Start, and Start stays unavailable while Quit waits for a
Stop or Flush to finish; a microphone you picked just before Quit can still be
applied while it waits. Settings displays both the default input and output so
the next recording does not silently use the wrong device, and the picker
always lists the microphone it shows as selected (its name can lag until macOS
reports the change).

If macOS microphone access is off for Onoats, the panel and Settings say so
(the panel drops it while a recorder shows, since it offers no Start then):
the capturer then exits with `mic-denied` before recording either channel, so
Start fails until access is turned on. The warning is checked with each device
read, so while macOS is slow to answer about devices, turning access on can
take that long to clear it. If access is restricted (a management profile or
Screen Time controls it, so the switch cannot be changed), the warning says so
and asks whoever manages the Mac to allow it. System-audio access cannot be
checked ahead of time, only tested: see [First-run permissions](#first-run-permissions).

The app and CLI share `$XDG_CONFIG_HOME/onoats/config.toml` (normally `~/.config/onoats/config.toml`) for recorder settings. A
running session keeps its captured configuration. Edits apply at the next Start.
Appearance and transcript preview are local app preferences.

The app reads `config.toml` through a bounded, non-blocking read (1 MiB limit,
regular files only). It never overwrites a config it could not read: Settings
shows the reason and leaves the file as it was. A symlinked `config.toml` is
written through to its target, so the link survives an edit.

## Session and data-directory authority

Each Start captures one immutable session configuration. Both STT branches,
status text, recovery policy, telemetry, diarization, and shutdown diagnostics
use that snapshot.

The data directory is also fixed for the run. If the configured path changes
while recording, the panel shows both **Recording to** and **Next recording**
until the current session ends.

Choose a data directory whose path is at most 75 bytes: a longer one makes
Start fail because the recorder's control-socket path would exceed macOS's
Unix-socket limit (see [configuration](configuration.md#data-location)).

## Status and activity

The lifecycle status file is authoritative for recorder identity, liveness,
warnings, and failures. A separate, display-only telemetry snapshot supplies
fresh audio levels, per-branch STT health, the locked category, and the optional
transcript preview.

Audio activity states mean:

| State | Meaning |
|---|---|
| Signal | a fresh positive audio level |
| Silent | a fresh zero audio level |
| No signal | no fresh observation for that branch |
| Unavailable | telemetry is missing, stale, malformed, unsupported, or from another run |

Websocket STT and Deepgram are ready only when both branches report ready.
Until its first connection is up, each shows as starting. While Deepgram is
disconnected, busy or out of credit the row shows it as recovering and
the panel shows a warning, until a new connection has lasted for a second; if
Deepgram refuses the connection for good (a wrong key, an unknown model or a request
it rejects) it shows as failed. Whisper on Apple Silicon shows as starting while
its model loads; speech in that time is kept and transcribed afterwards. Whisper
shows as failed, with a warning, when it cannot transcribe a line, and as ready again
once one works. With Deepgram and diarization on, the them side connects only when
it has a line to send, so the row says **Me ready, Them waits for speech** until its
first line is transcribed. When Deepgram does not answer a line, the row shows recovering
until it answers a later one.

Before it records, Onoats checks that transcription can work, and refuses to start
with the reason if it cannot: Deepgram rejects the key, model or request, Whisper
is not installed, or its model is missing and cannot be downloaded. While a Whisper
model downloads, the panel stays at starting, says so and offers **Cancel**, which
ends the download. A download that takes longer than an hour is stopped. Cancel is also there while macOS waits for you to answer a
permission prompt. If Deepgram
cannot be reached, or the account is out of credit, recording starts and the
STT row shows recovering.

Telemetry is fail-open. A telemetry or rich-status publication failure never
stops capture, control, or transcript persistence. The app falls back to the
owned process exit and run log.

## Privacy

The latest-transcript preview is off by default. When enabled, it is bounded
and display-only; complete utterances remain in the canonical session JSONL.
The app never renders the run log in the panel.
The run log holds the length of each transcribed line, not its words. Run logs
written by Onoats 1.8 and older, with Whisper, do hold them.

## Warnings

### Capture warning

If a stream produces only silence for about 30 seconds, the icon gains a
warning badge and the panel names the likely cause, such as denied system-audio
permission or a hardware-muted microphone. Recording continues, and the warning
clears when real audio arrives.

### Automatic recovery from a stalled capture

If the native system-audio pacer stalls for more than two seconds of process
uptime, the current capture generation is no longer trusted. The supervisor
rotates the partial session and exits with a matching
`capture-heartbeat-stalled` status. The menu-bar app then shows **Recovering…**
and starts a wholly fresh recorder/capturer generation automatically.

Recovery preserves the recording's pinned data directory and Seminar choice,
but it creates a new session and run log. **Cancel Recovery** stops a pending or
starting replacement. Stop and Quit remain authoritative and never trigger a
replacement.

The app permits one automatic restart per failure cluster. The replacement must
remain authoritatively running for 60 seconds before another automatic recovery
is allowed. Missing or replaced PID authority restarts that full window, and a
live external successor cancels the app replacement. If the replacement stalls
earlier, the panel remains visibly failed instead of entering a restart loop. A
manual Start begins a new cluster. Direct CLI and externally started recordings
do not use this app-owned recovery path.

After 60 seconds of authoritative health, a recurring intermittent fault can
trigger another automatic recovery; this release has no per-hour cap. The panel
notice is transient, while each app-owned generation retains its own run log.

### Login item status

Until you change **Open at Login** in Onoats, the app checks the legacy
`[app].launch_at_login` preference at launch. It accepts TOML `true` or
`false`. Omitting the key leaves the macOS registration alone.

After your first successful change in Onoats, macOS owns the saved registration.
Later changes in **System Settings → Login Items** take effect as well. A
registered item that still needs approval displays the approval button. Invalid
legacy values and registration failures appear as warnings. When macOS cannot
report the registration, Settings shows **Unavailable**. The status refreshes
when you return to the panel. If you choose **Quit** during a change, Onoats
waits up to 15 seconds for macOS to report the result. If none comes, the app
stays open and says so.

## Logs

Every app-owned Start creates:

~~~text
~/Library/Logs/Onoats/onoats-bot-<spawnEpoch>.log
~~~

The app keeps the newest ten logs. Failure surfaces can open the current log;
**Settings → Diagnostics** can also reveal the logs folder. External sessions
are labelled as not captured by the menu bar.

![Diagnostics panel](../assets/screenshots/onoats-1.6.0-4-diagnostics.png)

## First-run permissions

The last step of setup asks for both permissions and then listens for five seconds, with
a level bar for each side. Say something meanwhile; Onoats plays a short sound for the
other side. Nothing is saved. **Test Microphone and Mac Sound…** in Settings opens the
step again. You cannot record during the test, or test during a recording.

When the test shows **Both sides work.**, click **Continue** to finish setup.

<img width="492" src="../assets/screenshots/onoats-1.9.0-permissions-check.png" alt="The Microphone and sound test marks both Microphone and Mac sound as Heard">

macOS does not report that system audio was refused: it delivers silence. So a side that
stayed silent gets a button that opens System Settings, and a small panel that says which
switch to turn on.

If you skipped the step, the first Start requests:

1. **Microphone** permission; and
2. **Screen & System Audio Recording** permission.

The native capturer triggers the system-audio prompt before binding its sockets.
When the prompt is visible, the supervisor extends startup once by 120 seconds
and the panel reports that it is waiting. Answer the prompt without restarting
the session.

Grants persist across rebuilds because they key on the signing identity. See the
[native guide](../native/README.md) for TCC and signing details.

## Brand assets

The canonical grain-wave mark and wordmark live in
[`assets/brand`](../assets/brand). Its README defines palette, spacing, and
export rules. The app icon, header, and state-specific template icons under
`native/onoats-menubar/Resources` are native exports; other surfaces should
reuse the canonical SVGs rather than upscale those raster files.
