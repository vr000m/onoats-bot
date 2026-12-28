#!/bin/bash
# Stage the signed native/Onoats.app on a DRAFT GitHub release (native/README.md,
# "Publishing the signed build").
#
#   git switch --detach vX.Y.Z && make -C native rebuild
#   native/release_upload.sh vX.Y.Z --dry-run     # every gate, builds the zip, uploads nothing
#   native/release_upload.sh vX.Y.Z               # the same, then uploads the zip + .sha256
#
# Gates, cheapest first, each with its own message (nothing is uploaded before
# all pass): 1 tag shape, 2 tools resolve, 3 app version equals the tag, and the app
# has no DEBUG_INSTALLER seam, lacks no file and has the package lists of native/,
# 4 the tag is HEAD and the tree is clean, 5 codesign --verify and the pinned uv inside, 6 the designated
# requirement equals native/release-requirement.txt, 7 gh is logged in and the
# release is a draft holding neither asset. It then zips with ditto, unpacks the
# zip and re-verifies the copy (same cdhash, no AppleDouble entries), writes the
# checksum, re-checks the draft and uploads. It never overwrites an asset and never
# deletes a remote asset.
#
# Tools are called by absolute path with a script-set PATH; gh is found only in
# /opt/homebrew/bin or /usr/local/bin. `--selftest` (first argument only) is the
# one way to replace tools: tests/test_release_upload_script.py drives it.
set -euo pipefail

PATH=/usr/bin:/bin
export PATH
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GH_HOST GH_REPO CDPATH

case "$0" in */*) script_dir=$(cd "${0%/*}" && pwd) ;; *) script_dir=$(pwd) ;; esac
repo_root=$(cd "$script_dir/.." && pwd)

readonly repo_flag=github.com/vr000m/onoats-bot
# Held in one place: the tests run this exact text with real jq and the
# rehearsal runs it through the real gh (embedded gojq), so keep to constructs
# both implement.
readonly GATE7_FILTER='if .isDraft == true and (.assets | type == "array") and all(.assets[]; (.name | type) == "string") then .assets[].name else error("expected a draft release with assets metadata") end'

codesign=/usr/bin/codesign
ditto=/usr/bin/ditto
shasum=/usr/bin/shasum
git=/usr/bin/git
zipinfo=/usr/bin/zipinfo
plistbuddy=/usr/libexec/PlistBuddy
mktemp=/usr/bin/mktemp
rm=/bin/rm
gh=""
for candidate in /opt/homebrew/bin/gh /usr/local/bin/gh; do
  if [ -f "$candidate" ] && [ -x "$candidate" ]; then gh=$candidate; break; fi
done
app="$repo_root/native/Onoats.app"
out_parent="${TMPDIR:-/tmp}"

work=""
out_dir=""
keep_out=0
upload_started=0
upload_in_flight=0
selftest=0

die() { echo "release_upload: $*" >&2; exit 1; }

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "$work" ]; then "$rm" -rf -- "$work"; fi
  if [ "$upload_started" = 1 ]; then
    if [ "$rc" -ne 0 ] && [ -n "$out_dir" ]; then
      echo "release_upload: output directory kept: $out_dir" >&2
      if [ "$upload_in_flight" = 1 ]; then
        echo "release_upload: the upload was interrupted: inspect the draft release before retrying" >&2
      fi
    fi
  elif [ "$keep_out" != 1 ] && [ -n "$out_dir" ]; then
    "$rm" -rf -- "$out_dir"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

usage="usage: release_upload.sh [--selftest] vX.Y.Z [--dry-run]"
if [ "${1:-}" = "--selftest" ]; then selftest=1; shift; fi
[ "$#" -ge 1 ] || die "missing tag; $usage"
tag=$1
dry_run=0
case "$#" in
  1) ;;
  2) [ "$2" = "--dry-run" ] || die "unknown argument '$2'; $usage"; dry_run=1 ;;
  *) die "too many arguments; $usage" ;;
esac
case "$tag" in
  --*) die "unknown argument '$tag' (the tag comes first); $usage" ;;
esac

if [ "$selftest" = 1 ]; then
  for name in ONOATS_UPLOAD_CODESIGN ONOATS_UPLOAD_DITTO ONOATS_UPLOAD_SHASUM \
    ONOATS_UPLOAD_GIT ONOATS_UPLOAD_PLISTBUDDY ONOATS_UPLOAD_ZIPINFO \
    ONOATS_UPLOAD_APP ONOATS_UPLOAD_OUT; do
    [ -n "${!name:-}" ] || die "--selftest requires $name to be set"
  done
  if [ -n "${ONOATS_UPLOAD_GH+set}" ]; then
    die "--selftest never accepts ONOATS_UPLOAD_GH: gh comes only from the fake-gh fixture"
  fi
  out_parent=$(cd -P -- "$ONOATS_UPLOAD_OUT" 2>/dev/null && pwd -P) ||
    die "ONOATS_UPLOAD_OUT is not an existing directory: $ONOATS_UPLOAD_OUT"
  fixture_dir=${out_parent%/*}
  [ -n "$fixture_dir" ] || fixture_dir=/
  gh="$fixture_dir/fake-gh"
  if [ -L "$gh" ] || [ ! -f "$gh" ] || [ ! -x "$gh" ]; then
    die "--selftest needs a regular executable fake-gh next to ONOATS_UPLOAD_OUT: $gh"
  fi
  codesign=$ONOATS_UPLOAD_CODESIGN
  ditto=$ONOATS_UPLOAD_DITTO
  shasum=$ONOATS_UPLOAD_SHASUM
  git=$ONOATS_UPLOAD_GIT
  plistbuddy=$ONOATS_UPLOAD_PLISTBUDDY
  zipinfo=$ONOATS_UPLOAD_ZIPINFO
  app=$ONOATS_UPLOAD_APP
fi

# Gate 1: the tag shape.
tag_re='^v[0-9]+\.[0-9]+\.[0-9]+$'
[[ $tag =~ $tag_re ]] || die "gate 1: '$tag' is not a release tag (expected vX.Y.Z, e.g. v1.9.0)"
version=${tag#v}
zip_name="Onoats-$version.zip"
sum_name="$zip_name.sha256"

# Gate 2: every tool resolves to an executable file.
missing=""
for tool in "$codesign" "$ditto" "$shasum" "$git" "$zipinfo" "$plistbuddy" "$mktemp" "$rm"; do
  if [ ! -f "$tool" ] || [ ! -x "$tool" ]; then missing="$missing $tool"; fi
done
if [ -z "$gh" ] || [ ! -f "$gh" ] || [ ! -x "$gh" ]; then
  missing="$missing gh(/opt/homebrew/bin/gh or /usr/local/bin/gh)"
fi
[ -z "$missing" ] || die "gate 2: tool not found or not executable:$missing"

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

# Gate 4: the tag exists, HEAD is its commit, and the tree is clean.
tag_commit=$("$git" -C "$repo_root" rev-parse --verify --quiet "$tag^{commit}") ||
  die "gate 4: tag $tag does not exist in $repo_root"
head_commit=$("$git" -C "$repo_root" rev-parse HEAD) || die "gate 4: cannot read HEAD of $repo_root"
[ "$tag_commit" = "$head_commit" ] ||
  die "gate 4: HEAD ($head_commit) is not $tag ($tag_commit): git switch --detach $tag"
dirty=$("$git" -C "$repo_root" status --porcelain --untracked-files=all) ||
  die "gate 4: git status failed in $repo_root"
[ -z "$dirty" ] || die "gate 4: the working tree is not clean:
$dirty"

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
req_file="$repo_root/native/release-requirement.txt"
req_out=$("$codesign" -dr - "$app" 2>&1) || die "gate 6: codesign -dr - failed on $app"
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

# Gate 7: gh is logged in and the release is a draft holding neither asset.
ensure_work() {
  if [ -z "$work" ]; then work=$("$mktemp" -d "${TMPDIR:-/tmp}/onoats-upload-work.XXXXXX"); fi
}

list_err=""
asset_names=""
list_assets() {
  local rc=0 first=""
  ensure_work
  asset_names=$("$gh" release view "$tag" --repo "$repo_flag" --json isDraft,assets --jq "$GATE7_FILTER" 2>"$work/gh.err") || rc=$?
  if [ "$rc" -ne 0 ]; then
    IFS= read -r first < "$work/gh.err" || true
    list_err=$first
    return 1
  fi
  return 0
}

has_asset() {
  local line
  while IFS= read -r line; do
    if [ "$line" = "$1" ]; then return 0; fi
  done <<< "$asset_names"
  return 1
}

check_draft() {
  list_assets || die "could not verify the draft release $tag: $list_err"
  if has_asset "$zip_name"; then
    die "the draft release $tag already holds $zip_name: refusing to upload over it"
  fi
  if has_asset "$sum_name"; then
    die "the draft release $tag already holds $sum_name: refusing to upload over it"
  fi
}

"$gh" auth status --hostname github.com || die "gate 7: gh is not logged in to github.com: gh auth login"
check_draft

# Read a CDHash from codesign -dvvv; it must be 40 lowercase hex characters so
# two empty values can never compare equal.
read_cdhash() {
  local out line value="" hash_re='^[0-9a-f]{40}$'
  out=$("$codesign" -dvvv "$1" 2>&1) || die "codesign -dvvv failed on $1"
  while IFS= read -r line; do
    case "$line" in
      CDHash=*) value=${line#CDHash=}; break ;;
    esac
  done <<< "$out"
  [[ $value =~ $hash_re ]] || die "no valid CDHash (40 hex characters) in codesign -dvvv output for $1"
  cdhash_result=$value
}
cdhash_result=""

read_cdhash "$app"
app_cdhash=$cdhash_result

out_dir=$("$mktemp" -d "$out_parent/onoats-upload.XXXXXX")
zip_path="$out_dir/$zip_name"
sum_path="$out_dir/$sum_name"

"$ditto" -c -k --keepParent --norsrc --noextattr --noqtn "$app" "$zip_path" || die "ditto -c failed"

# Round trip: the zip must hold the bundle that was verified.
ensure_work
rt_dir=$("$mktemp" -d "$work/rt.XXXXXX")
"$ditto" -x -k "$zip_path" "$rt_dir" || die "ditto -x failed on $zip_path"
copy="$rt_dir/Onoats.app"
[ -d "$copy" ] || die "the zip does not unpack to a single Onoats.app"
"$codesign" --verify --deep --strict "$copy" || die "codesign --verify --deep --strict failed on the unpacked copy of the zip"
read_cdhash "$copy"
[ "$cdhash_result" = "$app_cdhash" ] ||
  die "the unpacked zip has cdhash $cdhash_result but the app has $app_cdhash"
"$zipinfo" -1 "$zip_path" > "$work/zip.list" || die "zipinfo -1 failed on $zip_path"
while IFS= read -r entry; do
  case "$entry" in
    __MACOSX | __MACOSX/* | */__MACOSX/* | ._* | */._*)
      die "the zip holds an AppleDouble entry: $entry"
      ;;
    Onoats.app | Onoats.app/*) ;;
    *)
      die "the zip holds an entry outside Onoats.app: $entry"
      ;;
  esac
done < "$work/zip.list"

# The checksum is written from the output directory so it names the file
# without a path and verifies wherever the pair is copied.
(cd "$out_dir" && "$shasum" -a 256 "$zip_name") > "$sum_path" || die "shasum -a 256 failed on $zip_path"
sha_line=""
IFS= read -r sha_line < "$sum_path" || true
sha_hex=${sha_line%% *}
sha_re='^[0-9a-f]{64}$'
[[ $sha_hex =~ $sha_re ]] || die "shasum wrote no 64-hex checksum for $zip_name"
(cd "$out_dir" && "$shasum" -a 256 -c "$sum_name" > /dev/null) || die "the checksum file does not verify the zip"

echo "zip: $zip_path"
echo "sha256: $sha_hex"
echo "cdhash: $app_cdhash"
echo "requirement: $app_req"
echo "output directory: $out_dir"

# The draft can change while the zip is built.
check_draft

if [ "$dry_run" = 1 ]; then
  keep_out=1
  echo "release_upload: dry run: all gates passed, nothing uploaded"
  exit 0
fi

upload_started=1
upload_in_flight=1
upload_rc=0
"$gh" release upload "$tag" "$zip_path" "$sum_path" --repo "$repo_flag" || upload_rc=$?
upload_in_flight=0
if [ "$upload_rc" -ne 0 ]; then
  echo "release_upload: gh release upload failed (exit $upload_rc)" >&2
  if list_assets; then
    for name in "$zip_name" "$sum_name"; do
      if has_asset "$name"; then
        echo "release_upload: $name is present on the draft" >&2
      else
        echo "release_upload: $name is not present on the draft" >&2
      fi
    done
  else
    echo "release_upload: could not list the draft ($list_err): inspect the draft release before retrying" >&2
  fi
  exit 1
fi
echo "release_upload: uploaded $zip_name and $sum_name to the draft $tag"
