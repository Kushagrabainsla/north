"""Each install of north gets the exact packages that the tests ran on.

The package named only the lowest versions, so an install took the newest ones. On 2026-12-04 a package that
FastAPI brings with it had a faulty release, and after an update every page of north failed.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

_ROOT = Path(__file__).resolve().parents[2]


def _requirements(name: str) -> list[Requirement]:
    lines = (_ROOT / name).read_text(encoding="utf-8").splitlines()
    return [Requirement(line) for line in lines if line.strip() and not line.strip().startswith("#")]


def _pins() -> dict[str, str]:
    return {pin.name: str(pin.specifier).removeprefix("==") for pin in _requirements("requirements.txt")}


def test_the_package_names_exact_versions_from_requirements_txt() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["dynamic"] == ["dependencies"]
    assert project["tool"]["setuptools"]["dynamic"]["dependencies"] == {"file": ["requirements.txt"]}
    for pin in _requirements("requirements.txt"):
        (version,) = pin.specifier
        assert version.operator == "==" and "*" not in version.version, pin.name


def test_every_package_the_tests_use_is_pinned_at_that_version() -> None:
    """uv.lock is what the tests install. A package that another one brings with it counts too."""
    locked = {p["name"]: p for p in tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]}
    needed: set[str] = set()
    waiting = [(d["name"], tuple(d.get("extra", ()))) for d in locked["north"]["dependencies"]]
    seen: set[tuple[str, tuple[str, ...]]] = set()
    while waiting:
        name, extras = one = waiting.pop()
        if one in seen:
            continue
        seen.add(one)
        needed.add(name)
        package = locked[name]
        brings = list(package.get("dependencies", ()))
        for extra in extras:
            brings += package.get("optional-dependencies", {}).get(extra, ())
        waiting += [(d["name"], tuple(d.get("extra", ()))) for d in brings]

    assert _pins() == {name: locked[name]["version"] for name in needed}


def test_the_exact_versions_fit_what_north_asks_for() -> None:
    pins = _pins()
    for asked in _requirements("requirements.in"):
        assert asked.specifier.contains(pins[asked.name]), f"{asked} is not {pins[asked.name]}: compile again"
