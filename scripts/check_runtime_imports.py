"""Import every onoats module in the app's default runtime (release_check.sh, check 7).

Run it with the interpreter of an environment that holds the default set and onoats
installed with --no-deps. The default set drops pipecat extras that the wheel's own
dependencies name, so an import of a dropped package works in every other
environment and would fail only in the app's runtime.

One module must fail: Whisper is an add-on, and its service needs faster_whisper.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys

EXPECTED_MISSING = {"onoats.stt.whisper_service": {"faster_whisper"}}


def missing_modules(error: BaseException | None) -> set[str]:
    """The modules that were not found, through the chain of re-raised errors."""
    names = set()
    while error is not None:
        if isinstance(error, ModuleNotFoundError) and error.name:
            names.add(error.name)
        error = error.__cause__ or error.__context__
    return names


def main() -> int:
    import onoats

    problems = []
    seen = set()
    # A package whose own import fails is recorded by the loop; walk_packages then
    # imports it again to look inside, and that second error is dropped here.
    for info in pkgutil.walk_packages(
        onoats.__path__, "onoats.", onerror=lambda _name: None
    ):
        seen.add(info.name)
        expected = EXPECTED_MISSING.get(info.name, set())
        try:
            importlib.import_module(info.name)
        except Exception as exc:
            missing = missing_modules(exc)
            if not expected or missing != expected:
                problems.append(f"{info.name}: {type(exc).__name__}: {exc}")
        else:
            if expected:
                problems.append(f"{info.name}: imported without {sorted(expected)}")
    problems += [f"{name}: not found" for name in EXPECTED_MISSING.keys() - seen]
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"{len(seen)} modules walked, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
