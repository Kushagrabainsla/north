"""One approval layer: nothing outside `approval/` decides whether north may act.

CODING_STYLE §7.3. Each check lists the modules allowed to do the thing, with the
reason. A new entry needs a reason too; a "until step N" entry is a staged
migration (ADR 0003) and is deleted when that step lands.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path

ROOT = Path(__file__).parents[3]
_SKIPPED = ("tests", "experiments", ".venv", "web/node_modules", "build")

# Modules outside approval/ and config/ that may name the approval mode.
MODE_READERS = {
    "orchestrator/api/settings.py": "the one API every surface shows and sets the mode through",
    "tools/specialized/north_config.py": "sets the mode when asked in chat",
    "web/api.py": "says whether the safe-action rules can fire; decides nothing",
    "gateways/telegram.py": "parses /autonomy with the API's parser and shows the YOLO badge; decides nothing",
    "cli/main.py": "--yolo sets the mode through the settings API; status shows the YOLO badge",
    "cli/tui.py": "shows the YOLO badge; decides nothing",
}
# Modules outside approval/ that may build the card channel.
INTERACTION_BUILDERS = {
    "orchestrator/app.py": "the composition root builds the one instance",
}
# Modules that may call Tool.run directly instead of Tool.execute.
RAW_TOOL_RUNS = {
    "web/extensions.py": "the user is acting from the dashboard: there is nobody else to ask",
    "tools/learned_runner.py": (
        "the tool's own process, where north's RunnerTool sent the call: north's execute decided it before"
    ),
}


# Every module with a tool whose calls can change something, and how its actions say whether they send
# something to another person or spend money. Nothing guesses that from an action's text any more
# (`approval.unattended.forbidden_reason`), so a new tool gets its answer here before it ships.
SENDS_OR_SPENDS = {
    "tools/universal/browser.py": "states both for each call, from the page (`browser_describe`)",
    "tools/specialized/gh.py": "states a send for each action that posts (`_POSTING_ACTIONS`)",
    "tools/learned_remote.py": "a tool north wrote states what its code declares (`sends_to_others`, `spends_money`)",
    "tools/registry.py": "the same, for a tool north wrote that still runs inside north",
    "tools/specialized/bash.py": "states neither: a command's text does not say; a card or the decider judges",
    "tools/specialized/mcp_tool.py": "states both, from north's one-time reading of the tool (mcp_readings.py)",
    "tools/specialized/coding_agent.py": "never: it starts a coding agent, whose own actions are ruled on one by one",
    "tools/specialized/north_config.py": "never: it changes north's own settings (`changes_north`)",
    "tools/specialized/screen_brightness.py": "never: it sets this Mac's screen",
    "tools/universal/create_flow.py": "never: it writes a flow in north's home; its steps are ruled on as they run",
    "tools/universal/create_skill.py": "never: it writes a skill in north's home",
    "tools/universal/create_tool.py": "never: it writes a tool in north's home; its calls are ruled on as they run",
    "tools/universal/create_view.py": "never: it writes a panel in north's home",
    "tools/universal/forget.py": "never: it removes facts from north's own memory",
    "tools/universal/remember.py": "never: it writes facts to north's own memory",
    "tools/universal/run_flow.py": "never: it starts a flow, whose steps are ruled on one by one",
    "tools/universal/take_photo.py": "never: it saves a photo on this Mac",
    "tools/universal/write_file.py": "never: it writes a file on this Mac",
}


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(_SKIPPED) or "/.venv/" in rel:
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)


def _modules_where(found: Callable[[ast.AST], bool], *, outside: tuple[str, ...]) -> set[str]:
    return {
        rel for rel, tree in _sources() if not rel.startswith(outside) and any(found(node) for node in ast.walk(tree))
    }


def _names_the_mode(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return node.module == "config.approval_mode"
    return isinstance(node, ast.Name) and node.id in {"ApprovalMode", "resolve_approval_mode"}


def _builds_interaction(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "UserInteraction"


def _runs_a_tool_raw(node: ast.AST) -> bool:
    """`<tool>.run(ToolInput(...))` - a tool acting without the approval layer."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run"):
        return False
    receiver = ast.unparse(node.func.value).lower()
    argument = ast.unparse(node.args[0]).lower() if node.args else ""
    return "tool" in receiver or "toolinput" in argument or "tool_input" in argument


def _has_a_tool_that_can_change_something(node: ast.AST) -> bool:
    """A class that sets `is_mutating` to anything but False, or answers `mutates()` itself."""
    if not isinstance(node, ast.ClassDef):
        return False
    if any(isinstance(member, ast.FunctionDef) and member.name == "mutates" for member in node.body):
        return True
    on_the_class = [(member, "is_mutating") for member in node.body]
    on_the_instance = [(inner, "self.is_mutating") for inner in ast.walk(node)]
    return any(
        isinstance(assigned, ast.Assign)
        and any(ast.unparse(target) == name for target in assigned.targets)
        and not (isinstance(assigned.value, ast.Constant) and assigned.value.value is False)
        for assigned, name in on_the_class + on_the_instance
    )


def test_only_the_approval_layer_reads_the_mode() -> None:
    assert _modules_where(_names_the_mode, outside=("approval/", "config/")) == set(MODE_READERS)


def test_only_the_approval_layer_builds_the_card_channel() -> None:
    assert _modules_where(_builds_interaction, outside=("approval/",)) == set(INTERACTION_BUILDERS)


def test_tools_act_only_through_execute() -> None:
    assert _modules_where(_runs_a_tool_raw, outside=("tools/base.py",)) == set(RAW_TOOL_RUNS)


def test_every_tool_that_can_change_something_says_whether_it_sends_or_spends() -> None:
    assert _modules_where(_has_a_tool_that_can_change_something, outside=("tools/base.py",)) == set(SENDS_OR_SPENDS)
