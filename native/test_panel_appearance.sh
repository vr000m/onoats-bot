#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/onoats-panel-appearance.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT

swiftc -parse-as-library \
  -module-cache-path "$BUILD_DIR/module-cache" \
  "$ROOT/native/onoats-menubar/Sources/PanelChrome.swift" \
  "$ROOT/native/onoats-menubar/Tests/PanelAppearanceHarness.swift" \
  -o "$BUILD_DIR/panel-appearance-harness"

"$BUILD_DIR/panel-appearance-harness"
