"""The docs that describe north as it is agree with the code (CODING_STYLE §19.5).

`docs/ARCHITECTURE.md` said "there is no web UI" long after there was one, and `.env.example`
listed settings that no longer existed. Prose cannot be checked by a program, but the names in
it can: each link, file and setting a doc names must exist, and each file of a package must be
in its README. Records (the changelog, decisions, old designs, experiments) keep what was true
on their day, so they are left out.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from config.settings import Settings

ROOT = Path(__file__).parents[3]
TRACKED = set(subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).split("\n"))
NAMES = {Path(name).name for name in TRACKED}
RECORDS = re.compile(
    r"CHANGELOG\.md|experiments/|docs/(adr|refactor|design)/|docs/(ONTOLGY|IMPROVEMENT|WEB_INTERFACE)"
    r"|resources/|tests/|agents/north/prompts/"
)
DOCS = sorted(name for name in TRACKED if name.endswith(".md") and not RECORDS.match(name))
# Files that docs name and the repository does not hold: north's documents, and files of a user's project.
ELSEWHERE = {
    "user.md", "judgement_rules.md", "north_stars.md", "AGENTS.md", "CLAUDE.md", "NORTH.md", "copilot-instructions.md",
    "instructions.md", "snake_case.py", "Cargo.toml", "extraction_watermark.txt", "episode_watermark.txt",
    "telegram_workspace.txt",
}  # fmt: skip
PACKAGES = sorted(name.split("/")[0] for name in TRACKED if re.fullmatch(r"[a-z_]+/__init__\.py", name))
# Read from the environment under these names, not as NORTH_ plus the field.
ENV_NAMES = {"north_home": "NORTH_HOME", "north_secret": "NORTH_SECRET", "north_env": "NORTH_ENV"}
SETTINGS = {ENV_NAMES.get(name, f"NORTH_{name.upper()}"): field for name, field in Settings.model_fields.items()}


@pytest.mark.parametrize("doc", DOCS)
def test_every_link_and_file_a_doc_names_exists(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    folder = (ROOT / doc).parent

    links = re.findall(r"\]\((?!https?:|mailto:|#|/)([^)#\s]+)", text)
    dead = [link for link in links if not (folder / link).exists()]
    files = re.findall(r"`([\w./-]+\.(?:py|md|tsx?|ya?ml|toml|sh|css|txt))`", text)
    missing = [
        file
        for file in files
        if not file.startswith("/") and Path(file).name not in NAMES | ELSEWHERE | {"__init__.py"}
    ]

    assert (dead, missing) == ([], [])


def test_env_example_has_every_setting_with_its_default() -> None:
    lines = re.findall(r"^#? ?(NORTH_[A-Z_]+)=(.*)$", (ROOT / ".env.example").read_text(encoding="utf-8"), re.MULTILINE)
    shown = dict(lines)

    assert set(shown) == set(SETTINGS)
    for name, value in shown.items():
        default = SETTINGS[name].get_default(call_default_factory=False)
        if name == "NORTH_HOME" or value == "your-key-here":
            continue
        if isinstance(default, bool):
            default = str(default).lower()
        elif isinstance(default, list | tuple):
            default = json.dumps(list(default))
        assert value == str("" if default is None else default), name


@pytest.mark.parametrize("doc", DOCS)
def test_every_setting_a_doc_names_exists(doc: str) -> None:
    named = set(re.findall(r"\bNORTH_[A-Z_]*[A-Z]\b(?!\*)", (ROOT / doc).read_text(encoding="utf-8")))
    code = "\n".join(
        (ROOT / name).read_text(encoding="utf-8", errors="ignore")
        for name in TRACKED
        if name.endswith((".py", ".sh", ".yml")) and not name.startswith(("tests/unit/docs/", "experiments/"))
    )
    unknown = {name for name in named - set(SETTINGS) if name not in code}

    assert unknown == set()


@pytest.mark.parametrize("package", PACKAGES)
def test_a_packages_readme_names_each_of_its_files(package: str) -> None:
    readme = ROOT / package / "README.md"
    if not readme.exists():
        pytest.skip("no README")
    text = readme.read_text(encoding="utf-8")
    files = [name for name in TRACKED if re.fullmatch(rf"{package}/[a-z_]+\.py", name) and "__init__" not in name]

    assert [name for name in files if not re.search(rf"\b{Path(name).stem}\b", text)] == []
