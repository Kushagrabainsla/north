# Contributing to north

north is a personal AI operating system. Before making changes, read:

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - how the whole system works.
- [docs/MODULES.md](docs/MODULES.md) - what each package does, with a link to its README.
- [docs/CODING_STYLE.md](docs/CODING_STYLE.md) - coding conventions and the process rules in Section 23.

## Quick start

```bash
git clone https://github.com/<your username>/north   # your fork
cd north
uv sync
uv run pytest
uv run north web --port 8010   # your copy, on its own port
```

It uses `~/.north`, like an installed north. To keep the two apart, set `NORTH_HOME` to another folder. Settings are in [.env.example](.env.example).

The dashboard is in `web/`. After a change there, run `npm ci`, `npm run build` and `npm test` in that folder, and commit `web/dist`.

Tests must pass before any change is merged.

## The three key flows

Per `docs/CODING_STYLE.md` Section 21.3:

### 1. Adding a specialism

North is the one agent (`docs/CODING_STYLE.md` Section 15). A new specialism is a skill on north, not a new agent: write a `SKILL.md` in `resources/builtin-skills/<name>/`. See `skills/README.md` for the format, and `resources/builtin-skills/authoring-a-north-skill/` for how to write a good one.

### 2. Adding a new tool

Follows `docs/CODING_STYLE.md` Section 16 and `docs/ARCHITECTURE.md` Section 7.2. Briefly: implement the `Tool` ABC and put the file in `tools/universal/` or `tools/specialized/`. `ToolRegistry` finds it by itself. A tool that changes something describes the change in `describe()` and never decides if it may run; add its answer to `tests/unit/architecture/test_approval_layer.py`.

### 3. Running the test suite

```bash
uv run pytest                  # everything
uv run pytest tests/unit/      # unit tests only
uv run pytest -m integration   # integration tests only
```

Test framework, structure, and conventions live in `docs/CODING_STYLE.md` Section 18.

Before each release, and after an update of Claude Code or Codex, run the live tests. They use the installed
agents and a little of your plan:

```bash
NORTH_LIVE_CLAUDE=1 NORTH_LIVE_CODEX=1 uv run pytest tests/live
```

To include your Chrome, see `tests/live/test_browser_live.py`.

## Architecture boundaries (enforced)

`architecture/modules.yaml` declares which module owns every tracked source
path, which layer it sits in, and which layers it may import. Four checks in
`tests/unit/architecture/` enforce that, and CI runs them as a required gate:

| Check | Fails when |
|---|---|
| `test_contracts.py` | A tracked production file has no owning module, or two modules claim it. A **new file must be added to the manifest** in the same change. |
| `test_imports.py` | A change introduces a forbidden cross-layer import beyond the recorded set in `architecture/import-baseline.txt`. Removing a pair from that file is how debt gets paid; adding one is not. |
| `test_scopes.py` | A task edits outside its declared module, or touches a protected path without explicit authorization. |
| `test_packaging.py` | The `north` console script changes name or target, a shipped package stops being discoverable, or vendored frontend dependencies would enter the sdist. |

Run them directly with:

```bash
uv run pytest tests/unit/architecture -q
```

Layer direction is: `platform` → `intelligence` → `application`/`integrations` →
`interfaces` → `composition`. Only the composition root
(`orchestrator/app.py`, `config/dependencies.py`) may assemble concrete
implementations; see [ADR 0002](docs/adr/0002-composition-root-only-wiring.md).
Packages stay at the repository root by decision - see
[ADR 0004](docs/adr/0004-keep-top-level-packages.md).

## Process rules

All contributors (human or AI) follow `docs/CODING_STYLE.md` Section 23:

- **If unsure about anything, ask.** Present two-to-four concrete options with trade-offs.
- **Confirm before substantive changes.** Once a pattern is approved, batch similar follow-ups without re-asking.
- **New tech goes through research → reason → propose → apply.** No new dependency lands without explicit sign-off.
- **Tests are written in the same change as functionality.** Adding code without adding or updating tests is an incomplete change.
- **Every change updates `CHANGELOG.md`.** Follow the [Keep a Changelog](https://keepachangelog.com) convention.

## Reporting issues

- Bugs, design questions, feature requests → open a GitHub issue.
- Security issues → see [SECURITY.md](SECURITY.md). Do **not** open a public issue.
