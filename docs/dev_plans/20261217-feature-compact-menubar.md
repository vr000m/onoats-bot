# Compact menu-bar panels

**Branch:** feature/compact-menubar

**Status:** Implemented

## Decisions

- Implement the Compact Utility mockup with a shared neutral surface, compact Settings groups, and a clear recording status and action row. Give the existing grain mark one short lift when the panel observes a transition into recording. Respect Reduce Motion and keep the mark decorative.
- Keep the recorder model and all capture, telemetry, permissions, and lifecycle routing intact. Preserve native controls, keyboard shortcuts, focus, contextual warnings, and diagnostic paths.
- Put Appearance and Open at Login in General. Store the appearance locally and default to the current macOS appearance. Apply the override to the panel and all its destinations.
- The login-item switch uses the existing Service Management registration path. The first successful in-app change hands ownership from the legacy `[app].launch_at_login` fallback to macOS. A local handoff flag makes subsequent launches respect changes made in macOS Login Items, and the switch requires no rewrite of a hand-edited TOML file. Read the switch from OS registration, show pending approval or errors, and keep service calls off the main actor. Without an app choice or a TOML key, opening Onoats performs no registration change.

## Checks

- Build the native app at the macOS 14.4 deployment floor. Render the native views in both appearances and check compact rows, long labels, status, and action layout.
- Exercise the isolated login-item outcomes and run the recorder model harness, native contract tests, Python formatting and lint, and the full Python suite.

## Evidence

- The macOS 14.4-targeted build and resource allowlist passed. Native SwiftUI fixture captures cover idle, recording, and Settings in both appearances. The [menu-bar guide](../menu-bar.md) uses the new captures.
- The recorder model harness covers login-item compatibility, approval, idempotence, request failures, and changes managed in macOS. Service mutations share one path and the app owner admits one request at a time. Actual login and approval on a signed installed app remain a manual check.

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
