"""Deepgram's published streaming models and the languages each one has.

The one list of them: ``onoats.config`` reads it to tell whose model a name is, and
``onoats.runtime`` to check ``[stt].language``. Also which pipecat connects to
Deepgram itself, and the error for one that onoats does not support. A leaf module
(stdlib only).
"""

from __future__ import annotations

import re
from importlib.metadata import version as _package_version

# The languages Deepgram lists for each streaming model, without regions, from
# https://developers.deepgram.com/docs/models-languages-overview (2026-12-21).
# ``<family>-general`` is the family itself. ``multi`` is the closest thing to
# language detection that Deepgram has for a live stream.
DEEPGRAM_LANGUAGES: dict[str, frozenset[str]] = {
    model: frozenset(codes.split())
    for model, codes in {
        "nova-3": (
            "multi af ar be bn bs bg ca zh hr cs da nl en et fi fr gl de el gu he hi "
            "hu id it ja kn ko lv lt mk ms mr no fa pl pt ro ru sr sk sl es sv tl ta "
            "te th tr uk vi xh zu ab ady ak sq am hy as az eu brx ckb dv mhr ka ha is "
            "kbd kab kln ks kk rw kok ky lg luo ml mn ne kmr or ps sd si nr sw dav tn "
            "ur ug uz ve cy fy yo"
        ),
        "nova-3-medical": "multi en",
        "nova-2": (
            "multi bg ca zh cs da nl en et fi fr de el hi hu id it ja ko lv lt ms no "
            "pl pt ro ru sk es sv th tr uk vi"
        ),
        "nova": "en es hi",
        "enhanced": "da nl en fr de hi it ja ko no pl pt es sv taq ta",
        "base": "zh da nl en fr de hi id it ja ko no pl pt ru es sv taq tr uk",
        **dict.fromkeys(
            (
                "nova-3-pharma nova-2-meeting nova-2-phonecall nova-2-finance "
                "nova-2-conversationalai nova-2-voicemail nova-2-video nova-2-medical "
                "nova-2-drivethru nova-2-automotive nova-2-atc nova-phonecall "
                "nova-medical enhanced-meeting enhanced-phonecall enhanced-finance "
                "base-meeting base-phonecall base-finance base-conversationalai "
                "base-voicemail base-video"
            ).split(),
            "en",
        ),
    }.items()
}

# For a custom or newer model, whose own list is not known here.
DEEPGRAM_ANY_LANGUAGE = frozenset().union(*DEEPGRAM_LANGUAGES.values())

_FAMILIES = ("nova-3", "nova-2", "nova", "enhanced", "base")
_NAMES = frozenset(DEEPGRAM_LANGUAGES) | {f"{name}-general" for name in _FAMILIES}
# Named so Whisper never gets one. No language list, so it is read as a new model.
_FLUX = re.compile(r"flux-general-(en|multi)(-v\d+\.\d+)?")


def is_published_deepgram_model(name: str) -> bool:
    """Whether Deepgram publishes ``name``. A custom model has any other name."""
    name = name.lower()
    return name in _NAMES or _FLUX.fullmatch(name) is not None


def deepgram_model_languages(model: str) -> frozenset[str] | None:
    """The languages ``model`` has, or ``None`` when they are not known."""
    return DEEPGRAM_LANGUAGES.get(model.lower().removesuffix("-general"))


class UnsupportedPipecatError(ImportError):
    """The installed pipecat lacks something onoats needs. The text is safe to show."""


def pipecat_connects_to_deepgram() -> bool:
    """Whether pipecat opens Deepgram's websocket itself (1.19 on), not the SDK.

    Only then does it report the connection, and only then can a Start check it. Read
    from the version, never from a private name: a pipecat that renamed the name would
    look like an old one.
    """
    release = re.match(r"(\d+)\.(\d+)", _package_version("pipecat-ai"))
    return release is not None and tuple(map(int, release.groups())) >= (1, 19)
