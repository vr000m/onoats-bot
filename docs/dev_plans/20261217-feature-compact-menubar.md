# Compact menu-bar panels

**Branch:** feature/compact-menubar

**Status:** Implemented

## Decisions

- Implement the Compact Utility mockup with a shared neutral surface, compact Settings groups, and a clear recording status and action row. Give the existing grain mark one short lift when the panel observes a transition into recording. Respect Reduce Motion and keep the mark decorative.
- Keep the recorder model and all capture, telemetry, permissions, and lifecycle routing intact. Preserve native controls, keyboard shortcuts, focus, contextual warnings, and diagnostic paths.
- Put Appearance and Open at Login in General. Store the appearance locally and default to the current macOS appearance. Apply the override to the panel and all its destinations.
- The login-item switch uses the existing Service Management registration path. The first successful in-app change hands ownership from the legacy `[app].launch_at_login` fallback to macOS. A local handoff flag makes subsequent launches respect changes made in macOS Login Items, and the switch requires no rewrite of a hand-edited TOML file. Read the switch from OS registration, show pending approval or errors, and keep service calls off the main actor. Without an app choice or a TOML key, opening Onoats performs no registration change.

## Checks

- [x] Build and sign the app targeting macOS 14.4. Render the idle, recording, and Settings panels in light and dark appearances.
- [x] Run the appearance and recorder model harnesses, native contracts, Python formatting and lint, and the full Python suite.
- [x] The maintainer confirmed Light and Dark switching in the installed app.
- [ ] Check long device names and paths in Settings, returning to System appearance, Flush and Stop, and the Open at Login approval and Quit flow in the signed app.

## Evidence

- The build, signature, and resource allowlist passed. The [menu-bar guide](../menu-bar.md) uses the native fixture captures.
- All nine hosted appearance checks passed. The recorder model harness and focused login-item regressions passed. The full Python suite returned 8,612 passed and 4 skipped.

## Appearance and recording controls follow-up

- Apply appearance inside the panel so a host-supplied scheme cannot keep
  overrides from taking effect. `native/test_panel_appearance.sh` checks
  live overrides and returning to System in one hosted view.
- Put the bordered Flush button at the leading edge of the active session
  controls, with Stop at the trailing edge.

## Login-item review fixes

- Only a known macOS registration matching the request commits the handoff.
  An unavailable status stays unknown, including after a failed removal.
- In-app Quit waits for an ongoing login-item change to settle. A queued
  Quit prevents Start, and recorder drain prevents a new login-item change.
- Refocusing or revealing retained Settings refreshes the status from macOS.
  The native harness covers a return from approval and verifies that Quit
  observes the saved handoff.

## Menu-bar status follow-up

- Keep the idle grain mark. Give busy and recording the same larger badge
  area and distinguish them by the hollow ring and solid dot. Keep the warning
  triangle and failure cross distinct at 18 points.
- Map the badge and native image description from the displayed recorder
  state. Starting, recovering, and stopping share a badge and each has its
  own VoiceOver label.
- Checked the glyphs at 16, 18, and 22 points and verified that the 1× and
  2× exports preserve the idle mark. The native menu-bar probe verified the
  accessibility title for all seven presentation states.
