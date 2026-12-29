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
# start while it runs. The install is `ONOATS_INSTALL_ROLLBACK_APPROVED=0`: it
# publishes no rollback record (see native/README.md for the rollback-capable
# command). The config backup is reserved exclusively (a concurrent run is
# refused), only `[storage].data_dir` is edited and put back (an edit made during
# the smoke is kept), and the smoke directory is deleted only after the smoke
# finished: an unfinished one may hold a live recorder's files, so it is kept.
# If install-staged refuses because stale copies of the app are still registered
# with LaunchServices, the script unregisters those (only Onoats bundles that are
# gone or still exist, never the staged bundle or the install destination; no file
# is touched) and retries once. A failed install exits with make's own status.
# The app runs its own runtime unless its `cliPath` default names a CLI. The smoke records
# with the CLI of this checkout, so an unset `cliPath` is set to ~/.local/bin/onoats
# before the smoke and unset again if the run does not end in an install. Another
# explicit `cliPath` stops the script.
# `--selftest-clipath [hold|fail]` runs only that step (ONOATS_DEFAULTS names the
# `defaults` program, here only). `--selftest-config [hold]` runs only the config swap/restore (no
# app, no git, no smoke; `hold` waits for a signal or EOF on stdin first) and
# `--selftest-duplicates LOG` only the stale-copy parse and unregister for an
# install log; tests/test_release_install_script.py drives both. The script takes
# no other arguments.
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$script_dir/.." && pwd)
# The app reads ~/.config/onoats/config.toml and nothing else, so only the
# self-test may point the swap at another file.
config="$HOME/.config/onoats/config.toml"
if [ "${1:-}" = "--selftest-config" ]; then config="${ONOATS_CONFIG_PATH:-$config}"; fi
backup="$config.bak-smoke"
identity="${TMPDIR:-/tmp}/onoats-release-identity.json"
receipt="${TMPDIR:-/tmp}/onoats-smoke-receipt.json"
smoke_dir=""
config_swapped=0
backup_reserved=0
swapped_sum=""
smoke_started=0
smoke_ok=0
install_log=""

die() { echo "release_install: $*" >&2; exit 1; }

# An unknown argument (--help, --dry-run) must never fall through to a real
# smoke and install.
if [ "$#" -gt 0 ] && [ "$1" != "--selftest-config" ] && [ "$1" != "--selftest-duplicates" ] \
  && [ "$1" != "--selftest-clipath" ]; then
  die "unknown argument '$1': this script takes no arguments (see the comment at the top)"
fi

lsregister=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
if [ "${1:-}" = "--selftest-duplicates" ]; then lsregister="${ONOATS_LSREGISTER:-$lsregister}"; fi
install_dir="${ONOATS_INSTALL_DIR:-$HOME/Applications}"

defaults_tool=/usr/bin/defaults
if [ "${1:-}" = "--selftest-clipath" ]; then
  defaults_tool="${ONOATS_DEFAULTS:?the self-test needs a stand-in for defaults}"
elif [ -n "${ONOATS_DEFAULTS:-}" ]; then
  die "ONOATS_DEFAULTS is for --selftest-clipath only"
fi
bundle_id=net.varunsingh.onoats
canonical_cli="$HOME/.local/bin/onoats"
cli_path_before="" # the state to put back: "unset" or "empty"; "" when nothing was written

# Prints "unset", "empty" or "set:<value>". `export` tells an unset key from a failed
# read, which `defaults read` does only in words that differ between macOS versions.
read_cli_path() {
  local plist
  plist=$("$defaults_tool" export "$bundle_id" -) || return 1
  printf '%s' "$plist" | python3 -I -c '
import plistlib, sys
value = plistlib.loads(sys.stdin.buffer.read()).get("cliPath")
if value is not None and not isinstance(value, str):
    sys.exit("cliPath is not text")
print("unset" if value is None else "set:" + value if value else "empty")'
}

ensure_cli_path() {
  local found value
  found=$(read_cli_path) || die "could not read the app's cliPath default"
  case "$found" in
    unset | empty)
      # Before the write: a signal during it must put the old state back.
      cli_path_before="$found"
      "$defaults_tool" write "$bundle_id" cliPath -string "$canonical_cli"
      echo "cliPath -> $canonical_cli (it was $found)" ;;
    set:*)
      value="${found#set:}"
      # The app expands a leading "~/" and nothing else of interest here.
      case "$value" in "~/"*) value="$HOME/${value#"~/"}" ;; esac
      [ "$value" = "$canonical_cli" ] || die "the app's cliPath is $value, but this release is tested with $canonical_cli. Point cliPath at it, or remove it with: defaults delete $bundle_id cliPath" ;;
    *) die "could not read the app's cliPath default" ;;
  esac
}

restore_cli_path() {
  [ -n "$cli_path_before" ] || return 0
  # Only our own value: a path that somebody set meanwhile stays.
  if [ "$(read_cli_path)" = "set:$canonical_cli" ]; then
    if [ "$cli_path_before" = empty ]; then
      "$defaults_tool" write "$bundle_id" cliPath -string "" || return 1
    else
      "$defaults_tool" delete "$bundle_id" cliPath || return 1
    fi
    echo "cliPath restored ($cli_path_before)"
  fi
  cli_path_before=""
}

# Stale copies of the app (an old backup, a deleted worktree's build) stay
# registered with LaunchServices, and install-staged refuses while any other
# copy is registered. Unregistering only edits the LaunchServices database;
# no file is touched. Never the staged bundle or the install destination.
duplicate_paths() {
  python3 - "$script_dir" "$1" "$script_dir/Onoats.app" "$install_dir/Onoats.app" <<'PY'
import os, plistlib, sys

native, log = sys.argv[1], sys.argv[2]
sys.path.insert(0, native)
from release_identity import BUNDLE_ID

keep = {os.path.realpath(p) for p in sys.argv[3:]}
marker = "duplicate LaunchServices bundle registration: "


def ours(path):
    # A deleted build has no Info.plist to read and is the usual stale entry. A
    # path that still exists must be an Onoats bundle: the refusal is free text
    # and a directory name can contain ", /", so a token can be any path.
    if not os.path.lexists(path):
        return True
    try:
        with open(os.path.join(path, "Contents", "Info.plist"), "rb") as fh:
            return plistlib.load(fh).get("CFBundleIdentifier") == BUNDLE_ID
    except Exception:
        return False


def skip_reason(path):
    """Why `path` must not be unregistered, or None when it may be."""
    # Cheap string checks first: realpath() on a path holding a NUL raises.
    if os.path.normpath(path) != path:
        return "the path is not normalised"
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        return "the path holds a control character"
    real = os.path.realpath(path)
    # Neither the staged bundle, the install destination, nor anything in them.
    if any(real == k or real.startswith(k + "/") for k in keep):
        return "it is the staged bundle or the install destination"
    if not ours(path):
        return "it is an existing bundle that is not Onoats"
    return None


def wanted(path):
    # A token that is not an .app is a parse artifact of the free text: ignore it
    # quietly. A bundle-shaped one that is refused says why, so a retry that
    # never happens is not a silent one.
    if not path.endswith(".app"):
        return False
    why = skip_reason(path)
    if why is not None:
        print(
            "release_install: not unregistering %s: %s" % (ascii(path), why),
            file=sys.stderr,
        )
    return why is None


with open(log, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        if marker not in line:
            continue
        for part in line.split(marker, 1)[1].strip().split(", /"):
            path = part if part.startswith("/") else "/" + part
            if wanted(path):
                print(path)
PY
}

unregister_duplicates() {
  local path found=1
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    echo "unregistering stale LaunchServices copy (files untouched): $path"
    # </dev/null: the loop's stdin is the path list, which no tool may consume.
    "$lsregister" -u "$path" </dev/null || echo "release_install: lsregister -u failed for $path" >&2
    found=0
  done < <(duplicate_paths "$1")
  return "$found"
}

sum_file() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 < "$1" | cut -d' ' -f1
  else sha256sum < "$1" | cut -d' ' -f1; fi
}

# Section-aware edits of [storage].data_dir. The app reads that one key, so a
# data_dir line in another table must neither count nor be touched.
#   swap   PATH NEW            point [storage].data_dir at NEW
#   unswap PATH BACKUP NEW     put BACKUP's [storage].data_dir line back, only
#                              if the config still holds NEW there
# Both re-read the result (tomllib too where Python has it) and fail if the
# effective value is not the intended one.
edit_data_dir() {
  python3 - "$@" <<'PY'
import os, re, sys, tempfile

HEADER = re.compile(r'^\s*(\[\[?)\s*([A-Za-z0-9_."\' -]+?)\s*\]\]?\s*(#.*)?$')
KEY = re.compile(r'^(\s*data_dir\s*=\s*)')


def storage_lines(lines):
    section, hits = None, []
    for i, line in enumerate(lines):
        m = HEADER.match(line.rstrip("\r\n"))
        if m:
            section = m.group(2).replace(" ", "") if m.group(1) == "[" else None
        elif section == "storage" and KEY.match(line):
            hits.append(i)
    return hits


def one(lines, path):
    hits = storage_lines(lines)
    if len(hits) != 1:
        sys.exit("expected exactly one [storage] data_dir line in " + path)
    return hits[0]


def quoted(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def eol(line):
    return line[len(line.rstrip("\r\n")):]


def effective(text):
    try:
        import tomllib
    except ImportError:
        return None
    return tomllib.loads(text).get("storage", {}).get("data_dir")


def read_lines(name):
    # newline="" keeps CRLF as written, and TOML ends a line at LF only (not at
    # str.splitlines' extra separators), so every other line stays byte-identical.
    with open(name, encoding="utf-8", newline="") as fh:
        return re.findall(r"[^\n]*\n|[^\n]+", fh.read())


mode = sys.argv[1]
path = os.path.realpath(sys.argv[2])
lines = read_lines(path)
idx = one(lines, path)
if mode == "swap":
    new = sys.argv[3]
    lines[idx] = KEY.match(lines[idx]).group(1) + quoted(new) + eol(lines[idx])
    want = new
elif mode == "unswap":
    backup, smoke = os.path.realpath(sys.argv[3]), sys.argv[4]
    if quoted(smoke) not in lines[idx]:
        sys.exit("[storage] data_dir no longer names the smoke directory")
    blines = read_lines(backup)
    orig = blines[one(blines, backup)]
    lines[idx] = orig if eol(orig) else orig + eol(lines[idx])
    want = effective("".join(blines))
else:
    sys.exit("bad mode " + mode)
out = "".join(lines)
got = effective(out)
if got is not None and got != want:
    sys.exit("effective [storage].data_dir is %r, expected %r" % (got, want))
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
    fh.write(out)
os.chmod(tmp, os.stat(path).st_mode & 0o777)
os.replace(tmp, path)
PY
}

restore_config() {
  [ "$config_swapped" = 1 ] || return 0
  if [ "$(sum_file "$config")" = "$swapped_sum" ]; then
    cp -p "$backup" "$config" || { echo "release_install: FAILED to restore $config; backup kept at $backup" >&2; return 1; }
    cmp -s "$backup" "$config" || { echo "release_install: restored config differs from backup $backup" >&2; return 1; }
    echo "config restored: $config"
  else
    # Settings or an editor changed the file while the smoke ran: keep that
    # edit and put back only the one line this script changed.
    if edit_data_dir unswap "$config" "$backup" "$smoke_dir"; then
      echo "config restored: $config (edits made during the smoke were kept; only data_dir was put back)"
    else
      echo "release_install: $config changed during the smoke and data_dir could not be put back. Your original is kept at $backup; fix data_dir by hand." >&2
      return 1
    fi
  fi
  rm -f -- "$backup"
  config_swapped=0
}

cleanup() {
  local rc=$?
  # Ignore, not reset: a second Ctrl-C during the restore must not kill it.
  # Ignore BEFORE dropping the EXIT trap: a signal in between would re-run
  # `exit` with no EXIT trap left and skip the restore.
  trap '' INT TERM HUP
  trap - EXIT
  restore_config || rc=1
  restore_cli_path || { echo "release_install: could not restore the app's cliPath default; it was $cli_path_before" >&2; rc=1; }
  [ -z "$install_log" ] || rm -f -- "$install_log"
  # We own the backup file from reservation to restore. config_swapped is set
  # before the first edit and cleared only by a finished restore, so 0 here
  # means the config was never edited (or is already put back): drop the
  # backup, including a partial or just-copied one a signal or a failed copy
  # left behind, which would otherwise refuse every later run.
  if [ "$backup_reserved" = 1 ] && [ "$config_swapped" = 0 ]; then rm -f -- "$backup"; fi
  if [ -n "$smoke_dir" ] && [ -d "$smoke_dir" ]; then
    if [ "$smoke_started" = 1 ] && [ "$smoke_ok" != 1 ]; then
      # An unfinished smoke can leave a recorder running here (its transcript,
      # control socket, pid and lock): never delete a live recorder's files.
      echo "release_install: smoke directory kept: $smoke_dir (the smoke did not finish; delete it once no Onoats is running)" >&2
    else
      case "$smoke_dir" in "$HOME"/onoats-smoke.*) rm -rf -- "$smoke_dir" ;; esac
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

swap_config() {
  [ -f "$config" ] || die "no config at $config"
  case "$HOME" in /*) ;; *) die "HOME must be absolute" ;; esac
  # Reserve the backup exclusively (noclobber) BEFORE anything else: of two
  # concurrent runs exactly one gets it, and it is held until the restore.
  if ! ( umask 077; set -C; : > "$backup" ) 2>/dev/null; then
    die "$backup already exists: a previous or concurrent run owns it. Compare it with $config, restore by hand, delete the backup, then retry."
  fi
  backup_reserved=1
  smoke_dir=$(mktemp -d "$HOME/onoats-smoke.XXXXXX")
  [ "$(( $(printf %s "$smoke_dir" | wc -c) ))" -le 75 ] || die "smoke directory path longer than 75 bytes (control socket limit): $smoke_dir"
  cp -p "$config" "$backup"
  cmp -s "$config" "$backup" || die "backup copy of $config does not match it"
  config_swapped=1
  swapped_sum=$(sum_file "$config")
  edit_data_dir swap "$config" "$smoke_dir"
  swapped_sum=$(sum_file "$config")
  echo "config data_dir -> $smoke_dir (backup: $backup)"
}

if [ "${1:-}" = "--selftest-duplicates" ]; then
  unregister_duplicates "${2:?log file}" || echo "NO_DUPLICATES"
  exit 0
fi

if [ "${1:-}" = "--selftest-clipath" ]; then
  ensure_cli_path
  echo "SELFTEST_CLIPATH"
  if [ "${2:-}" = "hold" ]; then read -r _ || true; fi
  if [ "${2:-}" = "fail" ]; then exit 3; fi
  cli_path_before=""
  exit 0
fi

if [ "${1:-}" = "--selftest-config" ]; then
  swap_config
  grep -q "^data_dir *= *\"$smoke_dir\"" "$config" || die "selftest: data_dir not swapped"
  echo "SELFTEST_SWAPPED"
  if [ "${2:-}" = "hold" ]; then
    smoke_started=1
    read -r _ || true
    # SELFTEST_EDIT: simulate Settings editing another key mid-smoke
    if [ "${3:-}" = "edit" ]; then printf '[extra]\nkey = 1\n' >> "$config"; fi
    smoke_ok=1
  fi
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

ensure_cli_path

# ---- smoke (config swapped only for this block) -------------------------
swap_config
echo "Speak when the smoke prompts."
smoke_started=1
python3 "$script_dir/installed_recording_smoke.py" \
  --app "$app" --data-dir "$smoke_dir" \
  --release-identity "$identity" --smoke-receipt "$receipt"
smoke_ok=1
restore_config

# ---- install ------------------------------------------------------------
echo "Installing with no rollback record (ONOATS_INSTALL_ROLLBACK_APPROVED=0): a previous record is removed and 'make -C native rollback' will not restore the app this replaces."
run_install() {
  ONOATS_INSTALL_EXPECTED_IDENTITY="$tree_hash" \
    ONOATS_INSTALL_RELEASE_IDENTITY="$identity" \
    ONOATS_INSTALL_SMOKE_RECEIPT="$receipt" \
    ONOATS_INSTALL_ROLLBACK_APPROVED=0 \
    make -C "$script_dir" install-staged
}
install_log=$(mktemp "${TMPDIR:-/tmp}/onoats-install.XXXXXX")
install_rc=0
run_install 2>&1 | tee "$install_log" || install_rc=$?
if [ "$install_rc" -ne 0 ]; then
  # Retry once, and only for the duplicate-registration refusal; any other
  # failure ends here with make's own status (2 for any failed recipe).
  unregister_duplicates "$install_log" || exit "$install_rc"
  run_install
fi
cli_path_before="" # installed: keep it
echo "installed Onoats $version (build $build). Open $install_dir/Onoats.app."
