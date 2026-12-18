# Show the compact recorder on onoats.dev

**Branch:** docs/site-compact-menubar

**Component:** site

**Status:** Implemented

## Scope

- Update the homepage recording and Settings figures from the signed app screenshots in PR #54. Match each image's dimensions and alt text to the new content.
- Add the recorder icon states, appearance choices, and Open at Login to the homepage copy.
- Name the new screenshots for the 1.7.2 build they show and validate their bytes against the canonical screenshots. Preserve the existing cached URLs.

## Verification

- [x] Site contracts and the Wrangler dry-run passed. All 360 site tests passed, and the full Python suite finished with 8,612 passed and 4 skipped.
- [x] Both figures loaded at their declared dimensions and fit the homepage at 320, 390, and 1280 pixels.
- [ ] Publish after the app and site changes are available from the install instructions on `main`.
