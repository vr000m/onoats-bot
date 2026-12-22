# Each speech-to-text service has its own model setting

**Status**: active
**Date**: 2026-12-21
**Applies to**: src/onoats/config/*, src/onoats/init.py, src/onoats/runtime.py, native/onoats-menubar/Sources/*
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261218-chore-release-upload-signed-app.md

This decision was made in PR #69, which had no dev plan. The source plan above is the open plan it constrains, not the one that made it.

## Decision

`[stt].service` picks the service and `[stt.<service>].model` picks that service's model, today for `deepgram` and `whisper`. The websocket server picks its own model. `OnoatsConfig.stt_model` is the one place that resolves the model: `STT_MODEL`, then `[stt.<service>].model`, then the older shared `[stt].model`, then the service's default. The shared key is skipped when its name clearly belongs to another service, which only a published model name does: a custom name or local directory could be either service's. Onoats sets Deepgram's default itself (`nova-3-general`).

## Why

The menu bar changes only `[stt].service`. With one shared `[stt].model`, switching from Whisper to Deepgram sent Deepgram a Whisper model name. Leaving Deepgram's default to pipecat meant a pipecat update could change the model without anyone choosing it.

## Alternatives rejected

- Keep one shared `[stt].model`: the menu bar would have to rewrite or clear it on every switch, and switching back would lose the earlier choice.
- Move the shared key into a table only when the file is next written: it does nothing for someone who switches service in the menu bar and never reruns `onoats init`.
- Drop support for the shared key: existing configs would silently fall back to the default model.

## Consequences

- Code that needs the model reads `OnoatsConfig.stt_model`, or `onoats.config.file_stt_model` for the file's value alone. It does not read `[stt].model`. The 1.9.0 plan still describes `model status` as reading `[stt].model`; built that way, it could report a different Whisper model from the one the recorder uses.
- A new service that picks its own model is added to `STT_MODEL_SERVICES`, and its published model names to the ones `onoats.config.stt_model_owner` recognises.
- A model picker in the menu bar would write `[stt.<service>].model`.
- `base` is a model name in both Deepgram and Whisper, so a shared `model = "base"` applies to whichever is selected until `onoats init` is rerun. That moves the key into the table of the service that runs at that time (`STT_SERVICE`, else the file), or Whisper's when that is the websocket server. Custom names work the same way.
