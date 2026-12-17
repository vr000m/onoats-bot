# Refresh the Pipecat dependencies

**Branch:** `chore/refresh-pipecat-deps`

Refresh the lockfile from Pipecat 1.17.0 to 1.18.0 and from pipecat-local-stt-server 0.7.0 to 0.7.2. Both releases fit the existing supported ranges. Keep the local STT wire protocol and recorder behavior unchanged.

## Verification

- The lockfile resolves both target versions. Five transitive changes come from Pipecat's core, runner and WebRTC dependencies.
- The full suite on Apple Silicon with Python 3.13 and both the macOS and diarization extras returned 10,733 passed and 4 skipped. Three skips require live audio fixtures, and one applies to older inline STT processing.
- Ruff formatting and lint, the site contracts, the plan marker check, and the CLI help smoke test passed.
