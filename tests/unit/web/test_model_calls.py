"""Each of the agent's model calls says what it decided, on the task page.

A model-call row held the model, the tokens and the time: a research briefing's
timeline was 25 rows of "Model call: the agent's next step", and none said what
the call did. What it did is in the agent run's events.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from web.model_calls import action_target, decisions


def _call(run: str, tokens_in: int, duration: int, row: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=row,
        action="inference_call",
        output="north",
        run_id=run,
        tokens_in=tokens_in,
        tokens_out=10,
        duration_ms=duration,
    )


def _event(kind: str, at: str, **data) -> dict:
    return {"event": kind, "timestamp": at, "data": {**data, "timestamp": at}}


def _turn(at: str, tokens_in: int, duration: int, component: str = "north") -> dict:
    return _event("inference_call", at, component=component, tokens_in=tokens_in, tokens_out=10, duration_ms=duration)


def test_a_call_carries_the_tools_it_called_with_their_inputs_and_results() -> None:
    events = [
        _turn("2026-12-08T15:00:01", 100, 900),
        _event("tool_called", "2026-12-08T15:00:02", tool="bash", params={"command": "ls ~/notes"}),
        _event("tool_result", "2026-12-08T15:00:03", tool="bash", success=True, formatted="a.md\nb.md"),
        _turn("2026-12-08T15:00:04", 200, 800),
    ]

    decided = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {})

    step = decided["row1"]["steps"][0]
    assert (step["tool"], step["target"], step["ok"], step["result"]) == ("bash", "ls ~/notes", True, "a.md\nb.md")
    assert '"command": "ls ~/notes"' in step["input"]


def test_events_stored_out_of_order_still_join_by_when_they_were_emitted() -> None:
    """Rows reach the event store out of order now and then: a tool call landed before its own model call."""
    events = [
        _event("tool_called", "2026-12-08T15:00:28.036", tool="fetch_url", params={"url": "https://a.org/q"}),
        _turn("2026-12-08T15:00:28.033", 300, 2148),
    ]

    decided = decisions([_call("r1", 300, 2148, "row1")], {"r1": events}, {})

    assert decided["row1"]["steps"][0]["tool"] == "fetch_url"


def test_the_last_call_that_called_no_tool_gave_the_answer() -> None:
    events = [_turn("2026-12-08T15:00:01", 100, 900)]

    decided = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {"r1": '{"file": "brief.md"}'})

    assert decided["row1"] == {"answer": '{"file": "brief.md"}'}


def test_a_shortening_call_inside_the_loop_is_not_a_turn() -> None:
    """``north:compact`` runs between turns; it must not take the next turn's tool calls."""
    events = [
        _turn("2026-12-08T15:00:01", 100, 900),
        _turn("2026-12-08T15:00:02", 50, 300, component="north:compact"),
        _event("tool_called", "2026-12-08T15:00:03", tool="write_file", params={"path": "/tmp/x.md"}),
    ]

    decided = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {})

    assert decided["row1"]["steps"][0]["tool"] == "write_file"


def test_a_call_whose_events_were_pruned_is_shown_as_before() -> None:
    assert decisions([_call("r1", 100, 900, "row1")], {}, {}) == {}


def test_an_address_keeps_its_query_and_the_home_folder_reads_as_a_tilde() -> None:
    query = {"url": "https://export.arxiv.org/api/query", "params": {"search_query": 'all:"World Models"'}}
    assert action_target(query) == 'https://export.arxiv.org/api/query?search_query=all:"World Models"'
    assert action_target({"path": f"{Path.home()}/.north/news/a.md"}) == "~/.north/news/a.md"
    assert action_target({"limit": 5}) == ""


def test_a_result_with_no_text_shows_its_own_fields() -> None:
    events = [
        _turn("2026-12-08T15:00:01", 100, 900),
        _event("tool_called", "2026-12-08T15:00:02", tool="find_tools", params={"query": "write"}),
        _event("tool_result", "2026-12-08T15:00:03", tool="find_tools", success=True, matches=[{"name": "write_file"}]),
    ]

    step = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {})["row1"]["steps"][0]

    assert "write_file" in step["result"]
    assert "success" not in step["result"]


def test_a_secret_in_a_tool_input_is_hidden() -> None:
    events = [
        _turn("2026-12-08T15:00:01", 100, 900),
        _event(
            "tool_called", "2026-12-08T15:00:02", tool="bash", params={"command": "export API_KEY=sk_abcdefgh12345678"}
        ),
    ]

    step = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {})["row1"]["steps"][0]

    assert "sk_abcdefgh12345678" not in step["input"]
    assert "sk_abcdefgh12345678" not in step["target"]


def test_a_call_is_titled_by_its_purpose_or_else_by_fixed_words_for_its_tool() -> None:
    """The model may say what a call does; old calls and models that skip it get words for the tool."""
    events = [
        _turn("2026-12-08T15:00:01", 100, 900),
        _event(
            "tool_called",
            "2026-12-08T15:00:02",
            tool="bash",
            params={"command": "find ~/.north/news/research -mtime -14"},
            purpose="Read the last 14 days of briefings",
        ),
        _event(
            "tool_called", "2026-12-08T15:00:02", tool="fetch_url", params={"url": "https://export.arxiv.org/api/q"}
        ),
        _event("tool_called", "2026-12-08T15:00:02", tool="new_tool", params={}),
    ]

    steps = decisions([_call("r1", 100, 900, "row1")], {"r1": events}, {})["row1"]["steps"]

    assert [step["title"] for step in steps] == [
        "Read the last 14 days of briefings",
        "Fetched export.arxiv.org",
        "Used new_tool",
    ]


def test_fixed_words_name_the_file_or_the_query() -> None:
    from web.model_calls import fixed_wording

    assert fixed_wording("write_file", {"path": "/x/2026-12-08.md"}) == "Wrote 2026-12-08.md"
    assert fixed_wording("web_search", {"query": "llama.cpp release"}) == 'Searched the web for "llama.cpp release"'
    assert fixed_wording("web_search", {}) == "Searched the web"
