#!/usr/bin/env bash
# Pre-tag release gate: for a given vX.Y.Z, assert the target commit agrees
# on the version everywhere a version lives. Run before pushing ANY release
# tag (release plan Phases 2 and 10):
#
#   scripts/release_check.sh v0.9.0 [commit-ish]   # default commit: HEAD
#
# Checks 1-4 read <commit-ish> (not the working tree):
#   1. pyproject.toml  [project] version == X.Y.Z
#   2. uv.lock         onoats package entry version == X.Y.Z
#   3. Info.plist      CFBundleShortVersionString == X.Y.Z (menu-bar app)
#   4. CHANGELOG.md    has a "## [X.Y.Z] - YYYY-MM-DD" entry
#   5. mlx_audio diarization contract (working tree, `--extra diarization`):
#      tests/test_diarization_contract.py, hard-fail (not skip) if the
#      optional dep is missing or drifted (ONOATS_REQUIRE_DIARIZATION_CONTRACT=1).
#      Because it runs the working tree, it FAILS unless HEAD is <commit-ish>
#      and the tree is clean: run the script from a clean checkout of it.
#      The weights-dependent contract tests still SKIP when the model is not
#      in the local HF cache, even under ONOATS_REQUIRE_DIARIZATION_CONTRACT=1
#      (deliberate waiver: nothing downloads in a test; see AGENTS.md Review
#      Checklist), so pre-cache the weights on the release machine:
#        hf download mlx-community/Nemotron-3-Diarization
#   6. native capturer heartbeat contract (working tree, macOS only):
#      native/test_capturer_watchdog.sh, including a real FrameChunker child
#      stopped and resumed across both sides of the 2 s threshold.
#   7. the app's default runtime (working tree, macOS only): the wheel built
#      here, installed as the app installs it (pinned uv, hashed requirements,
#      no extras), imports every onoats module except the Whisper add-on's.
#      Needs the network: uv's cache starts empty, because a cached docopt
#      build would hide a wrong setuptools pin.
set -euo pipefail

tag="${1:?usage: release_check.sh vX.Y.Z [commit-ish]}"
commit="${2:-HEAD}"

if [[ "$tag" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
    version="${BASH_REMATCH[1]}"
else
    echo "FAIL: tag '$tag' is not of the form vX.Y.Z" >&2
    exit 1
fi

fail=0
check() { # <label> <expected-marker-found 0|1> <detail>
    if [ "$2" -eq 1 ]; then
        echo "ok:   $1"
    else
        echo "FAIL: $1 — $3" >&2
        fail=1
    fi
}

# Capture each file once; parsing a variable avoids SIGPIPE killing the
# `git show` pipeline under pipefail when a parser exits early.
fetch() {
    git show "${commit}:$1" || {
        echo "FAIL: $1 not readable at ${commit} — cannot verify release" >&2
        exit 1
    }
}
pyproject=$(fetch pyproject.toml)
lockfile=$(fetch uv.lock)
plist=$(fetch native/onoats-menubar/Info.plist)
changelog=$(fetch CHANGELOG.md)

py_ver=$(sed -n 's/^version = "\(.*\)"$/\1/p' <<<"$pyproject" | sed -n 1p)
check "pyproject.toml version == $version" \
    "$([ "$py_ver" = "$version" ] && echo 1 || echo 0)" \
    "found '$py_ver'"

lock_ver=$(awk '
    /^\[\[package\]\]$/ { found = 0 }
    /^name = "onoats"$/ { found = 1; next }
    found && /^version = / { gsub(/version = |"/, ""); print; exit }
' <<<"$lockfile")
check "uv.lock onoats version == $version" \
    "$([ "$lock_ver" = "$version" ] && echo 1 || echo 0)" \
    "found '$lock_ver'"

plist_ver=$(awk '/CFBundleShortVersionString/ { getline; gsub(/[ \t]*<\/?string>/, ""); print; exit }' <<<"$plist")
check "Info.plist CFBundleShortVersionString == $version" \
    "$([ "$plist_ver" = "$version" ] && echo 1 || echo 0)" \
    "found '$plist_ver'"

if grep -Eq "^## \[$(printf '%s' "$version" | sed 's/\./\\./g')\] - [0-9]{4}-[0-9]{2}-[0-9]{2}$" <<<"$changelog"; then
    check "CHANGELOG.md entry for $version" 1 ""
else
    check "CHANGELOG.md entry for $version" 0 "no '## [$version] - YYYY-MM-DD' heading"
fi

# Unlike checks 1-4 this runs against the working tree (it imports the
# installed mlx-audio), so it only vouches for <commit-ish> from a clean
# checkout of exactly that commit; anything else fails rather than passing
# on code that is not the one being tagged.
target_sha=$(git rev-parse --verify "${commit}^{commit}")
head_sha=$(git rev-parse --verify HEAD)
if [ "$head_sha" != "$target_sha" ]; then
    check "mlx_audio diarization contract" 0 "working tree HEAD ($head_sha) is not ${commit} ($target_sha); run release_check.sh from a clean checkout of ${commit}"
elif [ -n "$(git status --porcelain)" ]; then
    check "mlx_audio diarization contract" 0 "working tree is dirty; run release_check.sh from a clean checkout of ${commit}"
elif ONOATS_REQUIRE_DIARIZATION_CONTRACT=1 \
    uv run --extra diarization pytest tests/test_diarization_contract.py -q; then
    check "mlx_audio diarization contract" 1 ""
else
    check "mlx_audio diarization contract" 0 "tests/test_diarization_contract.py failed under ONOATS_REQUIRE_DIARIZATION_CONTRACT=1"
fi

# The native pacer and hard-exit contract can only compile and run on macOS.
# Like check 5, it vouches for the working tree and therefore refuses a dirty
# or different checkout instead of testing bytes other than <commit-ish>.
if [ "$head_sha" != "$target_sha" ]; then
    check "native capturer heartbeat contract" 0 "working tree HEAD ($head_sha) is not ${commit} ($target_sha); run release_check.sh from a clean checkout of ${commit}"
elif [ -n "$(git status --porcelain)" ]; then
    check "native capturer heartbeat contract" 0 "working tree is dirty; run release_check.sh from a clean checkout of ${commit}"
elif [ "$(uname -s)" != "Darwin" ]; then
    check "native capturer heartbeat contract" 0 "requires macOS to compile the Core Audio FrameChunker harness"
elif bash native/test_capturer_watchdog.sh; then
    check "native capturer heartbeat contract" 1 ""
else
    check "native capturer heartbeat contract" 0 "native/test_capturer_watchdog.sh failed"
fi

# In a subshell, so its EXIT trap removes the environment (about 1 GB) whatever ends it.
runtime_imports() (
    set -euo pipefail
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    root=$PWD
    make -C native fetch-uv
    uv="$root/native/build/uv-$(cut -d ' ' -f 1 native/uv-pin.txt)/uv"
    pinned_uv() {
        env -i HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" PATH=/usr/bin:/bin \
            UV_NO_CONFIG=1 UV_SYSTEM_CERTS=1 UV_CACHE_DIR="$work/cache" \
            UV_PYTHON_INSTALL_DIR="$work/python" "$uv" "$@"
    }
    pinned_uv build --wheel --out-dir "$work/dist" "$root"
    wheel="$work/dist/onoats-$version-py3-none-any.whl"
    [ -f "$wheel" ] || {
        echo "the wheel is not version $version: $(ls "$work/dist")" >&2
        exit 1
    }
    sdists=()
    while IFS= read -r name; do
        sdists+=(--no-binary "$name")
    done < native/runtime-sdist-allow.txt
    pinned_uv venv --python 3.12 --python-preference only-managed "$work/venv"
    pinned_uv pip install --python "$work/venv/bin/python" --require-hashes \
        --build-constraints native/runtime-build-constraints.txt \
        --only-binary :all: "${sdists[@]}" -r native/requirements-runtime.txt
    pinned_uv pip install --python "$work/venv/bin/python" --no-deps \
        --only-binary :all: "$wheel"
    # -I: neither the checkout nor PYTHONPATH may supply a module.
    cd "$work"
    "$work/venv/bin/python" -I "$root/scripts/check_runtime_imports.py"
)

if [ "$head_sha" != "$target_sha" ]; then
    check "default runtime imports" 0 "working tree HEAD ($head_sha) is not ${commit} ($target_sha); run release_check.sh from a clean checkout of ${commit}"
elif [ -n "$(git status --porcelain)" ]; then
    check "default runtime imports" 0 "working tree is dirty; run release_check.sh from a clean checkout of ${commit}"
elif [ "$(uname -s)" != "Darwin" ]; then
    check "default runtime imports" 0 "requires macOS: the runtime's packages are macOS wheels"
else
    # Not as an `if` condition: bash ignores `set -e` inside one, subshell included.
    set +e
    runtime_imports
    imports_rc=$?
    set -e
    check "default runtime imports" "$([ "$imports_rc" -eq 0 ] && echo 1 || echo 0)" \
        "the app's default set cannot import every onoats module (or could not be installed); see above"
fi

if [ "$fail" -ne 0 ]; then
    echo "release_check: NOT safe to tag $tag at $commit" >&2
    exit 1
fi
echo "release_check: $tag at $commit is consistent — safe to tag"
