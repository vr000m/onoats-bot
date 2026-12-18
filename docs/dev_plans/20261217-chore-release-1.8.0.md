# Prepare Onoats 1.8.0

**Branch:** `chore/release-1.8.0`
**Status:** Implemented and verified locally
**Component:** release

## Scope

Consolidate the Unreleased changelog under one heading per change type and move the entries to 1.8.0. Synchronise the Python project, lockfile and app bundle versions. Increment the macOS build number from 2 to 3 and document that release step.

## Verification

- All Unreleased bullet lines were preserved, and the previous releases are byte-identical. The three version surfaces agree on 1.8.0, the bundle shows build 3, and the lockfile changes only the project version.
- The full Python 3.13 suite with the macOS and diarization extras passed (10,783 passed, 4 skipped). The focused release metadata checks passed with build 3 (29 tests). Ruff and the site and review-marker checks passed.
- Run the repository release check from the clean release commit.
- Merge the release PR before checking the eventual tag target. Release notes and publication follow the existing release workflow.
