# Refresh the Pipecat dependencies

**Branch:** `chore/refresh-pipecat-deps`
**Status:** Implemented and verified

Refresh the lockfile from Pipecat 1.17.0 to 1.18.0 and from pipecat-local-stt-server 0.7.0 to 0.7.2. Both releases fit the existing supported ranges. Keep the local STT wire protocol and recorder behavior unchanged.

## Verification

- The lockfile resolves both target versions. Five transitive changes come from Pipecat's core, runner and WebRTC dependencies.
- On Apple Silicon, `uv sync --locked --python 3.13 --extra macos --extra diarization` followed by `uv run --no-sync pytest -q -rs` returned 10,733 passed and 4 skipped. Three skips require live audio fixtures, and one applies to older inline STT processing.
- Ruff formatting and lint, the site contracts, the plan marker check, and the CLI help smoke test passed.
