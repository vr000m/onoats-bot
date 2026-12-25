# Diarized Deepgram never goes around a proxy that is set

**Status**: active
**Date**: 2026-12-24
**Applies to**: src/onoats/stt/deepgram_proxy.py, src/onoats/stt/deepgram_stamped.py, src/onoats/runtime.py, src/onoats/cli.py, docs/configuration.md
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md

## Decision

`deepgram_proxy.env_proxy` is the only place that picks the proxy for diarized Deepgram, both for the check before recording and for every request. It lives in the leaf module `src/onoats/stt/deepgram_proxy.py` (stdlib and yarl only), so that `onoats deepgram-key`, which must not import pipecat, checks a key through the same rule. "Set" means what Python's `getproxies` returns. If the proxy found cannot be used, Start is refused; during a recording the request is not sent and that line is lost. The audio is never sent directly instead.

## Why

Someone who sets a proxy expects the audio to go through it. aiohttp's own handling reads `~/.netrc`, ignores an `https://` proxy and sends the password unencrypted to a proxy type it does not know. The live stream follows Python's rule too, so both sides of a recording behave alike in the cases below.

## Alternatives rejected

- aiohttp's `trust_env`: the faults above.
- Send directly when the proxy cannot be used: the audio would go around the proxy without the user knowing.
- Read automatic proxy settings (PAC files) from macOS: the live stream does not, and the two sides would differ.

## Consequences

- With only a SOCKS proxy set, diarized Deepgram is refused at Start.
- Three cases still go straight to Deepgram: any proxy variable hides the macOS settings, an automatic macOS proxy is not seen, and a proxy only for `http://` addresses does not apply. `docs/configuration.md` tells users to set `https_proxy`.
- A second proxy check beside `deepgram_proxy.env_proxy` must not be added.
