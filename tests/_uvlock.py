"""Walk ``uv.lock`` dependency closures, shared by the install-set tests.

A closure is every package an install can pull in, so a marker that holds on one
platform counts too: ignoring markers can only make "holds none of X" stricter.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_lock() -> dict[str, list[dict]]:
    """Every ``[[package]]`` of ``uv.lock`` by canonical name (a name can repeat)."""
    with (REPO_ROOT / "uv.lock").open("rb") as fh:
        data = tomllib.load(fh)
    packages: dict[str, list[dict]] = {}
    for package in data["package"]:
        packages.setdefault(canonicalize_name(package["name"]), []).append(package)
    return packages


def closure(lock: dict[str, list[dict]], seeds: list[dict]) -> set[str]:
    """Canonical names of ``seeds`` (lock dependency tables) and all they pull in.

    A dependency's ``extra`` list names the optional-dependency tables of that
    package that come with it; the package's own dependencies always do.
    """
    stack: list[tuple[str, str | None]] = []

    def push(dep: dict) -> None:
        name = canonicalize_name(dep["name"])
        for extra in (None, *dep.get("extra", ())):
            stack.append((name, extra))

    for seed in seeds:
        push(seed)
    seen: set[tuple[str, str | None]] = set()
    names: set[str] = set()
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        name, extra = node
        names.add(name)
        for package in lock.get(name, ()):
            if extra is None:
                deps = package.get("dependencies", ())
            else:
                deps = package.get("optional-dependencies", {}).get(extra, ())
            for dep in deps:
                push(dep)
    return names


def project_seeds(
    lock: dict[str, list[dict]], *, extras: tuple[str, ...] = ()
) -> list[dict]:
    """What ``pip install onoats[<extras>]`` asks for, from the lock's own entry."""
    (project,) = lock["onoats"]
    seeds = list(project.get("dependencies", ()))
    for extra in extras:
        # KeyError, not an empty list: an extra the lock lacks is a failed lock.
        seeds += project["optional-dependencies"][extra]
    return seeds


def group_seeds(lock: dict[str, list[dict]], group: str) -> list[dict]:
    """The packages of one ``[dependency-groups]`` entry (the project is not in it)."""
    (project,) = lock["onoats"]
    return list(project["dev-dependencies"][group])
