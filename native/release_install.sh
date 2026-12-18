#!/bin/bash
# Smoke-test and install the already-built, signed native/Onoats.app in one
# command (native/README.md, "smoke the already-signed staged bundle").
#
#   make -C native rebuild          # build + sign once
#   native/release_install.sh       # identity -> smoke -> install-staged
#
# The smoke records for real into a throwaway data directory, so this script
# points [storage].data_dir at one for the run and ALWAYS puts the config back
# (EXIT/INT/TERM/HUP trap), then installs the same bundle with the receipt.
# You speak when the smoke prompts. Quit Onoats first; the smoke refuses to
# start while it runs. `--selftest-config` runs only the config swap/restore
# (no app, no git, no smoke) and is what tests/test_release_install_script.py
# drives.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$script_dir/.." && pwd)
config="${ONOATS_CONFIG_PATH:-$HOME/.config/onoats/config.toml}"
backup="$config.bak-smoke"
identity="${TMPDIR:-/tmp}/onoats-release-identity.json"
receipt="${TMPDIR:-/tmp}/onoats-smoke-receipt.json"
smoke_dir=""
config_swapped=0

die() { echo "release_install: $*" >&2; exit 1; }

restore_config() {
  [ "$config_swapped" = 1 ] || return 0
  cp -p "$backup" "$config" || { echo "release_install: FAILED to restore $config; backup kept at $backup" >&2; return 1; }
  cmp -s "$backup" "$config" || { echo "release_install: restored config differs from backup $backup" >&2; return 1; }
  rm -f -- "$backup"
  config_swapped=0
  echo "config restored: $config"
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM HUP
  restore_config || rc=1
  if [ -n "$smoke_dir" ] && [ -d "$smoke_dir" ]; then
    case "$smoke_dir" in "$HOME"/onoats-smoke.*) rm -rf -- "$smoke_dir" ;; esac
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

swap_config() {
  [ -f "$config" ] || die "no config at $config"
  [ ! -e "$backup" ] || die "$backup already exists: a previous run did not restore your config. Compare it with $config, restore it by hand, delete the backup, then retry."
  case "$HOME" in /*) ;; *) die "HOME must be absolute" ;; esac
  smoke_dir=$(mktemp -d "$HOME/onoats-smoke.XXXXXX")
  [ "${#smoke_dir}" -le 75 ] || die "smoke directory path longer than 75 bytes (control socket limit): $smoke_dir"
  cp -p "$config" "$backup"
  config_swapped=1
  python3 - "$config" "$smoke_dir" <<'PY'
import os, re, sys, tempfile
path, new = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
pattern = re.compile(r'(?m)^(data_dir\s*=\s*).*$')
if len(pattern.findall(text)) != 1:
    sys.exit("expected exactly one data_dir line in " + path)
out = pattern.sub(lambda m: m.group(1) + '"' + new.replace("\\", "\\\\").replace('"', '\\"') + '"', text)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(out)
os.chmod(tmp, os.stat(path).st_mode & 0o777)
os.replace(tmp, path)
PY
  echo "config data_dir -> $smoke_dir (backup: $backup)"
}

if [ "${1:-}" = "--selftest-config" ]; then
  swap_config
  grep -q "^data_dir *= *\"$smoke_dir\"" "$config" || die "selftest: data_dir not swapped"
  echo "SELFTEST_SWAPPED"
  exit 0
fi

# ---- preflight ----------------------------------------------------------
app="$script_dir/Onoats.app"
[ -d "$app" ] || die "no $app: run 'make -C native rebuild' first"
codesign --verify --deep --strict "$app" || die "bundle signature does not verify"
[ -z "$(git -C "$repo_root" status --porcelain)" ] || die "git tree is not clean (the release identity binds a clean checkout)"
if pgrep -f 'Onoats.app/Contents/MacOS/(Onoats|onoats-capturer)' >/dev/null; then
  die "Onoats is running: quit it (menu bar > Quit) and retry"
fi
version=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist")
build=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$app/Contents/Info.plist")
head_sha=$(git -C "$repo_root" rev-parse HEAD)
echo "Onoats $version (build $build) from $(git -C "$repo_root" rev-parse --short HEAD)"

tree_hash=$(make -s -C "$script_dir" app-tree-hash)
[ "${#tree_hash}" -eq 64 ] || die "unexpected app-tree-hash output"
python3 "$script_dir/install_staged.py" release-identity "$app" --cli-git-identity "$head_sha" --output "$identity"

# ---- smoke (config swapped only for this block) -------------------------
swap_config
echo "Speak when the smoke prompts."
python3 "$script_dir/installed_recording_smoke.py" \
  --app "$app" --data-dir "$smoke_dir" \
  --release-identity "$identity" --smoke-receipt "$receipt"
restore_config

# ---- install ------------------------------------------------------------
ONOATS_INSTALL_EXPECTED_IDENTITY="$tree_hash" \
  ONOATS_INSTALL_RELEASE_IDENTITY="$identity" \
  ONOATS_INSTALL_SMOKE_RECEIPT="$receipt" \
  ONOATS_INSTALL_ROLLBACK_APPROVED=0 \
  make -C "$script_dir" install-staged
echo "installed Onoats $version (build $build). Open ~/Applications/Onoats.app."
