"""One rule for a failure: `inference.exceptions.missing_resource` (issue #131).

When no model could answer, seven places each decided what to do, from the class of the error or
from its words, and they did not agree. One queued the task, one failed it after three tries, and
one put a card to the user. Now each of them asks `missing_resource`: work whose resource is
missing waits and is tried again, and any other failure fails with its error.

This test fails when code outside `inference/` names one of the errors that mean "no model could
answer". Such code decides by itself. Ask `missing_resource` instead. A new entry in the list
needs a reason.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from inference import exceptions

ROOT = Path(__file__).parents[3]
_SKIPPED = ("tests", "experiments", ".venv", "web/node_modules", "build")

# The errors that mean "no model could answer", and the names of the tuple that holds them.
_NO_MODEL = {error.__name__ for error in exceptions._WAITING_FOR_A_MODEL} | {"_WAITING_FOR_A_MODEL"}

# Modules outside inference/ that may name one of them.
NAMES_A_MODEL_ERROR = {
    "agents/agentic_llm_agent.py": (
        "waits out a short rate limit at the same step, from the error's `retry_after`; "
        "it raises the error when it does not wait, and `missing_resource` then decides"
    ),
}


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(_SKIPPED) or "/.venv/" in rel:
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)


def _names_a_model_error(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return any(alias.name in _NO_MODEL for alias in node.names)
    if isinstance(node, ast.Name):
        return node.id in _NO_MODEL
    return isinstance(node, ast.Attribute) and node.attr in _NO_MODEL


def test_the_errors_that_mean_no_model_are_the_five_known_ones() -> None:
    """A new error class in the tuple is a decision: this list changes with it."""
    known = {
        "AllModelsRateLimitedError",
        "PaymentRequiredError",
        "ProviderAuthError",
        "ModelRateLimitedError",
        "ProviderUnavailableError",
        "_WAITING_FOR_A_MODEL",
    }

    assert known == _NO_MODEL


def test_only_the_inference_layer_names_an_error_that_means_no_model() -> None:
    found = {
        rel
        for rel, tree in _sources()
        if not rel.startswith("inference/") and any(_names_a_model_error(node) for node in ast.walk(tree))
    }

    assert found == set(NAMES_A_MODEL_ERROR)


def test_the_old_narrow_check_is_gone() -> None:
    """`is_model_unavailable_error` knew three of the five errors. Four callers used it."""
    assert not hasattr(exceptions, "is_model_unavailable_error")
