# Contributing to north

north is a personal AI operating system. Before making changes, read:

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - the full system specification.
- [docs/CODING_STYLE.md](docs/CODING_STYLE.md) - coding conventions and the process rules in Section 23.

## Quick start

```bash
git clone https://github.com/your-username/north
cd north
uv sync
uv run pytest
```

Tests must pass before any change is merged.

## The three key flows

Per `docs/CODING_STYLE.md` Section 21.3:

### 1. Adding a new agent

Follows `docs/CODING_STYLE.md` Section 15 and `docs/ARCHITECTURE.md` Section 7. Briefly: drop a folder into `/agents/<name>/` with `agent.py`, `config.yaml`, and `prompts/system.md`. The Orchestrator discovers it at startup. `north agent create` scaffolds all of this for you. See `agents/coder/` for a worked example.

### 2. Adding a new tool

Follows `docs/CODING_STYLE.md` Section 16 and `docs/ARCHITECTURE.md` Section 7.4. Briefly: implement the `Tool` ABC and drop the file in the appropriate organizational `tools/` subdirectory. `ToolRegistry` discovers it automatically and makes it eligible to every agent; task-time retrieval decides when its schema is shown.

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
