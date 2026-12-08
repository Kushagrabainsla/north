"""A read runs in every mode: each tool says, for each call, whether that call can change something.

The approval layer sees only calls that can change something (`Tool.mutates`). A tool that answers
"change" for its read actions sends reads to a card or a model: the browser did that for every call in
a signed-in profile, and `gh` for pr_view and issue_list (2026-12-08). CODING_STYLE §16.1.4.
"""

from __future__ import annotations

from tools.base import Tool
from tools.registry import ToolRegistry

# Tools whose every call can change something, so they need no per-call answer. bash proves its reads in
# the sandbox instead (`ran_contained`), and take_photo records the world through the camera.
_EVERY_CALL_CHANGES = frozenset({"bash", "take_photo", "write_file"})


def test_a_tool_with_actions_answers_per_call_whether_it_changes_something() -> None:
    registry = ToolRegistry(auto_register=True)
    unanswered = []
    for name in sorted(registry.all_tool_names()):
        tool = registry.get(name)
        if not tool.is_mutating or name in _EVERY_CALL_CHANGES:
            continue
        if type(tool).mutates is Tool.mutates:
            unanswered.append(name)
    assert unanswered == [], f"answer per call in mutates(): {unanswered}"


def test_a_read_action_of_gh_is_not_a_change() -> None:
    gh = ToolRegistry(auto_register=True).get("gh")
    assert gh.mutates({"action": "pr_view"}) is False
    assert gh.mutates({"action": "pr_merge"}) is True
