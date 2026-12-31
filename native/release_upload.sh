#!/bin/bash
# Build or resume the signed DMG, checksum and Sparkle appcast for a GitHub draft.
set -euo pipefail
umask 077

usage="usage: release_upload.sh [--selftest] vX.Y.Z [--resume DIR] [--dry-run]"
die() { echo "release_upload: $*" >&2; exit 1; }
selftest=0
if [ "${1:-}" = "--selftest" ]; then selftest=1; shift; fi
[ "$#" -ge 1 ] || die "missing tag; $usage"
case "$1" in --*) die "unknown argument '$1'; $usage" ;; esac
tag=$1
shift
dry_run=0
resume=""
if [ "${1:-}" = "--resume" ]; then
  [ "$#" -ge 2 ] && [ -n "$2" ] || die "resume needs a directory; $usage"
  resume=$2
  shift 2
fi
if [ "${1:-}" = "--dry-run" ]; then dry_run=1; shift; fi
[ "$#" = 0 ] || die "unknown argument '$1'; $usage"

PATH=/usr/bin:/bin
export PATH GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1 GIT_NO_REPLACE_OBJECTS=1
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GH_HOST GH_REPO CDPATH

script_dir=$(cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -P -- "$script_dir/.." && pwd -P)
helper="$script_dir/make_appcast.py"
account=onoats

codesign=/usr/bin/codesign
shasum=/usr/bin/shasum
git=/usr/bin/git
plistbuddy=/usr/libexec/PlistBuddy
hdiutil=/usr/bin/hdiutil
stat=/usr/bin/stat
python=/usr/bin/python3
builder="$script_dir/build_release_dmg.sh"
app="$script_dir/Onoats.app"
out_parent="${TMPDIR:-/tmp}"
gh=""
for candidate in /opt/homebrew/bin/gh /usr/local/bin/gh; do
  if [ -f "$candidate" ] && [ -x "$candidate" ]; then gh=$candidate; break; fi
done

work=""
asset_dir=""
mount_attempted=0
out_dir=""
upload_in_flight=0
keep_out=0

release() { TMPDIR="$work" "$python" -I "$helper" "$@"; }

mount_is_clear() {
  local device
  device=$("$stat" -f '%d' "$mountpoint") || return 1
  [ "$device" = "$unmounted_device" ]
}

detach_image() {
  mount_is_clear || "$hdiutil" detach "$mountpoint" >&2 || return 1
  mount_is_clear || return 1
  mount_attempted=0
}

has_builder_workspace() {
  local entry
  for entry in "$asset_dir"/.onoats-dmg.*; do
    if [ -e "$entry" ] || [ -L "$entry" ]; then return 0; fi
  done
  return 1
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$mount_attempted" = 1 ] && ! detach_image; then
    echo "release_upload: cannot confirm detach; kept workspace: $work" >&2
    [ "$rc" != 0 ] || rc=1
  fi
  if [ "$rc" != 0 ] && [ -n "$out_dir" ]; then
    if [ "$keep_out" = 0 ] && [ -z "$resume" ]; then
      /bin/rm -rf -- "$out_dir"
    else
      echo "release_upload: output directory kept: $out_dir" >&2
    fi
    if [ "$upload_in_flight" = 1 ]; then
      echo "release_upload: upload did not complete: inspect the draft before retrying" >&2
      release snapshot "$gh" "$tag" "$tag_commit" --resume --report >&2 ||
        echo "release_upload: could not list the draft assets" >&2
    fi
  fi
  if [ "$mount_attempted" = 0 ] && [ -n "$work" ]; then
    # A builder that could not detach leaves its mount under the snapshot.
    if [ -n "$asset_dir" ] && has_builder_workspace; then
      echo "release_upload: kept builder workspace under: $asset_dir" >&2
    else
      /bin/rm -rf -- "$work"
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

if [ "$selftest" = 1 ]; then
  for name in ONOATS_UPLOAD_CODESIGN ONOATS_UPLOAD_SHASUM ONOATS_UPLOAD_GIT \
    ONOATS_UPLOAD_PLISTBUDDY ONOATS_UPLOAD_APP ONOATS_UPLOAD_OUT \
    ONOATS_UPLOAD_BUILDER ONOATS_UPLOAD_HDIUTIL ONOATS_UPLOAD_STAT \
    ONOATS_UPLOAD_GENERATE_KEYS ONOATS_UPLOAD_SIGN_UPDATE; do
    [ -n "${!name:-}" ] || die "--selftest requires $name to be set"
  done
  [ -z "${ONOATS_UPLOAD_GH+set}" ] ||
    die "--selftest never accepts ONOATS_UPLOAD_GH: use the fake-gh fixture"
  out_parent=$(cd -P -- "$ONOATS_UPLOAD_OUT" 2>/dev/null && pwd -P) ||
    die "ONOATS_UPLOAD_OUT is not an existing directory"
  gh="${out_parent%/*}/fake-gh"
  [ ! -L "$gh" ] && [ -f "$gh" ] && [ -x "$gh" ] ||
    die "--selftest needs a regular executable fake-gh next to ONOATS_UPLOAD_OUT"
  codesign=$ONOATS_UPLOAD_CODESIGN
  shasum=$ONOATS_UPLOAD_SHASUM
  git=${ONOATS_UPLOAD_GIT:?}
  plistbuddy=$ONOATS_UPLOAD_PLISTBUDDY
  builder=$ONOATS_UPLOAD_BUILDER
  hdiutil=$ONOATS_UPLOAD_HDIUTIL
  stat=$ONOATS_UPLOAD_STAT
  generate_keys=$ONOATS_UPLOAD_GENERATE_KEYS
  sign_update=$ONOATS_UPLOAD_SIGN_UPDATE
  app=$ONOATS_UPLOAD_APP
fi

# Gate 1: the tag shape.
tag_re='^v[0-9]+\.[0-9]+\.[0-9]+$'
[[ $tag =~ $tag_re ]] || die "gate 1: '$tag' is not a release tag (expected vX.Y.Z)"
version=${tag#v}
dmg_name="Onoats-$version.dmg"
sum_name="$dmg_name.sha256"
appcast_name=appcast.xml

# Gate 2: trusted executable paths and the pinned Sparkle archive.
for tool in "$codesign" "$shasum" "$git" "$plistbuddy" "$builder" "$hdiutil" "$stat" "$python" /usr/bin/tar "$gh"; do
  [[ "$tool" = /* && -f "$tool" && -x "$tool" ]] ||
    die "gate 2: tool not found or not executable: ${tool:-gh}"
done
[ -f "$helper" ] || die "gate 2: cannot read appcast helper"
work=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/onoats-upload-work.XXXXXX")
read -r sparkle_version sparkle_hash extra < "$script_dir/sparkle-pin.txt" ||
  die "gate 2: cannot read native/sparkle-pin.txt"
[[ "$sparkle_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$sparkle_hash" =~ ^[0-9a-f]{64}$ && -z "$extra" ]] ||
  die "gate 2: invalid Sparkle pin"
if [ "$selftest" = 0 ]; then
  archive="$script_dir/build/sparkle-$sparkle_version/Sparkle.tar.xz"
  [ -f "$archive" ] && [ ! -L "$archive" ] ||
    die "gate 2: pinned Sparkle archive missing; run make -C native fetch-sparkle"
  /bin/cp "$archive" "$work/Sparkle.tar.xz"
  actual_hash=$("$shasum" -a 256 < "$work/Sparkle.tar.xz") ||
    die "gate 2: cannot hash Sparkle archive"
  [ "${actual_hash%% *}" = "$sparkle_hash" ] || die "gate 2: Sparkle archive digest mismatch"
  /usr/bin/tar -xJf "$work/Sparkle.tar.xz" -C "$work" ./bin/generate_keys ./bin/sign_update ./LICENSE ||
    die "gate 2: could not extract Sparkle signing tools"
  generate_keys="$work/bin/generate_keys"
  sign_update="$work/bin/sign_update"
fi
for tool in "$generate_keys" "$sign_update"; do
  [[ "$tool" = /* && -f "$tool" && ! -L "$tool" && -x "$tool" ]] ||
    die "gate 2: pinned Sparkle tool not executable: $tool"
done

# Gate 3: the built app exists and is the tag's version.
[ -d "$app" ] || die "gate 3: native/Onoats.app not found ($app): run make -C native rebuild"
[ -f "$app/Contents/Info.plist" ] || die "gate 3: $app has no Contents/Info.plist"
app_version=$("$plistbuddy" -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist" 2>/dev/null) ||
  die "gate 3: $app/Contents/Info.plist has no CFBundleShortVersionString"
[ "$app_version" = "$version" ] ||
  die "gate 3: the app is version '$app_version' but the tag is $tag: rebuild at the tag"
seam=0
LC_ALL=C grep -rqF ONOATS_INSTALL_FIND_LINKS "$app/Contents/MacOS" || seam=$?
[ "$seam" -ne 0 ] || die "gate 3: the app was built with DEBUG_INSTALLER=1: run make -C native rebuild"
[ "$seam" -eq 1 ] || die "gate 3: cannot read $app/Contents/MacOS"
# The signature covers what is there, so it does not notice a file that never was.
for part in MacOS/Onoats MacOS/onoats-capturer Helpers/uv Resources/requirements-runtime.txt \
  Resources/requirements-whisper.txt Resources/runtime-sdist-allow.txt Resources/runtime-build-constraints.txt; do
  if [ ! -f "$app/Contents/$part" ] || [ ! -s "$app/Contents/$part" ]; then
    die "gate 3: $app/Contents/$part is missing or empty: run make -C native rebuild"
  fi
  # A package list from before the tag would install other packages. Gate 4 then shows
  # that these files are the tag's.
  case "$part" in
    Resources/*)
      /usr/bin/cmp -s "$app/Contents/$part" "$repo_root/native/${part#Resources/}" ||
        die "gate 3: $app/Contents/$part differs from native/${part#Resources/}: run make -C native rebuild"
      ;;
  esac
done

license="$app/Contents/Resources/Sparkle-LICENSE.txt"
[ -f "$license" ] && [ ! -L "$license" ] && [ -s "$license" ] ||
  die "gate 3: $license is missing or empty: run make -C native rebuild"
if [ "$selftest" = 0 ]; then
  /usr/bin/cmp -s "$license" "$work/LICENSE" ||
    die "gate 3: the Sparkle license differs from the pinned archive"
fi

# Gate 4: the clean checkout is exactly the GitHub tag on merged main.
tag_commit=$(release target "$git" "$repo_root" "$tag") ||
  die "gate 4: release target verification failed"
tagged_plist="$work/Info.plist"
"$git" -C "$repo_root" show "$tag_commit:native/onoats-menubar/Info.plist" > "$tagged_plist" ||
  die "gate 4: cannot read the tagged Info.plist"

# Gate 5: the signature verifies.
"$codesign" --verify --deep --strict "$app" || die "gate 5: codesign --verify --deep --strict failed on $app"

# Still gate 5: the uv inside, which runs only now that its signature is known to be good.
# Signing changes its bytes, so the pinned checksum cannot be compared.
read -r uv_pin _ < "$repo_root/native/uv-pin.txt" || die "gate 5: cannot read native/uv-pin.txt"
uv_line=$(/usr/bin/env -i PATH="$PATH" HOME=/var/empty "$app/Contents/Helpers/uv" --version) ||
  die "gate 5: the app's uv does not run"
case "$uv_line" in
  "uv $uv_pin" | "uv $uv_pin "*) ;;
  *) die "gate 5: the app holds '$uv_line', but native/uv-pin.txt says $uv_pin: run make -C native rebuild" ;;
esac

# Gate 6: the designated requirement is the pinned one, byte for byte.
check_requirement() {
  local subject=$1
  local req_file="$repo_root/native/release-requirement.txt"
  req_out=$("$codesign" -dr - "$subject" 2>&1) || die "gate 6: codesign -dr - failed on $subject"
  req_count=0
  app_req=""
  req_lines=""
  while IFS= read -r line; do
    case "$line" in
      "designated => "*)
        req_count=$((req_count + 1))
        if [ "$req_count" -eq 1 ]; then app_req=$line; fi
        req_lines="$req_lines
    $line"
        ;;
    esac
  done <<< "$req_out"
  [ -f "$req_file" ] || die "gate 6: $req_file is missing.
  app:  $app_req"
  req_content=""
  # With -d '' read succeeds only when it meets a NUL byte; a clean file ends at EOF and fails.
  if IFS= read -r -d '' req_content < "$req_file"; then
    die "gate 6: $req_file holds a NUL byte.
  app:  $app_req"
  fi
  [ "$req_count" -eq 1 ] ||
    die "gate 6: codesign -dr - printed $req_count 'designated =>' lines, expected exactly one.
  app lines:$req_lines
  file: $req_content"
  want_content="$app_req"$'\n'
  [ "$req_content" = "$want_content" ] ||
    die "gate 6: the app's designated requirement differs from native/release-requirement.txt (the file must be that one line plus a single LF).
  app:  $app_req
  file: $req_content"

}
check_requirement "$app"

# Verify source identity, the committed settings and the release Keychain account.
bundle_key() {
  "$codesign" --verify --deep --strict "$1/Contents/Frameworks/Sparkle.framework" ||
    die "gate 5: Sparkle framework signature failed"
  release bundle "$1" "$tag" "$tagged_plist" "$sparkle_version"
}
app_key=$(bundle_key "$app") || die "gate 5: app updater identity verification failed"
account_key=$("$generate_keys" --account "$account" -p 2>/dev/null) ||
  die "gate 5: cannot read the Sparkle public key for the onoats account"
[ "$app_key" = "$account_key" ] ||
  die "gate 5: app Sparkle public key differs from the onoats account"

# Gate 7: canonical, authenticated draft and asset identities.
"$gh" auth status --hostname github.com || die "gate 7: gh is not logged in to github.com"
resume_arg=()
if [ -n "$resume" ]; then resume_arg=(--resume); fi
draft_id=$(release snapshot "$gh" "$tag" "$tag_commit" ${resume_arg[@]+"${resume_arg[@]}"}) ||
  die "gate 7: could not verify the draft release $tag"

read_cdhash() {
  local out value
  out=$("$codesign" -dvvv "$1" 2>&1) || die "codesign -dvvv failed on $1"
  value=$(printf '%s\n' "$out" | /usr/bin/sed -n 's/^CDHash=//p')
  [[ $value =~ ^[0-9a-f]{40}$ ]] || die "expected one valid CDHash from codesign for $1"
  printf '%s\n' "$value"
}

app_cdhash=$(read_cdhash "$app")
# All validation and uploads use the same private files, even if retained
# originals are replaced while this process runs.
asset_dir="$work/assets"
/bin/mkdir "$asset_dir"
dmg_path="$asset_dir/$dmg_name"
sum_path="$asset_dir/$sum_name"
appcast_path="$asset_dir/$appcast_name"
if [ -n "$resume" ]; then
  out_dir=$(cd -P -- "$resume" && pwd -P) || die "resume directory does not exist"
  release copy-assets "$tag" "$out_dir" "$asset_dir" || die "cannot snapshot retained assets"
else
  "$builder" "$app" "$dmg_path" >/dev/null || die "DMG build and round-trip verification failed"
fi
[ -f "$dmg_path" ] && [ ! -L "$dmg_path" ] && [ -s "$dmg_path" ] ||
  die "missing regular DMG: $dmg_path"

verify_outputs() {
  local signature
  signature=$(release verify "$tag" "$1" "$dmg_path" "$sum_path" "$appcast_path") ||
    die "retained appcast or DMG checksum verification failed"
  "$sign_update" --account "$account" --verify "$dmg_path" "$signature" >/dev/null 2>&1 ||
    die "DMG signature verification failed for the onoats account"
}

# Authenticate a retained image before handing it to the disk-image service.
# The source app's version metadata already matches the tagged Info.plist.
if [ -n "$resume" ]; then verify_outputs "$app"; fi

# Reopen the private image read-only and check the mounted production identity.
mountpoint="$work/mount"
/bin/mkdir "$mountpoint"
unmounted_device=$("$stat" -f '%d' "$mountpoint") || die "cannot identify private mount point"
[[ "$unmounted_device" =~ ^[0-9]+$ ]] || die "invalid device number for private mount point"
mount_attempted=1
"$hdiutil" attach -readonly -nobrowse -noautoopen -mountpoint "$mountpoint" "$dmg_path" >/dev/null ||
  die "cannot mount DMG"
mounted_device=$("$stat" -f '%d' "$mountpoint") || die "cannot identify mounted DMG"
[[ "$mounted_device" =~ ^[0-9]+$ && "$mounted_device" != "$unmounted_device" ]] ||
  die "DMG did not mount at the requested path"
(
  shopt -s dotglob nullglob
  for entry in "$mountpoint"/*; do
    case "${entry##*/}" in
      Onoats.app|Applications|.DS_Store) ;;
      *) die "unexpected image entry: ${entry##*/}" ;;
    esac
  done
)
copy="$mountpoint/Onoats.app"
[ -d "$copy" ] && [ ! -L "$copy" ] || die "mounted app must be a directory"
[ -f "$mountpoint/.DS_Store" ] && [ ! -L "$mountpoint/.DS_Store" ] ||
  die "mounted Finder layout is missing or is not a regular file"
/usr/bin/cmp -s "$script_dir/dmg/DS_Store" "$mountpoint/.DS_Store" ||
  die "mounted Finder layout differs"
[ -L "$mountpoint/Applications" ] &&
  [ "$(/usr/bin/readlink "$mountpoint/Applications")" = /Applications ] ||
  die "mounted Applications link must point to /Applications"
appledouble=$(/usr/bin/find "$copy" \( -name '._*' -o -name __MACOSX \) -print -quit) ||
  die "cannot inspect mounted app for AppleDouble entries"
[ -z "$appledouble" ] || die "mounted app contains an AppleDouble entry"
"$codesign" --verify --deep --strict "$copy" || die "mounted app signature failed"
check_requirement "$copy"
mounted_key=$(bundle_key "$copy") || die "mounted app updater identity verification failed"
[ "$mounted_key" = "$account_key" ] || die "mounted app Sparkle public key differs from onoats account"
[ "$(read_cdhash "$copy")" = "$app_cdhash" ] || die "mounted app CDHash differs from built app"

if [ -z "$resume" ]; then
  (cd "$asset_dir" && "$shasum" -a 256 "$dmg_name") > "$sum_path" ||
    die "could not write the DMG checksum"
  signature=$("$sign_update" --account "$account" -p "$dmg_path" 2>/dev/null) ||
    die "could not sign the DMG with the onoats account"
  release write "$tag" "$copy" "$dmg_path" "$sum_path" "$appcast_path" --signature "$signature" ||
    die "appcast generation or readback failed"
  verify_outputs "$copy"
fi
detach_image || die "DMG detach failed"

[ "$(release target "$git" "$repo_root" "$tag")" = "$tag_commit" ] ||
  die "gate 4: release target changed during packaging"

upload_state=$(release upload "$gh" "$tag" "$tag_commit" "$draft_id" "$asset_dir" \
  ${resume_arg[@]+"${resume_arg[@]}"} --dry-run) || die "draft upload verification failed"
if [ -z "$resume" ]; then
  out_dir=$(/usr/bin/mktemp -d "$out_parent/onoats-upload.XXXXXX")
  release copy-assets "$tag" "$asset_dir" "$out_dir" || die "cannot retain verified assets"
  keep_out=1
fi
read -r sha_hex _ < "$sum_path"
printf 'DMG: %s\nchecksum: %s\nappcast: %s\nsha256: %s\ncdhash: %s\nrequirement: %s\noutput directory: %s\n' \
  "$out_dir/$dmg_name" "$out_dir/$sum_name" "$out_dir/$appcast_name" "$sha_hex" "$app_cdhash" \
  "$(/bin/cat "$script_dir/release-requirement.txt")" "$out_dir"

if [ "$dry_run" = 1 ]; then
  echo "release_upload: dry run: all gates passed, nothing uploaded"
  exit 0
fi

# Give each network write its own foreground command. Bash can observe a
# signal between commands and report which exact assets GitHub received.
upload_in_flight=1
for name in "$dmg_name" "$sum_name" "$appcast_name"; do
  upload_state=$(release upload "$gh" "$tag" "$tag_commit" "$draft_id" "$asset_dir" \
    ${resume_arg[@]+"${resume_arg[@]}"} --asset "$name" --expected "$upload_state") ||
    die "draft upload failed for $name"
  resume_arg=(--resume)
done
upload_in_flight=0
echo "release_upload: all three verified assets are on the draft $tag"
