#!/bin/bash
# Record an observed draft smoke and publish only its independently verified draft.
set -euo pipefail
umask 077
PATH=/usr/bin:/bin
export PATH GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GH_HOST GH_REPO CDPATH

die() { echo "release_publish: $*" >&2; exit 1; }

script_dir=$(cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -P -- "$script_dir/.." && pwd -P)
git=/usr/bin/git
gh=""
if [ "${1:-}" = "--selftest" ]; then
  shift
  [ -z "${ONOATS_PUBLISH_GH+set}" ] || die "selftest uses the fake-gh fixture"
  [ -n "${ONOATS_PUBLISH_GIT:-}" ] && [ -n "${ONOATS_PUBLISH_OUT:-}" ] ||
    die "selftest needs ONOATS_PUBLISH_GIT and ONOATS_PUBLISH_OUT"
  git=$ONOATS_PUBLISH_GIT
  out=$(cd -P -- "$ONOATS_PUBLISH_OUT" && pwd -P) || die "selftest output must be a directory"
  gh="${out%/*}/fake-gh"
  [ ! -L "$gh" ] || die "selftest fake-gh must not be a symlink"
else
  for candidate in /opt/homebrew/bin/gh /usr/local/bin/gh; do
    if [ -f "$candidate" ] && [ -x "$candidate" ]; then gh=$candidate; break; fi
  done
fi
[ "$#" = 4 ] || die "usage: release_publish.sh vX.Y.Z RETAINED_DIR (--record RECEIPT | --publish RECEIPT)"
case "$3" in --record|--publish) ;; *) die "choose --record or --publish";; esac
for tool in "$git" "$gh" /usr/bin/python3; do
  [[ "$tool" = /* && -f "$tool" && -x "$tool" ]] ||
    die "tool not found or not executable: ${tool:-gh}"
done

exec /usr/bin/python3 -I "$script_dir/make_appcast.py" publish "$gh" "$git" "$repo_root" "$@"
