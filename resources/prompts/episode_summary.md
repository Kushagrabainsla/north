Write a note about this finished task for an agent that will do similar work later. Its outcome: {outcome}.

Reply with JSON only. Four short plain-text values, at most 80 words in all:
- "asked": what the user wanted, with the specifics that matter - sources, files, names, limits.
- "did": the approach, and the tools or sources that produced the result.
- "result": the key output or decision; if it did not succeed, the exact reason. An answer that goes stale - the time, a price, today's news - is described, not quoted: a later agent would read it as still true.
- "next_time": something a later run could use that the task itself does not say - a source that worked, a mistake to avoid, a preference the user showed. Write "nothing new" when the task went as asked and taught nothing.

Use only what the task and result below say; never guess.

Task: {prompt}

Result: {result}
