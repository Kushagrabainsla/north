"""Memory has one door: the memory gateway (memory/base.py MemoryGateway).

Facts were written from five places and the profile rebuilt by hand in each:
the remember and forget tools, the web API, onboarding and the memory
pipelines. One of them forgot, so the Memory page's fact edits never reached
user.md. Now every read and write goes through the gateway, which refreshes
the profile after each write.

This test fails when code outside `memory/` calls a method on a fact store, an
episodic store or a context store, imports `FactStore` or `EpisodicStore` at
run time, or rebuilds the profile itself. Ask the gateway instead.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).parents[3]
_SKIPPED = ("tests/", "experiments/", ".venv/", "web/node_modules/", "build/")

# Code that may touch the stores: the memory package itself, and the one place that builds them.
_INSIDE = ("memory/", "config/dependencies.py")

# What a store is called where it is held: a parameter, an attribute, a service.
_STORE_NAMES = frozenset(
    {"fact_store", "_fact_store", "episodic_store", "_episodic_store", "context_store", "_context_store"}
)
# Store classes; a module outside memory/ names them only for type checking.
_STORE_CLASSES = {"memory.facts": "FactStore", "memory.episodic": "EpisodicStore"}
# The profile follows each write through the gateway, so no caller rebuilds it.
_PROFILE_WRITERS = frozenset({"rebuild_profile", "move_rule_and_goal_facts"})


def _sources() -> Iterator[tuple[str, str]]:
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(_SKIPPED) or "/.venv/" in rel or rel.startswith(_INSIDE):
            continue
        yield rel, path.read_text(encoding="utf-8")


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _runtime_nodes(tree: ast.AST) -> Iterator[ast.AST]:
    """Every node except those under an `if TYPE_CHECKING:` block."""
    for child in ast.iter_child_nodes(tree):
        branch = child.orelse if isinstance(child, ast.If) and _is_type_checking(child) else [child]
        for node in branch:
            yield node
            yield from _runtime_nodes(node)


def _receiver(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def violations(rel: str, source: str) -> list[str]:
    """The places in one module that reach past the gateway, as 'path:line what'."""
    found = []
    for node in _runtime_nodes(ast.parse(source, filename=rel)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if _receiver(node.func.value) in _STORE_NAMES:
                found.append(f"{rel}:{node.lineno} calls {_receiver(node.func.value)}.{node.func.attr}()")
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = {alias.name for alias in node.names}
            if _STORE_CLASSES.get(node.module) in names:
                found.append(f"{rel}:{node.lineno} imports {_STORE_CLASSES[node.module]}")
            if node.module == "memory.profile" and names & _PROFILE_WRITERS:
                found.append(f"{rel}:{node.lineno} imports {sorted(names & _PROFILE_WRITERS)}")
    return found


def test_memory_is_read_and_written_only_through_the_gateway() -> None:
    found = [line for rel, source in _sources() for line in violations(rel, source)]

    assert found == []


def test_the_check_sees_each_way_past_the_gateway() -> None:
    """The shapes the code had before the gateway was the one door, so the check is known to catch them."""
    before = (
        "from memory.facts import FactStore\n"
        "from memory.episodic import EpisodicStore\n"
        "from memory.profile import rebuild_profile\n"
        "async def f(fact_store, services, self):\n"
        "    await fact_store.add_fact_with_provenance('x')\n"
        "    await services.context_store.read('soul.md')\n"
        "    await self._episodic_store.list_successful(set())\n"
    )

    assert len(violations("example.py", before)) == 6


def test_a_type_checking_import_and_passing_a_store_on_are_allowed() -> None:
    allowed = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from memory.facts import FactStore\n"
        "def build(deps):\n"
        "    return Gateway(deps.context_store, deps.fact_store)\n"
    )

    assert violations("example.py", allowed) == []
