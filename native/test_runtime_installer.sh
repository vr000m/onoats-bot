#!/bin/bash
# The app's runtime installer against a fake `uv` in a temporary home: real spawns,
# real files, no network. Run by hand; `scripts/release_check.sh` does not run it.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SOURCES="$ROOT/native/onoats-menubar/Sources"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/onoats-runtime-installer.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT

build() { # name, extra flags
  local name="$1"
  shift
  swiftc -parse-as-library "$@" \
    -module-cache-path "$BUILD_DIR/module-cache-$name" \
    -framework AppKit \
    "$SOURCES/ConfigStore.swift" \
    "$SOURCES/RecorderSystemOps.swift" \
    "$SOURCES/RuntimeInstaller.swift" \
    "$SOURCES/SessionProcess.swift" \
    "$SOURCES/SttChoices.swift" \
    "$ROOT/native/onoats-menubar/Tests/FakeUV.swift" \
    "$ROOT/native/onoats-menubar/Tests/RuntimeInstallerHarness.swift" \
    -o "$BUILD_DIR/$name"
}

# The local-wheel seam exists only in the second build.
build release &
release_pid=$!
build debug -D DEBUG_INSTALLER
wait "$release_pid"
if grep -q -- '--no-index' "$BUILD_DIR/release"; then
  echo "the release build holds the local-wheel seam" >&2
  exit 1
fi

run() { # build, group
  local home="$BUILD_DIR/home-$2"
  mkdir -p "$home"
  CFFIXED_USER_HOME="$home" HOME="$home" XDG_CONFIG_HOME="$home/.config" \
    "$BUILD_DIR/$1" "$home" "$ROOT/native" "$2"
}
pids=()
run debug seam &
pids+=("$!")
for group in installs failures cancel boundaries crash; do
  run release "$group" &
  pids+=("$!")
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
if [ "$status" -eq 0 ]; then echo "runtime installer harness ok"; fi
exit "$status"
