"""The safe-action list as data you own, and the two things you cannot own.

Issue #4. The list used to be a tuple in a source file: entirely
engineering-shaped, and not yours to change - you could not see the effective
list, add to it, or take out an entry you disagreed with. `approval_memory` next
door already states the principle these inherit: a decision that cannot be
withdrawn is not consent.

The load-bearing tests are at the bottom. Everything above is CRUD; those are
the two rules that no row in the table may override, however it got there.
"""

from __future__ import annotations

import pytest

from approval.policy import Action, ActionKind, ApprovalPolicy, Verdict
from approval.unattended import UnattendedPolicy, forbidden_reason
from approval.unattended_rules import UnattendedRuleStore, rule_id
from config.approval_mode import ApprovalMode


@pytest.fixture
def store(tmp_path) -> UnattendedRuleStore:
    return UnattendedRuleStore(tmp_path / "approval_memory.db")


# ── Seeding ──────────────────────────────────────────────────────────────────


def test_shipped_rules_are_seeded_as_editable_rows(store) -> None:
    rules = store.all()
    assert rules, "north must ship with a working safe-action list"
    assert all(r.source == "builtin" for r in rules)
    assert "pytest" in store.patterns("command")


def test_a_disabled_shipped_rule_stays_disabled_across_restarts(tmp_path) -> None:
    """An upgrade must not quietly bring back a rule you turned off."""
    db = tmp_path / "approval_memory.db"
    first = UnattendedRuleStore(db)
    first.delete(rule_id("command", "pytest"))
    assert "pytest" not in first.patterns("command")

    second = UnattendedRuleStore(db)  # re-seeds on construction

    assert "pytest" not in second.patterns("command")


def test_a_rule_shipped_later_still_appears(tmp_path, monkeypatch) -> None:
    """Tracked per rule, not by one 'seeded' flag.

    A single flag means a rule added in a later version never appears for anyone
    who already ran the old one - a default that silently does not apply.
    """
    import approval.unattended_rules as mod

    db = tmp_path / "approval_memory.db"
    UnattendedRuleStore(db)

    monkeypatch.setattr(mod, "_BUILTINS", (("command", ("pytest", "bazel test")),))
    upgraded = UnattendedRuleStore(db)

    assert "bazel test" in upgraded.patterns("command")


def test_restoring_brings_back_what_was_removed(store) -> None:
    store.delete(rule_id("command", "pytest"))
    assert store.restore_builtins() >= 1
    assert "pytest" in store.patterns("command")


# ── CRUD ─────────────────────────────────────────────────────────────────────


def test_a_rule_you_add_takes_effect_without_a_restart(store) -> None:
    policy = UnattendedPolicy(store=store)
    assert policy.approves_command("make lint") is False

    store.add("command", "make lint")

    assert policy.approves_command("make lint") is True, "the same policy object must see the new rule"


def test_a_disabled_rule_stops_approving(store) -> None:
    policy = UnattendedPolicy(store=store)
    assert policy.approves_command("pytest") is True

    store.update(rule_id("command", "pytest"), enabled=False)

    assert policy.approves_command("pytest") is False


def test_a_user_rule_is_deleted_but_a_shipped_one_is_disabled(store) -> None:
    store.add("command", "make lint")
    store.delete(rule_id("command", "make lint"))
    store.delete(rule_id("command", "pytest"))

    ids = {r.id for r in store.all()}
    assert rule_id("command", "make lint") not in ids, "your own rule is simply gone"
    assert rule_id("command", "pytest") in ids, "a shipped rule stays listed so it can be restored"


def test_an_unknown_kind_is_refused(store) -> None:
    with pytest.raises(ValueError):
        store.add("nonsense", "whatever")


def test_using_a_rule_is_counted(store) -> None:
    """A rule used 40 times is a different object from one that never fired."""
    UnattendedPolicy(store=store).approves_command("pytest")
    rule = store.get(rule_id("command", "pytest"))
    assert rule is not None and rule.fire_count == 1 and rule.last_fired_at


def test_matching_logic_is_not_configurable(store) -> None:
    """Chaining stays refused however the rule was written."""
    store.add("command", "pytest")
    policy = UnattendedPolicy(store=store)
    assert policy.approves_command("pytest; rm -rf /") is False
    assert policy.approves_command("pytest | tee out") is False


def test_no_store_falls_back_to_the_shipped_defaults() -> None:
    """A caller with no database gets north's behaviour, not an empty list."""
    policy = UnattendedPolicy()
    assert policy.approves_command("pytest") is True
    assert policy.approves_device("on") is True


def test_a_rule_about_a_kind_north_no_longer_takes_is_removed(tmp_path) -> None:
    """The git rules stayed on the page as switches that did nothing once the git tool was gone."""
    from utils.db import open_db_connection

    path = tmp_path / "rules.db"
    UnattendedRuleStore(path)
    with open_db_connection(path) as conn:
        conn.execute(
            "INSERT INTO unattended_rules (id, kind, pattern, enabled, source, note, created_at, updated_at) "
            "VALUES ('git:commit', 'git', 'commit', 1, 'builtin', '', '', '')"
        )

    kinds = {rule.kind for rule in UnattendedRuleStore(path).all()}

    assert "git" not in kinds and "command" in kinds


# ── The new categories ───────────────────────────────────────────────────────


def test_a_reversible_device_toggle_is_in_the_list(store) -> None:
    policy = UnattendedPolicy(store=store)
    assert policy.approves_device("on") is True
    assert policy.approves_device("toggle") is True


def test_unlocking_is_not_a_toggle(store) -> None:
    """Verb by verb, never a blanket 'smart home' category."""
    policy = UnattendedPolicy(store=store)
    assert policy.approves_device("unlock") is False
    assert policy.approves_device("disarm") is False


# ── The two hard rules: not rows, and not overridable by rows ────────────────


def _policy(store) -> ApprovalPolicy:
    return ApprovalPolicy(
        mode_provider=lambda: ApprovalMode.SAFE,
        unattended=UnattendedPolicy(store=store),
    )


def test_a_stated_send_or_spend_is_never_auto_approved() -> None:
    send = Action(agent="mail", kind=ActionKind.OTHER, summary="tell the team", reaches_third_party=True)
    spend = Action(agent="shop", kind=ActionKind.OTHER, summary="renew the plan", spends_money=True)

    assert forbidden_reason(send)
    assert forbidden_reason(spend)


@pytest.mark.parametrize(
    "text",
    [
        "cat docs/order.md",
        "ls /usr/share/zoneinfo",
        "grep -rn submit src",
        "mkdir share",
        "python post_process.py",
        "send an email to the hiring manager",
        "pay the invoice",
    ],
)
@pytest.mark.parametrize("read_only", [True, False])
def test_a_word_in_an_actions_text_is_not_a_send_or_a_spend(text: str, read_only: bool) -> None:
    """North guessed from "order", "share", "submit", "post", "email" and "pay" when a tool stated nothing.

    On one install every one of the 34 guesses was wrong, and each made the action impossible to repeat
    in its task. What a tool does is a fact the tool states, not a word in a path or a description.
    """
    action = Action(
        agent="bash",
        kind=ActionKind.SHELL_COMMAND,
        summary=text,
        command=text,
        read_only=read_only,
        mutating=not read_only,
    )

    assert forbidden_reason(action) == ""


def test_a_read_that_states_it_sends_is_still_a_send() -> None:
    """The flags are facts a tool stated, so they hold whatever else the action says."""
    action = Action(
        agent="mail", kind=ActionKind.OTHER, summary="mail", read_only=True, mutating=False, reaches_third_party=True
    )

    assert forbidden_reason(action)


@pytest.mark.asyncio
@pytest.mark.parametrize("stated", [{"reaches_third_party": True}, {"spends_money": True}])
async def test_a_rule_in_the_table_cannot_authorise_a_send_or_a_spend(store, stated: dict[str, bool]) -> None:
    """The load-bearing test for making the list editable at all.

    The table decides what is safe. It does not get to decide what is unsafe -
    otherwise one careless write, or one model with reach into the settings API,
    turns off a rule whose failure is silent and one-way.
    """
    store.add("command", "deliver")
    action = Action(
        agent="general",
        kind=ActionKind.SHELL_COMMAND,
        summary="run the thing",
        command="deliver",
        mutating=True,
        **stated,
    )

    ruling = await _policy(store).rule(action)

    assert ruling.verdict is Verdict.ASK
    assert not ruling.allowed


@pytest.mark.asyncio
async def test_a_command_you_put_on_the_list_runs_whatever_its_name(store) -> None:
    """A shell command states no send: its text does not say what it does. A row for one is your own word."""
    store.add("command", "sendmail")
    action = Action(agent="bash", kind=ActionKind.SHELL_COMMAND, summary="sendmail", command="sendmail", mutating=True)

    assert (await _policy(store).rule(action)).verdict is Verdict.ALLOW


@pytest.mark.asyncio
async def test_an_ordinary_safe_command_still_runs(store) -> None:
    """The hard rules must not swallow the list they are protecting."""
    action = Action(
        agent="coder", kind=ActionKind.SHELL_COMMAND, summary="run the tests", command="pytest", mutating=True
    )

    assert (await _policy(store).rule(action)).verdict is Verdict.ALLOW


@pytest.mark.asyncio
async def test_reads_never_needed_a_rule(store) -> None:
    """The policy's first tier already allows anything that changes nothing.

    Worth pinning: #4 originally proposed a 'reads' category, which would have
    been a second answer to a settled question.
    """
    action = Action(agent="general", kind=ActionKind.OTHER, summary="look something up", mutating=False)

    assert (await _policy(store).rule(action)).verdict is Verdict.ALLOW


# ── Browser: opening pages and filling fields, never a click ─────────────────


def _browser(operation: str, label: str = '"Email"', **flags) -> Action:
    return Action(
        agent="browser",
        kind=ActionKind.BROWSER,
        summary=f"browser {operation} {label} on jobs.example.com",
        operation=operation,
        command="jobs.example.com",
        args=label,
        mutating=True,
        **flags,
    )


def _switch_on_browser(store) -> None:
    for rule in store.all():
        if rule.kind == "browser":
            store.update(rule.id, enabled=True)


async def test_browser_rules_ship_switched_off(store) -> None:
    """A page can read a field as it is typed: filling forms on their own is the user's trade to make."""
    assert {r.pattern for r in store.all() if r.kind == "browser"} == {"goto", "fill", "type", "select"}
    assert store.patterns("browser") == ()
    assert (await _policy(store).rule(_browser("fill"))).verdict is Verdict.ASK


async def test_switched_on_a_form_is_filled_without_asking(store) -> None:
    """A drafted application stopped at every field: eleven cards for two jobs in one run."""
    _switch_on_browser(store)

    for operation in ("goto", "fill", "type", "select"):
        assert (await _policy(store).rule(_browser(operation))).verdict is Verdict.ALLOW, operation


async def test_a_click_or_key_press_always_asks_whatever_the_table_says(store) -> None:
    _switch_on_browser(store)
    with pytest.raises(ValueError, match="always asks"):
        store.add("browser", "click")
    from utils.db import open_db_connection

    with open_db_connection(store._db_path) as conn:  # a row written behind the store's back
        conn.execute(
            "INSERT INTO unattended_rules (id, kind, pattern, enabled, source, note, created_at, updated_at) "
            "VALUES ('browser:click', 'browser', 'click', 1, 'user', '', '', '')"
        )
    store._invalidate()

    assert (await _policy(store).rule(_browser("click", '"Submit application"'))).verdict is Verdict.ASK
    assert (await _policy(store).rule(_browser("press", '"Enter"'))).verdict is Verdict.ASK


async def test_a_fill_that_sends_is_still_asked_about(store) -> None:
    _switch_on_browser(store)

    assert (await _policy(store).rule(_browser("fill", reaches_third_party=True))).verdict is Verdict.ASK


def test_restoring_defaults_never_switches_browser_filling_on(store) -> None:
    for rule in store.all():
        if rule.kind == "browser":
            store.delete(rule.id)

    store.restore_builtins()

    assert {r.pattern for r in store.all() if r.kind == "browser"} == {"goto", "fill", "type", "select"}
    assert store.patterns("browser") == ()


async def test_a_step_list_is_as_safe_as_its_steps(store) -> None:
    """A list that only opens pages and fills fields runs when those rules are on; one click asks."""
    _switch_on_browser(store)
    policy = _policy(store)

    assert (await policy.rule(_browser("steps", parts=("goto", "fill", "goto")))).verdict is Verdict.ALLOW
    assert (await policy.rule(_browser("steps", parts=("goto", "click")))).verdict is Verdict.ASK
    assert (await policy.rule(_browser("steps", parts=("fill", "press")))).verdict is Verdict.ASK
    assert (await policy.rule(_browser("steps"))).verdict is Verdict.ASK  # no parts: nothing to judge it by


async def test_a_step_list_counts_its_rules_only_when_it_runs(store) -> None:
    _switch_on_browser(store)
    await _policy(store).rule(_browser("steps", parts=("goto", "click")))
    assert all(rule.fire_count == 0 for rule in store.all() if rule.kind == "browser")


async def test_in_autonomous_your_yes_to_a_kind_decides_the_next_one(tmp_path) -> None:
    """The daily outreach asked about each new invitation of a kind you had approved (issue #134)."""
    from approval.approval_memory import ApprovalMemory
    from approval.models import Card, CardType

    memory = ApprovalMemory(tmp_path / "memory.db")
    kind = 'browser Click "Send invitation" on www.linkedin.com in profile p1'
    card = Card.new(type=CardType.APPROVAL, agent="browser", title="Send", message="Ada", kind_of=kind)
    memory.record("browser", "send to Ada", "approved", card=card)
    policy = ApprovalPolicy(mode_provider=lambda: ApprovalMode.AUTONOMOUS, approval_memory=memory)
    send = Action(
        agent="browser", kind=ActionKind.BROWSER, summary="send to Alan", reaches_third_party=True, kind_of=kind
    )

    assert (await policy.rule(send)).verdict is Verdict.ALLOW
    memory.record("browser", "send to Bo", "rejected", card=card)
    assert (await policy.rule(send)).verdict is Verdict.REFUSE  # a later no wins
