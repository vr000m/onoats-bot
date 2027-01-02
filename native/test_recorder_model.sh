#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/onoats-recorder-model.XXXXXX")"
mkdir -p "$BUILD_DIR/home"
mkdir -p "$BUILD_DIR/Sources"
HOST_PREFERENCES="$HOME/Library/Preferences"

cleanup_harness_defaults() {
  local preference domain
  while IFS= read -r -d '' preference; do
    domain="$(basename "$preference" .plist)"
    defaults delete "$domain" >/dev/null 2>&1 || true
    rm -f "$preference"
  done < <(find "$HOST_PREFERENCES" -maxdepth 1 \
    -name 'onoats.harness.*.plist' -print0 2>/dev/null)
}

cleanup_on_exit() {
  local status=$?
  cleanup_harness_defaults || true
  rm -rf "$BUILD_DIR"
  exit "$status"
}

trap cleanup_on_exit EXIT
cleanup_harness_defaults
for source in AudioDevices.swift CommandLineChecks.swift ConfigStore.swift FirstRunView.swift LaunchState.swift LoginItemManager.swift MenuBarStatus.swift PanelChrome.swift PermissionsModel.swift PermissionsView.swift RecorderModel.swift RecorderRecords.swift RecorderSystemOps.swift RuntimeInstaller.swift SessionProcess.swift SettingsPanelView.swift SetupModel.swift SttChoices.swift SttChoicesModel.swift SttChoicesView.swift SttLanguages.swift ToolbarModels.swift UiTelemetry.swift UpdateModel.swift; do
  cp "$ROOT/native/onoats-menubar/Sources/$source" "$BUILD_DIR/Sources/$source"
done

# Optimised, because the interleavings take several times as long without it.
swiftc -O -parse-as-library \
  -module-cache-path "$BUILD_DIR/module-cache" \
  -framework SwiftUI -framework AppKit -framework CoreAudio \
  "$BUILD_DIR/Sources/AudioDevices.swift" \
  "$BUILD_DIR/Sources/CommandLineChecks.swift" \
  "$BUILD_DIR/Sources/ConfigStore.swift" \
  "$BUILD_DIR/Sources/FirstRunView.swift" \
  "$BUILD_DIR/Sources/LaunchState.swift" \
  "$BUILD_DIR/Sources/LoginItemManager.swift" \
  "$BUILD_DIR/Sources/MenuBarStatus.swift" \
  "$BUILD_DIR/Sources/PanelChrome.swift" \
  "$BUILD_DIR/Sources/PermissionsModel.swift" \
  "$BUILD_DIR/Sources/PermissionsView.swift" \
  "$BUILD_DIR/Sources/SettingsPanelView.swift" \
  "$BUILD_DIR/Sources/SessionProcess.swift" \
  "$BUILD_DIR/Sources/SetupModel.swift" \
  "$BUILD_DIR/Sources/SttChoices.swift" \
  "$BUILD_DIR/Sources/SttChoicesModel.swift" \
  "$BUILD_DIR/Sources/SttChoicesView.swift" \
  "$BUILD_DIR/Sources/SttLanguages.swift" \
  "$BUILD_DIR/Sources/ToolbarModels.swift" \
  "$BUILD_DIR/Sources/UiTelemetry.swift" \
  "$BUILD_DIR/Sources/UpdateModel.swift" \
  "$BUILD_DIR/Sources/RecorderSystemOps.swift" \
  "$BUILD_DIR/Sources/RecorderRecords.swift" \
  "$BUILD_DIR/Sources/RuntimeInstaller.swift" \
  "$BUILD_DIR/Sources/RecorderModel.swift" \
  "$ROOT/native/onoats-menubar/Tests/FakeUV.swift" \
  "$ROOT/native/onoats-menubar/Tests/RecorderModelHarness.swift" \
  "$ROOT/native/onoats-menubar/Tests/SttChoicesHarness.swift" \
  -o "$BUILD_DIR/recorder-model-harness"

# The interleavings take minutes in one process, so several share them.
MIC_PARTS="${ONOATS_HARNESS_PARTS:-10}"
run_part() { # name, part
  local home="$BUILD_DIR/home/$1"
  mkdir -p "$home"
  ONOATS_NATIVE_DIR="$ROOT/native" \
    CFFIXED_USER_HOME="$home" HOME="$home" XDG_CONFIG_HOME="$home/.config" \
    "$BUILD_DIR/recorder-model-harness" "$home" "$2" >"$BUILD_DIR/$1.out"
}
pids=()
run_part others others &
pids+=("$!")
for ((part = 0; part < MIC_PARTS; part++)); do
  run_part "mic-$part" "$part/$MIC_PARTS" &
  pids+=("$!")
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
cat "$BUILD_DIR"/*.out
if [ "$status" -ne 0 ]; then
  echo "RecorderModelHarness: a part failed" >&2
  exit 1
fi
awk '/mic-pick|CLI checks/ { total += $2 } END { print "RecorderModelHarness: " total " interleavings in all" }' \
  "$BUILD_DIR"/mic-*.out

cleanup_harness_defaults
if find "$HOST_PREFERENCES" -maxdepth 1 -name 'onoats.harness.*.plist' -print -quit \
  2>/dev/null | grep -q .; then
  echo "RecorderModelHarness leaked a persistent onoats.harness defaults domain" >&2
  exit 1
fi
