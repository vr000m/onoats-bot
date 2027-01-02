# onoats native (macOS) — build + sign the PRODUCTION capturer into Onoats.app.
#
# The bundle is signed with the stable self-signed "Code Signing" cert and the
# net.varunsingh.onoats identifier — the SAME designated requirement the
# Pre-req spikes obtained the mic + system-audio TCC grants against, so the
# grants carry over (TCC keys on the DR: identifier + cert leaf, not cdhash).
# Never ship/benchmark the unsigned binary: unsigned, every
# AudioHardwareCreateProcessTap call blocks ~4 s in security verification.
#
# Targets:
#   make cert     create the self-signed "Code Signing" identity (once; scripted)
#   make build    compile build/onoats-capturer (unsigned; compile smoke only)
#   make app      assemble Onoats.app with the capturer at Contents/MacOS/
#   make fetch-uv download and verify the uv pinned in uv-pin.txt (`app` runs it;
#                 the first build per pinned version needs the network, or
#                 UV_TARBALL_URL=file:///path/to/uv-aarch64-apple-darwin.tar.gz)
#   make fetch-sparkle  download and verify the pinned Sparkle release archive
#   make sign     codesign Onoats.app + print the designated requirement
#   make dr       print ONLY the DR (byte-compare across rebuilds)
#   make cdhash   print the cdhash (expected to change every rebuild)
#   make rebuild  build + app + sign + dr in one go
#   make print-bin  print the signed capturer path (for ONOATS_CAPTURER_BIN)
#   make test-capturer-watchdog  run the native heartbeat + hard-exit harness
#   make install-cli  uv tool install --editable the repo → ~/.local/bin/onoats,
#                     and point the app's cliPath default at it
#                     (idempotent; re-run after dependency changes = the update;
#                      EXTRAS=macos,portaudio,diarization keeps all three extras)
#   make install  sign + install-cli + copy Onoats.app → ~/Applications
#                 (update = `git pull && make install`. TCC grants survive:
#                  they key on the DR — bundle id + cert — not path or cdhash.)
#   make setup    the one-command fresh-clone story: cert → install →
#                 `onoats init` (init only when no config.toml exists yet;
#                 cert is a no-op when the identity exists — make_cert.sh
#                 refuses to regenerate, which would invalidate TCC grants)
#   make setup-cli  CLI-only bootstrap (no app bundle): cert → build + sign
#                   the bare capturer → install-cli → `onoats init` (same
#                   cert/init idempotency as setup). Run sessions with
#                   AUDIO_SOURCE=socket + ONOATS_CAPTURER_BIN (printed at end).
#   make clean

# The staged installer accepts operator data only through ONOATS_INSTALL_*
# environment variables consumed directly by Python.  Reject command-line and
# override origins by NAME only, before any recipe can expand an operator value.
ifneq ($(filter app-tree-hash install-staged rollback,$(MAKECMDGOALS)),)
$(foreach input,ONOATS_INSTALL_APP ONOATS_INSTALL_DIR ONOATS_INSTALL_BACKUP_DIR ONOATS_INSTALL_ROLLBACK_RECORD ONOATS_INSTALL_EXPECTED_IDENTITY ONOATS_INSTALL_ROLLBACK_APPROVED ONOATS_INSTALL_BASELINE_DR_HASH ONOATS_INSTALL_BASELINE_CDHASH ONOATS_INSTALL_BUNDLE_ID ONOATS_INSTALL_RELEASE_IDENTITY ONOATS_INSTALL_SMOKE_RECEIPT,$(if $(or $(findstring command line,$(origin $(input))),$(findstring override,$(origin $(input)))),$(error staged-installer input $(input) must be supplied as an environment-prefix assignment),))
$(foreach legacy,APP APP_NAME INSTALL_DIR BACKUP_DIR ROLLBACK_RECORD STAGED_APP_TREE_HASH ROLLBACK_BASELINE_APPROVED ROLLBACK_BASELINE_DR_HASH ROLLBACK_BASELINE_CDHASH BUNDLE_ID,$(if $(or $(filter environment,$(origin $(legacy))),$(findstring command line,$(origin $(legacy))),$(findstring override,$(origin $(legacy)))),$(error legacy staged-installer variable $(legacy) is unsupported; use ONOATS_INSTALL_* environment variables),))
endif

# Not `uname -m` alone: in a terminal under Rosetta it says x86_64 on Apple Silicon.
ARCH      := $(if $(filter 1,$(shell sysctl -n hw.optional.arm64 2>/dev/null)),arm64,$(shell uname -m))
DEPLOY    := 14.4
IDENTITY  ?= Code Signing
BUNDLE_ID := net.varunsingh.onoats

SRC_DIR := onoats-capturer
SOURCES := $(wildcard $(SRC_DIR)/Sources/*.swift)

MENUBAR_SRC_DIR := onoats-menubar
MENUBAR_SOURCES := $(wildcard $(MENUBAR_SRC_DIR)/Sources/*.swift)
PLIST           := $(MENUBAR_SRC_DIR)/Info.plist
RESOURCE_DIR    := $(MENUBAR_SRC_DIR)/Resources
RESOURCE_NAMES  := Onoats.icns \
	OnoatsHeader.png OnoatsHeader@2x.png \
	OnoatsMenuBarTemplateIdle.png OnoatsMenuBarTemplateIdle@2x.png \
	OnoatsMenuBarTemplateRecording.png OnoatsMenuBarTemplateRecording@2x.png \
	OnoatsMenuBarTemplateWarning.png OnoatsMenuBarTemplateWarning@2x.png \
	OnoatsMenuBarTemplateBusy.png OnoatsMenuBarTemplateBusy@2x.png \
	OnoatsMenuBarTemplateFailed.png OnoatsMenuBarTemplateFailed@2x.png \
	requirements-runtime.txt requirements-whisper.txt \
	runtime-sdist-allow.txt runtime-build-constraints.txt Sparkle-LICENSE.txt

BUILD := build

# The uv that the app embeds and its installer copies out. uv-pin.txt is one line,
# "<version> <sha256 of the arm64 tarball>".
UV_VERSION     := $(shell awk 'NR == 1 { print $$1 }' uv-pin.txt 2>/dev/null)
UV_SHA256      := $(shell awk 'NR == 1 { print $$2 }' uv-pin.txt 2>/dev/null)
UV_TARBALL_URL ?= https://github.com/astral-sh/uv/releases/download/$(UV_VERSION)/uv-aarch64-apple-darwin.tar.gz
UV_DIR         := $(BUILD)/uv-$(UV_VERSION)

SPARKLE_VERSION     := $(shell awk 'NR == 1 { print $$1 }' sparkle-pin.txt 2>/dev/null)
SPARKLE_SHA256      := $(shell awk 'NR == 1 { print $$2 }' sparkle-pin.txt 2>/dev/null)
SPARKLE_TARBALL_URL ?= https://github.com/sparkle-project/Sparkle/releases/download/$(SPARKLE_VERSION)/Sparkle-$(SPARKLE_VERSION).tar.xz
SPARKLE_DIR         := $(BUILD)/sparkle-$(SPARKLE_VERSION)
SPARKLE_UNPACK      := $(SPARKLE_DIR)/unpack

ifneq ($(filter command line environment environment override,$(origin APP)),)
$(error APP is fixed to the repository-local Onoats.app staging path)
endif
APP   := Onoats.app
# Phase 5b bundle shape: the menu-bar app is the main executable
# (CFBundleExecutable=Onoats); the capturer is embedded alongside it. One
# bundle id => one TCC identity; the DR is unchanged by the restructure
# (it keys on identifier + cert, not the executable).
MAIN_BIN := $(APP)/Contents/MacOS/Onoats
BIN      := $(APP)/Contents/MacOS/onoats-capturer
UV_BIN   := $(APP)/Contents/Helpers/uv
SPARKLE_FRAMEWORK := $(APP)/Contents/Frameworks/Sparkle.framework
SPARKLE_CURRENT   := $(SPARKLE_FRAMEWORK)/Versions/B

SWIFTC_FLAGS := -O -target $(ARCH)-apple-macos$(DEPLOY) \
	-framework AVFoundation -framework CoreAudio -framework AudioToolbox

MENUBAR_SWIFTC_FLAGS := -O -target $(ARCH)-apple-macos$(DEPLOY) \
	-parse-as-library -framework SwiftUI -framework AppKit -framework CoreAudio \
	-F "$(SPARKLE_UNPACK)" -framework Sparkle -Xlinker -rpath -Xlinker @loader_path/../Frameworks

# Test seam of the in-app installer (install onoats from a local wheel). Only
# `make ... DEBUG_INSTALLER=1` builds it: an exported variable has another origin
# and is ignored. Its binary has its own name, so a later release build can never
# pick up a debug one that is still newer than the sources.
MENUBAR_BUILT := $(BUILD)/Onoats
ifeq ($(origin DEBUG_INSTALLER),command line)
ifeq ($(DEBUG_INSTALLER),1)
MENUBAR_BUILT := $(BUILD)/Onoats-debug-installer
MENUBAR_SWIFTC_FLAGS += -D DEBUG_INSTALLER
endif
endif

REPO        := $(abspath ..)
EXTRAS      ?= macos
INSTALL_DIR := $(HOME)/Applications

.PHONY: build fetch-uv fetch-sparkle app verify-resources verify-sparkle sign dr cdhash rebuild print-bin clean \
	check-identity cert install-cli install app-tree-hash install-staged rollback setup \
	sign-cli setup-cli test-capturer-watchdog

test-capturer-watchdog:
	bash test_capturer_watchdog.sh

build: $(BUILD)/onoats-capturer $(MENUBAR_BUILT)

$(BUILD)/onoats-capturer: $(SOURCES)
	mkdir -p $(BUILD)
	swiftc $(SWIFTC_FLAGS) $(SOURCES) -o $@
	@echo "✓ compiled $@ ($(ARCH), macOS $(DEPLOY) floor)"

$(MENUBAR_BUILT): $(MENUBAR_SOURCES) Makefile sparkle-pin.txt | fetch-sparkle
	mkdir -p $(BUILD)
	swiftc $(MENUBAR_SWIFTC_FLAGS) $(MENUBAR_SOURCES) -o $@
	@echo "✓ compiled $@ (menu-bar app)"

# The tarball is what the pin's checksum covers, so it is the cached file: every
# build checks it again and unpacks uv from it. A mismatch leaves neither behind.
fetch-uv:
	@set -eu; \
	printf '%s' '$(UV_VERSION)' | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$$' && \
	printf '%s' '$(UV_SHA256)' | grep -Eq '^[0-9a-f]{64}$$' || { \
	  echo "✗ uv-pin.txt must hold one line: <version> <sha256>" >&2; exit 1; }; \
	dir='$(UV_DIR)'; tarball="$$dir/uv.tar.gz"; \
	matches() { [ "$$(shasum -a 256 < "$$1" | cut -d ' ' -f 1)" = '$(UV_SHA256)' ]; }; \
	mkdir -p "$$dir"; rm -f "$$dir/uv"; \
	trap 'rm -rf "$$tarball.part" "$$dir/unpack"' EXIT; \
	if ! { [ -f "$$tarball" ] && matches "$$tarball"; }; then \
	  rm -f "$$tarball"; \
	  curl -fsSL --proto '=https,file' --proto-redir '=https' -o "$$tarball.part" '$(UV_TARBALL_URL)' || { \
	    echo "✗ could not download uv $(UV_VERSION)" >&2; exit 1; }; \
	  matches "$$tarball.part" || { \
	    echo "✗ uv $(UV_VERSION) does not match the checksum in uv-pin.txt" >&2; exit 1; }; \
	  mv "$$tarball.part" "$$tarball"; \
	fi; \
	rm -rf "$$dir/unpack"; mkdir "$$dir/unpack"; \
	tar -xzf "$$tarball" -C "$$dir/unpack" uv-aarch64-apple-darwin/uv; \
	chmod 755 "$$dir/unpack/uv-aarch64-apple-darwin/uv"; \
	mv "$$dir/unpack/uv-aarch64-apple-darwin/uv" "$$dir/uv"; \
	echo "✓ uv $(UV_VERSION) at $$dir/uv"

# Check a cached archive on every invocation. A corrupt cache fails this build,
# even if the source URL would supply a clean one.
fetch-sparkle:
	@set -eu; \
	printf '%s' '$(SPARKLE_VERSION)' | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$$' && \
	printf '%s' '$(SPARKLE_SHA256)' | grep -Eq '^[0-9a-f]{64}$$' || { \
	  echo "✗ sparkle-pin.txt must hold one line: <version> <sha256>" >&2; exit 1; }; \
	dir='$(SPARKLE_DIR)'; tarball="$$dir/Sparkle.tar.xz"; \
	mkdir -p "$$dir"; rm -rf "$(SPARKLE_UNPACK)"; \
	trap 'rm -f "$$tarball.part"' EXIT; \
	source="$$tarball"; \
	if [ ! -f "$$tarball" ]; then \
	  source="$$tarball.part"; \
	  curl -fsSL --proto '=https,file' --proto-redir '=https' -o "$$source" '$(SPARKLE_TARBALL_URL)' || { \
	    echo "✗ could not download Sparkle $(SPARKLE_VERSION)" >&2; exit 1; }; \
	fi; \
	if [ "$$(shasum -a 256 < "$$source" | cut -d ' ' -f 1)" != '$(SPARKLE_SHA256)' ]; then \
	  echo "✗ Sparkle $(SPARKLE_VERSION) does not match the checksum in sparkle-pin.txt" >&2; \
	  rm -f "$$source"; exit 1; \
	fi; \
	if [ "$$source" != "$$tarball" ]; then mv "$$source" "$$tarball"; fi; \
	mkdir "$(SPARKLE_UNPACK)"; \
	tar -xJf "$$tarball" -C "$(SPARKLE_UNPACK)" ./Sparkle.framework ./LICENSE; \
	echo "✓ verified Sparkle $(SPARKLE_VERSION)"
app: build fetch-uv
	rm -rf -- "$(APP)"
	mkdir -p "$(APP)/Contents/MacOS" "$(APP)/Contents/Resources" "$(APP)/Contents/Helpers" "$(APP)/Contents/Frameworks"
	cp "$(MENUBAR_BUILT)" "$(MAIN_BIN)"
	cp "$(BUILD)/onoats-capturer" "$(BIN)"
	cp "$(UV_DIR)/uv" "$(UV_BIN)"
	ditto "$(SPARKLE_UNPACK)/Sparkle.framework" "$(SPARKLE_FRAMEWORK)"
	@for entry in XPCServices Headers PrivateHeaders Modules; do \
	  rm -rf "$(SPARKLE_FRAMEWORK)/$$entry" "$(SPARKLE_CURRENT)/$$entry"; \
	done
	cp "$(SPARKLE_UNPACK)/LICENSE" "$(APP)/Contents/Resources/Sparkle-LICENSE.txt"
	cp requirements-runtime.txt "$(APP)/Contents/Resources/requirements-runtime.txt"
	cp requirements-whisper.txt "$(APP)/Contents/Resources/requirements-whisper.txt"
	cp runtime-sdist-allow.txt "$(APP)/Contents/Resources/runtime-sdist-allow.txt"
	cp runtime-build-constraints.txt "$(APP)/Contents/Resources/runtime-build-constraints.txt"
	cp "$(PLIST)" "$(APP)/Contents/Info.plist"
	/usr/libexec/PlistBuddy -c 'Delete :SUFeedURL' -c 'Delete :SUPublicEDKey' "$(APP)/Contents/Info.plist"
	cp "$(RESOURCE_DIR)/Onoats.icns" "$(APP)/Contents/Resources/Onoats.icns"
	cp "$(RESOURCE_DIR)/OnoatsHeader.png" "$(APP)/Contents/Resources/OnoatsHeader.png"
	cp "$(RESOURCE_DIR)/OnoatsHeader@2x.png" "$(APP)/Contents/Resources/OnoatsHeader@2x.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateIdle.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateIdle.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateIdle@2x.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateIdle@2x.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateRecording.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateRecording.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateRecording@2x.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateRecording@2x.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateWarning.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateWarning.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateWarning@2x.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateWarning@2x.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateBusy.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateBusy.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateBusy@2x.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateBusy@2x.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateFailed.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateFailed.png"
	cp "$(RESOURCE_DIR)/OnoatsMenuBarTemplateFailed@2x.png" "$(APP)/Contents/Resources/OnoatsMenuBarTemplateFailed@2x.png"
	@echo "✓ assembled $(APP)"

# The resource directory is an equality-checked allowlist. This catches both a
# stale file surviving assembly and a required export disappearing before the
# bundle is signed.
verify-resources:
	@set -eu; \
	app="$${ONOATS_VERIFY_RESOURCES_APP:-Onoats.app}"; \
	resources="$$app/Contents/Resources"; \
	[ -d "$$resources" ] && [ ! -L "$$resources" ] || { echo "✗ invalid $$resources"; exit 1; }; \
	expected=$$(mktemp); actual=$$(mktemp); \
	trap 'rm -f "$$expected" "$$actual"' EXIT; \
	printf '%s\n' $(RESOURCE_NAMES) | LC_ALL=C sort > "$$expected"; \
	find "$$resources" -mindepth 1 -maxdepth 1 -exec basename {} \; | LC_ALL=C sort > "$$actual"; \
	diff -u "$$expected" "$$actual" || { echo "✗ bundle resource allowlist mismatch"; exit 1; }; \
	for name in $(RESOURCE_NAMES); do \
	  [ -f "$$resources/$$name" ] && [ ! -L "$$resources/$$name" ] || { \
	    echo "✗ resource must be a regular non-symlink file: $$name"; exit 1; \
	  }; \
	done; \
	echo "✓ verified bundle resource allowlist"

verify-sparkle:
	@set -eu; \
	app="$${ONOATS_VERIFY_RESOURCES_APP:-Onoats.app}"; \
	frameworks="$$app/Contents/Frameworks"; framework="$$frameworks/Sparkle.framework"; \
	version="$$framework/Versions/B"; \
	members() { \
	  dir="$$1"; shift; [ -d "$$dir" ] && [ ! -L "$$dir" ]; \
	  [ "$$(find "$$dir" -mindepth 1 -maxdepth 1 -exec basename {} \; | LC_ALL=C sort)" = \
	    "$$(printf '%s\n' "$$@" | LC_ALL=C sort)" ]; \
	}; \
	members "$$frameworks" Sparkle.framework; \
	members "$$framework" Autoupdate Resources Sparkle Updater.app Versions; \
	members "$$framework/Versions" B Current; \
	members "$$version" Autoupdate Resources Sparkle Updater.app _CodeSignature; \
	[ "$$(readlink "$$framework/Versions/Current")" = B ]; \
	for entry in Autoupdate Resources Sparkle Updater.app; do \
	  [ "$$(readlink "$$framework/$$entry")" = "Versions/Current/$$entry" ]; \
	  [ ! -L "$$version/$$entry" ]; \
	done; \
	codesign --verify --deep --strict "$$framework"; \
	echo "✓ verified Sparkle framework layout and signatures"

# Deliberately NOT find-identity -v: a self-signed root fails the keychain
# *trust* evaluation so -v hides it, but codesign still signs with it and TCC
# keys on the cert identity (the DR), not on trust. See native/README.md.
check-identity:
	@security find-identity -p codesigning | grep -q "$(IDENTITY)" || { \
	  echo "✗ No code-signing identity named '$(IDENTITY)' in the keychain."; \
	  echo "  Create the self-signed 'Code Signing' cert first — see native/README.md."; \
	  exit 1; }

# Inner-first signing: the embedded capturer is signed as its own code object
# (unsigned, every AudioHardwareCreateProcessTap call blocks ~4 s in security
# verification — the signature on the capturer BINARY is what avoids that),
# then the embedded uv, then the bundle. Capturer and bundle share identity and
# identifier => one DR. uv has its own identifier: it starts any program it is told
# to, so it must not satisfy the DR that the mic and system-audio grants key on.
# Sparkle preserves its upstream identifiers. Each code object is signed
# explicitly, innermost first, so the outer seal includes those signatures.
# Only the release signer can preserve the audio grants across an official update.
sign: app check-identity
	$(MAKE) verify-resources
	codesign --force --sign "$(IDENTITY)" --preserve-metadata=identifier --timestamp=none "$(SPARKLE_CURRENT)/Autoupdate"
	codesign --force --sign "$(IDENTITY)" --preserve-metadata=identifier --timestamp=none "$(SPARKLE_CURRENT)/Updater.app"
	codesign --force --sign "$(IDENTITY)" --preserve-metadata=identifier --timestamp=none "$(SPARKLE_FRAMEWORK)"
	$(MAKE) verify-sparkle
	codesign --force --sign "$(IDENTITY)" --identifier $(BUNDLE_ID) --timestamp=none $(BIN)
	codesign --force --sign "$(IDENTITY)" --identifier $(BUNDLE_ID).uv --timestamp=none $(UV_BIN)
	@set -eu; \
	requirement=$$(codesign -dr - "$(BIN)" 2>&1); \
	if printf '%s\n' "$$requirement" | sed -n '/^designated => /p' | cmp -s release-requirement.txt -; then \
	  cp "$(PLIST)" "$(APP)/Contents/Info.plist"; \
	fi
	codesign --force --sign "$(IDENTITY)" --identifier $(BUNDLE_ID) --timestamp=none $(APP)
	codesign --verify --deep --strict $(APP)
	@set -eu; \
	requirement() { codesign -dr - "$$1" 2>&1 | sed -n '/^designated => /p'; }; \
	app_dr="$$(requirement "$(APP)")"; \
	[ -n "$$app_dr" ] && [ "$$app_dr" = "$$(requirement "$(BIN)")" ]; \
	for target in "$(UV_BIN)" "$(SPARKLE_CURRENT)/Autoupdate" "$(SPARKLE_CURRENT)/Updater.app" "$(SPARKLE_FRAMEWORK)"; do \
	  [ "$$(codesign -dv "$$target" 2>&1 | sed -n 's/^Identifier=//p')" != "$(BUNDLE_ID)" ]; \
	done
	@echo "--- designated requirement (must be byte-stable across rebuilds) ---"
	@codesign -dr - $(APP)

dr:
	@codesign -dr - $(APP)

cdhash:
	@codesign -dvvv $(APP) 2>&1 | grep -i cdhash || true

rebuild: sign

print-bin:
	@echo "$(CURDIR)/$(BIN)"

cert:
	sh make_cert.sh

# EXTRAS is the comma-separated extras list for the tool env. `uv tool install`
# REPLACES the env's extras, so an install that omits one you already have
# (e.g. portaudio or diarization) uninstalls it: pass the full set, e.g.
#   make -C native install EXTRAS=macos,portaudio,diarization
#
# The app runs its own runtime unless its `cliPath` default names another CLI, so a CLI
# built here must be named there (undo: defaults delete $(BUNDLE_ID) cliPath).
DEFAULTS := /usr/bin/defaults
CLI_SHIM := $(HOME)/.local/bin/onoats
install-cli:
	UV_TOOL_BIN_DIR="$(HOME)/.local/bin" uv tool install --editable '$(REPO)[$(EXTRAS)]'
	$(DEFAULTS) write $(BUNDLE_ID) cliPath -string "$(CLI_SHIM)"
	@echo "✓ CLI shim: $$HOME/.local/bin/onoats (editable — Python edits apply"
	@echo "  on next run; re-run this target after dependency changes)"
	@echo "✓ Onoats.app runs this CLI (its cliPath default)"

# rm before ditto: ditto MERGES into an existing tree, which would leave stale
# files behind across bundle-layout changes. TCC grants key on the DR, not the
# path, so replacing the installed app preserves them.
install: sign install-cli
	mkdir -p $(INSTALL_DIR)
	rm -rf $(INSTALL_DIR)/$(APP)
	ditto $(APP) $(INSTALL_DIR)/$(APP)
	@echo "✓ installed $(INSTALL_DIR)/$(APP)"

# Canonical producer for the identity token recorded before staged smoke. It
# covers bundle paths, entry types, modes, file bytes, and symlink targets.
app-tree-hash:
	@python3 install_staged.py env-identity

# Install exactly one immutable private snapshot of the already-signed staged
# bytes. The verified snapshot is atomically exchanged with the installed app;
# the staged path is never read again after snapshot verification.
install-staged:
	@python3 install_staged.py env-install

# Restore only a private, fully verified extraction of the recorded archive.
# Atomic exchange keeps the current app installed on every validation failure.
rollback:
	@python3 install_staged.py env-rollback

# Fresh-clone bootstrap. cert is idempotent (make_cert.sh exits 0 — and never
# regenerates — when the identity exists). init runs only on a missing
# config.toml: re-running setup must never clobber an existing config. The
# CLI is invoked via its stable shim path — a fresh shell may not have
# ~/.local/bin on PATH yet.
# Recursive $(MAKE) (not prerequisites): cert MUST complete before install's
# check-identity, and prerequisite order is not guaranteed under `make -j`.
setup:
	$(MAKE) cert
	$(MAKE) install
	@CONFIG="$${XDG_CONFIG_HOME:-$$HOME/.config}/onoats/config.toml"; \
	if [ -f "$$CONFIG" ]; then \
	  echo "✓ $$CONFIG exists — skipping 'onoats init' (delete it to re-run)"; \
	else \
	  "$$HOME/.local/bin/onoats" init; \
	fi
	@echo "✓ setup complete — launch Onoats.app from $(INSTALL_DIR)"

# CLI-only signing: signs the bare capturer at build/onoats-capturer (no app
# bundle). Same identity + identifier as the bundle signing above, so the
# designated requirement — and any existing TCC grants — match. The signature
# on the capturer binary is what avoids the ~4 s-per-tap-call verification
# stall. Note: a later `make build`/`make setup` recompiles this binary and
# drops the signature — re-run setup-cli (or sign-cli) after updates.
sign-cli: $(BUILD)/onoats-capturer check-identity
	codesign --force --sign "$(IDENTITY)" --identifier $(BUNDLE_ID) --timestamp=none $(BUILD)/onoats-capturer
	@echo "✓ signed $(BUILD)/onoats-capturer"

# CLI + native capture bootstrap (macOS 14.4+, no menu-bar app). Mirrors
# `setup`: cert is idempotent (make_cert.sh refuses to regenerate — a new cert
# would invalidate TCC grants), init runs only when config.toml is missing,
# and the CLI is invoked via its stable shim path. Recursive $(MAKE) for the
# same reason as setup: cert MUST complete before check-identity under -j.
# The CLI discovers the capturer via ONOATS_CAPTURER_BIN (env-only).
setup-cli:
	$(MAKE) cert
	$(MAKE) sign-cli
	$(MAKE) install-cli
	@CONFIG="$${XDG_CONFIG_HOME:-$$HOME/.config}/onoats/config.toml"; \
	if [ -f "$$CONFIG" ]; then \
	  echo "✓ $$CONFIG exists — skipping 'onoats init' (delete it to re-run)"; \
	else \
	  "$$HOME/.local/bin/onoats" init; \
	fi
	@echo "✓ setup-cli complete — run sessions with:"
	@echo "  AUDIO_SOURCE=socket ONOATS_CAPTURER_BIN=$(CURDIR)/$(BUILD)/onoats-capturer onoats bot"

clean:
	rm -rf $(BUILD) $(APP)
