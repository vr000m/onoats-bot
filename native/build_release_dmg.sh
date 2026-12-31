#!/bin/bash
# Build a verified drag-to-Applications image from an already signed app.
set -euo pipefail
umask 077

die() { echo "build_release_dmg: $*" >&2; exit 1; }

codesign=/usr/bin/codesign
ditto=/usr/bin/ditto
hdiutil=/usr/bin/hdiutil
stat=/usr/bin/stat
xattr=/usr/bin/xattr
if [ "${1:-}" = "--selftest" ]; then
  shift
  codesign="${ONOATS_DMG_CODESIGN:?--selftest requires ONOATS_DMG_CODESIGN}"
  ditto="${ONOATS_DMG_DITTO:?--selftest requires ONOATS_DMG_DITTO}"
  hdiutil="${ONOATS_DMG_HDIUTIL:?--selftest requires ONOATS_DMG_HDIUTIL}"
  stat="${ONOATS_DMG_STAT:?--selftest requires ONOATS_DMG_STAT}"
  xattr="${ONOATS_DMG_XATTR:?--selftest requires ONOATS_DMG_XATTR}"
fi
[ "$#" -eq 2 ] || die "usage: build_release_dmg.sh /path/to/Onoats.app /path/to/Onoats-X.Y.Z.dmg"
for tool in "$codesign" "$ditto" "$hdiutil" "$stat" "$xattr"; do
  [[ "$tool" = /* && -f "$tool" && -x "$tool" ]] || die "tool is not executable: $tool"
done

app_arg=${1%/}
[[ -d "$app_arg" && ! -L "$app_arg" ]] || die "app must be a directory bundle"
app=$(cd -P -- "$app_arg" && pwd -P) || die "cannot resolve the app"
[[ "$2" = *.dmg ]] || die "output must have a .dmg extension"
out_dir=$(cd -P -- "$(/usr/bin/dirname -- "$2")" && pwd -P) || die "output directory must exist"
output="$out_dir/${2##*/}"
[[ ! -e "$output" && ! -L "$output" ]] || die "output already exists: $output"
case "$out_dir/" in
  "$app/"*) die "output must be outside the source app" ;;
esac

script_dir=$(cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
layout="$script_dir/dmg/DS_Store"
[[ -f "$layout" && ! -L "$layout" && -s "$layout" ]] || die "missing Finder layout: $layout"

cdhash() {
  local value
  value=$("$codesign" -dvvv "$1" 2>&1 | /usr/bin/sed -n 's/^CDHash=//p') ||
    die "cannot read app CDHash: $1"
  [[ "$value" =~ ^[0-9a-f]{40}$ ]] || die "invalid app CDHash: $1"
  printf '%s\n' "$value"
}

"$codesign" --verify --deep --strict "$app" || die "source app signature verification failed"
source_hash=$(cdhash "$app")

work=""
attach_attempted=0

mount_is_clear() {
  local device
  device=$("$stat" -f '%d' "$mountpoint") || return 1
  [ "$device" = "$unmounted_device" ]
}

detach_image() {
  mount_is_clear || "$hdiutil" detach "$mountpoint" >&2 || return 1
  mount_is_clear || return 1
  attach_attempted=0
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$attach_attempted" -eq 1 ] && ! detach_image; then
    echo "build_release_dmg: cannot confirm detach; kept workspace: $work" >&2
    [ "$rc" -ne 0 ] || rc=1
  elif [ -n "$work" ]; then
    /bin/rm -rf -- "$work"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# Keep the image on the output filesystem so the final link is atomic.
work=$(/usr/bin/mktemp -d "$out_dir/.onoats-dmg.XXXXXX")
stage="$work/stage"
mountpoint="$work/mount"
image="$work/Onoats.dmg"
/bin/mkdir "$stage" "$mountpoint"
unmounted_device=$("$stat" -f '%d' "$mountpoint") || die "cannot identify private mount point"
[[ "$unmounted_device" =~ ^[0-9]+$ ]] || die "invalid device number for private mount point"

"$ditto" --norsrc --noextattr --noqtn "$app" "$stage/Onoats.app" || die "app staging failed"
# APFS clones can carry attributes despite ditto's metadata flags. Clear only
# the staging tree, and act on symlinks themselves so their targets stay intact.
"$xattr" -crs "$stage/Onoats.app" || die "cannot clear staged app attributes"
/bin/ln -s /Applications "$stage/Applications"
/bin/cp "$layout" "$stage/.DS_Store"
"$hdiutil" create -quiet -volname Onoats -fs APFS -format ULFO -srcfolder "$stage" "$image" ||
  die "image creation failed"
[[ -f "$image" && ! -L "$image" && -s "$image" ]] || die "image creation produced no regular DMG"

attach_attempted=1
"$hdiutil" attach -readonly -nobrowse -noautoopen -mountpoint "$mountpoint" "$image" >/dev/null ||
  die "image attach failed"
mounted_device=$("$stat" -f '%d' "$mountpoint") || die "cannot identify mounted image"
[[ "$mounted_device" =~ ^[0-9]+$ && "$mounted_device" != "$unmounted_device" ]] ||
  die "image did not mount at the requested path"

shopt -s dotglob nullglob
for entry in "$mountpoint"/*; do
  case "${entry##*/}" in
    Onoats.app|Applications|.DS_Store) ;;
    *) die "unexpected image entry: ${entry##*/}" ;;
  esac
done
copy="$mountpoint/Onoats.app"
finder_layout="$mountpoint/.DS_Store"
applications="$mountpoint/Applications"
[[ -d "$copy" && ! -L "$copy" ]] || die "image must contain an Onoats.app directory"
[[ -f "$finder_layout" && ! -L "$finder_layout" ]] || die "image is missing a regular Finder layout"
/usr/bin/cmp -s "$layout" "$finder_layout" || die "image Finder layout differs"
[[ -L "$applications" && "$(/usr/bin/readlink "$applications")" = /Applications ]] ||
  die "image Applications link must point to /Applications"
appledouble=$(/usr/bin/find "$copy" \( -name '._*' -o -name __MACOSX \) -print -quit)
[ -z "$appledouble" ] || die "image contains an AppleDouble entry"
"$codesign" --verify --deep --strict "$copy" || die "mounted app signature verification failed"
[ "$(cdhash "$copy")" = "$source_hash" ] || die "mounted app CDHash differs from source app"

detach_image || die "image detach failed: $mountpoint"
/bin/link "$image" "$output" || die "cannot publish output: $output"
printf '%s\n' "$output"
