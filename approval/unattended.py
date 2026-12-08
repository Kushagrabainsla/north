"""The deterministic safe-action subset - the `auto` tier.

Pure logic: whether a *given* action is in the safe subset. Whether that subset
is auto-approved is decided by the caller from the live approval mode, so a mode
change takes effect immediately without rebuilding this policy.

The list of what counts as safe is no longer written here. It lives in
`approval/unattended_rules.py`, in the database, and you edit it on the web UI -
see that module for why. What stays here is the matching logic, which is not
yours to configure, and the two hard rules, which are not yours to turn off.

## The two hard rules

**Sending anything to another human is never auto-approvable.**
**Spending money is never auto-approvable.**

They are checked after the rule table, so a row saying otherwise cannot take
effect. That asymmetry is deliberate: as rows they would be one careless write
away from being off, and the failure is silent and one-way.

What is a send or a spend is a fact the tool states on its `Action`: the browser
reads it from the page, `gh` knows which of its actions post, and an MCP tool
states what north read one time from its definition
(`tools/specialized/mcp_readings.py`). A shell command states neither, because
nothing in its text says so reliably; a card or the memory decider judges it,
as your mode says.

The reason they exist at all is that the engineering list is defensible because
software actions are reversible - a bad `pytest` costs seconds, a bad edit is
`git revert`. Life actions frequently have no undo. A sent email cannot be
unsent; a booked ticket, a submitted form, a payment are all one-way. So this
list stays conservative rather than being extended by analogy from the coding
one.

Nothing here needs a model. `JudgementFilter` is non-deterministic and is
already forbidden from these paths.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from approval.unattended_rules import (
    BROWSER_EDIT_ACTIONS,
    KIND_BROWSER,
    KIND_COMMAND,
    KIND_DEVICE,
    KIND_SELF_MESSAGE,
    UnattendedRuleStore,
)
from tools._path import is_sensitive_path

if TYPE_CHECKING:
    from approval.policy import Action

# Any of these makes a command unsafe to auto-run: command chaining, command
# substitution, subshells, pipes, or writing redirects. A benign trailing
# ``2>&1`` (merge stderr into stdout) is stripped before this check.
_DANGEROUS = re.compile(r"[;&|`$<>(){}\n]")
_TRAILING_STDERR_REDIRECT = re.compile(r"\s+2>&1\s*$")
# `| tail -15` only trims what a command already printed.
_TRAILING_TRIM = re.compile(r"\s*\|\s*(?:tail|head)(?:\s+-n?\s*\d+)?\s*$")


def forbidden_reason(action: Action) -> str:
    """Why *action* may never be auto-approved, or "" when nothing forbids it.

    Consulted after the rule table. It reads what the tool stated on the action
    (`reaches_third_party`, `spends_money`) and nothing else.

    It used to guess from words in the action's text ("order", "share", "submit",
    "email") when a tool had stated nothing. In eight weeks on one install the guess
    marked 34 actions, and none was a send or a spend: `cd ~/.local/share/...`,
    `cat docs/order.md`, a `create_skill` call whose description said "submit". Each
    was then refused the second time in its task (`approval/effects.py`). The other 148
    records in that time all came from a flag. So a tool that can send or spend says so;
    `tests/unit/architecture/test_approval_layer.py` names each tool that can change
    something, with its answer.
    """
    if action.reaches_third_party:
        return "sending something to another person is never auto-approved"
    if action.spends_money:
        return "spending money is never auto-approved"
    return ""


@dataclass(frozen=True)
class UnattendedPolicy:
    """Deterministic predicates for the SAFE action subset (the `auto` tier).

    Backed by `UnattendedRuleStore`, so what counts as safe is what the rule
    table says right now - editing a rule on the web UI takes effect on the next
    action, with no restart.

    Without a store this falls back to the shipped defaults, so a caller that
    has no database (a test, an offline tool) still gets north's behaviour
    rather than an empty allowlist that silently approves nothing.
    """

    store: UnattendedRuleStore | None = None
    # Extra commands from settings, kept for configs that predate the rule table.
    extra_commands: tuple[str, ...] = field(default_factory=tuple)

    def _patterns(self, kind: str) -> tuple[str, ...]:
        if self.store is not None:
            return self.store.patterns(kind)
        return UnattendedRuleStore.shipped_patterns(kind)

    def _fired(self, kind: str, pattern: str) -> None:
        if self.store is not None:
            self.store.record_fire(kind, pattern)

    def approves_edit(self, resolved_path: Path, workspace: str | None) -> bool:
        """True when an edit to *resolved_path* is inside *workspace* and not sensitive.

        Not a rule row: "inside the workspace this task was given" is a relation
        between two paths, not a pattern anyone could usefully write down.
        """
        if not workspace:
            return False
        if is_sensitive_path(resolved_path):
            return False
        try:
            resolved_path.resolve().relative_to(Path(workspace).resolve())
        except (ValueError, OSError):
            return False
        return True

    def approves_command(self, command: str) -> bool:
        """True when *command* matches an enabled command rule, with no chaining."""
        cleaned = _TRAILING_STDERR_REDIRECT.sub("", _TRAILING_TRIM.sub("", command.strip()))
        if not cleaned or _DANGEROUS.search(cleaned):
            return False
        for pattern in (*self._patterns(KIND_COMMAND), *self.extra_commands):
            if cleaned == pattern or cleaned.startswith(pattern + " "):
                self._fired(KIND_COMMAND, pattern)
                return True
        return False

    def approves_device(self, operation: str) -> bool:
        """True for a trivially reversible device verb - the undo is another toggle.

        Verb-by-verb, never a blanket "smart home" category: "unlock" is a toggle
        by shape and must not be reachable by describing it as one.
        """
        verb = operation.strip().lower()
        if verb not in self._patterns(KIND_DEVICE):
            return False
        self._fired(KIND_DEVICE, verb)
        return True

    def approves_browser(self, operation: str) -> bool:
        """True for opening a page or editing a field, when you switched that rule on.

        Never a click or a key press, whatever the table holds: those can submit, send or buy.
        """
        return self.approves_browser_steps((operation,))

    def approves_browser_steps(self, operations: tuple[str, ...]) -> bool:
        """True when your rules allow every one of *operations*: a step list is as safe as its steps.

        Each rule counts as used only when the whole list is allowed.
        """
        verbs = [operation.strip().lower() for operation in operations]
        allowed = self._patterns(KIND_BROWSER)
        if not verbs or any(verb not in BROWSER_EDIT_ACTIONS or verb not in allowed for verb in verbs):
            return False
        for verb in verbs:
            self._fired(KIND_BROWSER, verb)
        return True

    def approves_self_message(self, operation: str) -> bool:
        """True for a message addressed to the operator themselves.

        A digest, a reminder, an alert. The recipient is resolved from north's
        own configuration by the tool, never from an address the task supplied -
        anything else is a message to another human, which `forbidden_reason`
        refuses regardless of what this returns.
        """
        name = operation.strip()
        if name not in self._patterns(KIND_SELF_MESSAGE):
            return False
        self._fired(KIND_SELF_MESSAGE, name)
        return True

    @classmethod
    def from_settings(cls, settings: object, store: UnattendedRuleStore | None = None) -> UnattendedPolicy:
        extra = tuple(getattr(settings, "unattended_extra_commands", ()) or ())
        return cls(store=store, extra_commands=extra)
