"""What a run says when it used all its steps without an answer.

It ended with one line, "Reached the maximum number of reasoning steps without a final answer.", and
the work of 120 steps was lost to the person reading it. Now it gets one more model call, for writing
only, to say what it finished and what is left. That it stopped at the limit is stated by north, not
by the model, and a call that writes nothing leaves a list of the tools that worked.
"""

from __future__ import annotations

# Models in the middle of work ask for one more tool. The second time it is told that the call did not run.
SUMMARY_TRIES = 2

SUMMARY_LINE = "Stopped at the step limit, before it finished"

WRITE_SUMMARY = (
    "You have used every step this task may take, so you can do no more work in it. No tool call will run now. "
    "Write your last message to the user, in plain words:\n"
    "1. What is finished, with where to find it (files, links, ids). Only what a tool result above shows was done.\n"
    "2. What is not finished, and where you stopped. Name anything left half done or not checked.\n"
    "3. The next thing to do.\n"
    "Keep it short. Do not say that you will go on: you cannot, until the user writes again."
)

NOT_RUN = "Not run: this task has no steps left. Write the summary as text, with no tool call."


def limit_answer(steps: int, summary: str, tool_calls: dict[str, int]) -> str:
    """The run's answer: that it stopped, then *summary*, or what north itself counted when there is none."""
    stopped = f"**North stopped at its limit of {steps} steps, before this was finished.**"
    if summary:
        return f"{stopped}\n\n{summary}"
    if not tool_calls:
        return f"{stopped} No tool call had worked, and north could not write a summary."
    worked = ", ".join(f"{name} ({count})" for name, count in tool_calls.items())
    return f"{stopped} It could not write a summary. The tools that worked, and how often: {worked}."
