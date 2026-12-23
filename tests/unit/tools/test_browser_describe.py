"""A browser action's card says what it lands on, and whether it sends or spends (#31).

The policy used to see a click as `uid=n10`. Now the tool looks at the page first:
the URL and title, and the role, text and form of the element.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from approval.policy import ApprovalPolicy, Verdict
from approval.unattended import UnattendedPolicy, forbidden_reason
from config.approval_mode import ApprovalMode
from tools.universal.browser_describe import describe_browser_call

_APPLY_TREE = (
    'uid=n3 RootWebArea "Apply to Acme"\n'
    "  uid=n1 form\n"
    '    uid=n8 LabelText "Name "\n'
    '      uid=n2 textbox "Name"\n'
    '    uid=n10 button "Submit application"\n'
    '    uid=n11 link "Next"\n'
    'uid=n20 button "Log out"\n'
)


@dataclass
class _Result:
    stdout: str


class _Page:
    """Answers chrome-agent's `eval` and `inspect` the way it does, for one page."""

    def __init__(self, url: str, *, target=None, focused=None, tree: str = _APPLY_TREE, title: str = "Apply to Acme"):
        self.page = {"url": url, "title": title, "target": target, "focused": focused}
        self.tree = tree
        self.commands: list[list[str]] = []

    async def __call__(self, command: list[str], timeout: int) -> _Result:
        self.commands.append(command)
        if "eval" in command:
            return _Result(json.dumps({"ok": True, "result": json.dumps(self.page)}))
        return _Result(json.dumps({"ok": True, "snapshot": self.tree}))


async def _unreadable(command: list[str], timeout: int) -> _Result:
    raise RuntimeError("no browser")


def _describe(params: dict, page) -> object:
    return describe_browser_call(params, ["chrome-agent", "--json", "--browser", "t1"], page)


async def test_a_submit_shows_the_url_and_button_text_and_is_marked_as_sending() -> None:
    page = _Page("https://jobs.acme.test/apply/7?session=abc")

    request = await _describe({"action": "click", "uid": "n10"}, page)

    assert request.title == 'Browser - Click "Submit application"'
    assert "https://jobs.acme.test/apply/7" in request.message
    assert "Apply to Acme" in request.message
    assert "(button, in a form)" in request.message
    assert request.action.reaches_third_party and not request.action.spends_money


@pytest.mark.parametrize("mode", [ApprovalMode.ASK, ApprovalMode.SAFE])
async def test_a_submit_is_never_approved_without_you(mode: ApprovalMode) -> None:
    request = await _describe({"action": "click", "uid": "n10"}, _Page("https://jobs.acme.test/apply/7"))
    policy = ApprovalPolicy(mode_provider=lambda: mode, unattended=UnattendedPolicy())

    assert (await policy.rule(request.action)).verdict is Verdict.ASK
    assert forbidden_reason(request.action)


async def test_a_plain_link_is_not_marked_as_sending() -> None:
    request = await _describe({"action": "click", "uid": "n11"}, _Page("https://jobs.acme.test/apply/7"))

    assert request.title == 'Browser - Click "Next"'
    assert not request.action.reaches_third_party


async def test_a_button_outside_any_form_sends_only_if_its_words_say_so() -> None:
    request = await _describe({"action": "click", "uid": "n20"}, _Page("https://jobs.acme.test/apply/7"))

    assert "(button)" in request.message
    assert not request.action.reaches_third_party


async def test_pressing_a_button_at_checkout_spends_money() -> None:
    target = {"role": "button", "text": "Continue", "inForm": True}
    page = _Page("https://shop.test/checkout/step-2", target=target, title="Checkout")

    request = await _describe({"action": "click", "selector": "form button"}, page)

    assert request.action.spends_money
    assert "This may spend money." in request.message


@pytest.mark.parametrize(("key", "sends"), [("Enter", True), ("Tab", False)])
async def test_enter_in_a_form_field_submits_the_form(key: str, sends: bool) -> None:
    focused = {"role": "input", "text": "Name", "inForm": True}

    request = await _describe(
        {"action": "press", "value": key}, _Page("https://jobs.acme.test/apply/7", focused=focused)
    )

    assert request.title == f'Browser - Press {key} in "Name"'
    assert request.action.reaches_third_party is sends


@pytest.mark.parametrize(
    ("action", "element", "sends"),
    [
        ("press", {"role": "input", "text": "Search Wikipedia", "inForm": True, "searches": True}, False),
        ("click", {"role": "button", "text": "Search", "inForm": True, "searches": True}, False),
        ("click", {"role": "button", "text": "Send", "inForm": True, "searches": True}, True),
    ],
)
async def test_a_search_form_looks_something_up_and_sends_nothing(action: str, element: dict, sends: bool) -> None:
    """Enter in Wikipedia's search box counted as a send, so a step list stopped before every search."""
    page = _Page("https://en.wikipedia.org/wiki/Main_Page", target=element, focused=element)

    request = await _describe({"action": action, "value": "Enter", "selector": "form *"}, page)

    assert request.action.reaches_third_party is sends


async def test_a_search_button_named_by_uid_is_still_a_search() -> None:
    """The tree names the element; the page script, given the same element by selector, says it is a search."""
    tree = 'uid=n1 form\n  uid=n2 searchbox "Search Wikipedia"\n  uid=n3 button "Search"\n'
    target = {"role": "button", "text": "Search", "inForm": True, "searches": True}
    page = _Page("https://en.wikipedia.org/", target=target, tree=tree)

    request = await _describe({"action": "click", "uid": "n3", "selector": '[data-north-uid="n3"]'}, page)

    assert request.title == 'Browser - Click "Search"'
    assert not request.action.reaches_third_party


async def test_typing_is_not_sending_and_the_card_shows_the_value() -> None:
    request = await _describe({"action": "fill", "uid": "n2", "value": "Ada"}, _Page("https://jobs.acme.test/apply/7"))

    assert 'with "Ada"' in request.message
    assert not request.action.reaches_third_party


async def test_a_page_north_cannot_read_still_asks_and_says_so() -> None:
    request = await _describe({"action": "click", "uid": "n10"}, _unreadable)

    assert request is not None
    assert request.title == "Browser - Click n10"
    assert "could not read the page" in request.message


async def test_the_same_button_on_the_same_page_is_the_same_action_whatever_the_query() -> None:
    """So a decision you took replays - but only for that button on that page."""
    first = await _describe({"action": "click", "uid": "n11"}, _Page("https://jobs.acme.test/apply/7?s=1"))
    again = await _describe({"action": "click", "uid": "n11"}, _Page("https://jobs.acme.test/apply/7?s=2"))
    other = await _describe({"action": "click", "uid": "n20"}, _Page("https://jobs.acme.test/apply/7?s=1"))

    assert first.action.describe() == again.action.describe()
    assert first.action.describe() != other.action.describe()


async def test_a_send_keeps_the_query_that_says_to_whom() -> None:
    """LinkedIn's invite dialog names the person only in its query: one send per person, not per run.

    Without the query every "Send invitation" was one action, so after the first send of a run
    north refused each next one as a repeat (2026-11-19: 1 of 10 sent). A true retry of the same
    send has the same address, so it is still one action.
    """
    target = {"role": "button", "text": "Send invitation", "inForm": True}

    def invite(person: str) -> _Page:
        return _Page(f"https://www.linkedin.com/preload/custom-invite/?vanityName={person}", target=target)

    first = await _describe({"action": "click", "selector": "button.send"}, invite("andrewwdye"))
    retry = await _describe({"action": "click", "selector": "button.send"}, invite("andrewwdye"))
    next_person = await _describe({"action": "click", "selector": "button.send"}, invite("evan-cox"))

    assert first.action.reaches_third_party
    assert first.action.describe() == retry.action.describe()
    assert first.action.describe() != next_person.action.describe()
    assert "vanityName=andrewwdye" in first.action.summary


async def test_a_selector_reaches_the_page_script_as_a_literal() -> None:
    page = _Page("https://x.test/")
    selector = "button[aria-label=\"Send\"]'); alert(1); ('"

    await _describe({"action": "click", "selector": selector}, page)

    script = page.commands[0][-1]
    assert json.dumps(selector) in script


async def test_opening_a_page_in_your_own_browser_says_so_without_looking() -> None:
    page = _Page("https://x.test/")

    request = await _describe({"action": "goto", "url": "https://mail.test/", "browser_context": "existing"}, page)

    assert page.commands == []
    assert request.title == "Browser - Open https://mail.test/"
    assert "your own browser" in request.message


async def test_a_script_that_may_change_the_page_is_checked_each_time(tmp_path) -> None:
    """Nine LinkedIn invitations went out as scripts under a standing rule for scripts (2026-11-23).

    A click on "Send invitation" was checked each time; a script that clicked it was not. A script that
    Chrome proved only reads never gets here: BrowserTool decides it as a read.
    """
    from dataclasses import replace

    from approval import standing_rules
    from approval.approval_memory import ApprovalMemory
    from approval.models import ApprovalDecision, Card, CardType, DecidedBy
    from approval.policy import Answer

    class _Decider:
        async def rule(self, action, session=None):
            return Answer(ApprovalDecision.APPROVED, "", "the decider looked at it", DecidedBy.MEMORY_DECIDER)

    js = "document.querySelector('#interop-outlet').shadowRoot.querySelector('button.send').click()"
    request = await _describe({"action": "eval", "js": js}, _Page("https://www.linkedin.com/in/ada/"))

    assert request.action.reaches_third_party
    assert "it is checked each time" in request.message and js in request.message

    scope = "browser eval on linkedin.com in profile p1 (3f2a00000000)"
    memory = ApprovalMemory(tmp_path / "memory.db")
    card = Card.new(type=CardType.APPROVAL, task_id="t1", agent="browser", title="Browser", message="eval")
    standing_rules.keep("browser", scope, ApprovalDecision.APPROVED, memory, card)
    policy = ApprovalPolicy(mode_provider=lambda: ApprovalMode.AUTONOMOUS, approval_memory=memory, decider=_Decider())

    ruling = await policy.rule(replace(request.action, rule_scope=scope), "t1")

    assert ruling.decided_by == DecidedBy.MEMORY_DECIDER  # your rule for scripts did not decide it


async def test_an_upload_names_the_file_and_counts_as_sending_it() -> None:
    page = _Page("https://jobs.acme.test/apply/7")

    request = await _describe(
        {"action": "upload", "selector": "[name=resume]", "filename": "/Users/me/Resume.pdf"}, page
    )

    assert request.action.reaches_third_party
    assert "Upload a file to" in request.title
    assert "/Users/me/Resume.pdf" in request.message


@pytest.mark.parametrize(
    ("words", "amount", "kind"),
    [("Pay $20.00", "$ 20.00", 'Click "Pay <amount>"'), ("Pay now", "", 'Click "Pay now"')],
)
async def test_a_payment_states_the_amount_its_button_names(words: str, amount: str, kind: str) -> None:
    """A rule compares it with your limit. The page may show other figures; only the button's counts."""
    page = _Page("https://shop.test/checkout", target={"role": "button", "text": words, "inForm": True})

    request = await _describe({"action": "click", "selector": "button"}, page)

    assert request.action.spends_money and request.action.amount == amount
    assert request.action.kind_of == f"browser {kind} on shop.test"
