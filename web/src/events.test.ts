// One row for a ledger event on Tasks and in a chat turn. The dashboard's activity strip,
// which used these rows in a short form, is gone (issue #81): its rows said nothing.

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { callPurpose, callTitle, callUsage, EventRow, fallbackWords, promptBreakdown, runLabel, stepDetail, TaskTimeline, timelineBlocks, walkMattered, withRouting } from "./events";
import type { AgentRun, LedgerEntry, RoutingDecision } from "./types";

const entry = { id: "e1", action: "tool_called", source: "agent", agent: "north", status: "failed", task_id: "t1",
  timestamp: new Date().toISOString(), output: "not found", input: "", model_used: "glm", duration_ms: 1500 } as unknown as LedgerEntry;
const html = (props: Record<string, unknown>) =>
  renderToStaticMarkup(createElement(MemoryRouter, null, createElement(EventRow, { entry, ...props })));

describe("an event row", () => {
  it("says what happened, how it ended in its colour, and what it returned", () => {
    const row = html({});
    expect(row).toContain("tool called");
    expect(row).toContain('kit-status kit-tone-bad">failed</span>');
    expect(row).toContain("not found");
    expect(row).toContain("1.5s");
    expect(row).not.toContain("/tasks/t1");
  });

  it("links its task in the unscoped stream", () => {
    expect(html({ showTask: true })).toContain('href="/tasks/t1"');
  });
});

// A model-call row read "inference call" with its part's id ("approval_decider") as its text,
// and never showed the tokens or the cost that the row holds.
describe("a model-call row", () => {
  const call = { ...entry, action: "inference_call", source: "inference_router", agent: "review", status: "completed",
    output: "approval_decider", model_used: "gpt-6.2-astra", tokens_in: 4998, cached_tokens: 4096, tokens_out: 58,
    cost_usd: 0.0021, duration_ms: 3292 } as unknown as LedgerEntry;
  const row = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(EventRow, { entry: call })));

  it("says what the model was called for, in words", () => {
    expect(row).toContain("Model call: an approval decision");
    expect(row).not.toContain("approval_decider");
  });

  it("shows the model, the tokens with the cached part, the cost and the time", () => {
    for (const fact of ["gpt-6.2-astra", "4,998 in, 4,096 cached", "58 out", "$0.0021", "3.3s"]) expect(row).toContain(fact);
  });

  it("names a nested part by what it does inside the outer one, and an unknown part by its own words", () => {
    expect(callPurpose("north:compact")).toBe("shortening the history");
    expect(callPurpose("north_star_checker")).toBe("a check against your goals");
    expect(callPurpose("new_part")).toBe("new part");
  });

  it("says nothing about cost when none was recorded: a subscription is not a free model", () => {
    expect(callUsage({ ...call, cost_usd: 0 })).not.toContain("free");
  });
});

// A task's timeline was 25 rows of "Model call: the agent's next step". The task page now knows what
// each call decided, and the row says it; a click opens the tool's input and result.
describe("a model call that says what it did", () => {
  const call = { id: "c1", action: "inference_call", source: "inference_router", agent: "agent", status: "completed",
    output: "north", timestamp: new Date().toISOString(), model_used: "gpt-6-luna", tokens_in: 42590, tokens_out: 76 } as LedgerEntry;
  const fetched = { tool: "fetch_url", title: 'Searched arXiv for "World Models"', target: 'https://export.arxiv.org/api/query?search_query=all:"World Models"', input: "{}", ok: true, result: "<feed>" };
  const row = (decided: LedgerEntry["decided"]) =>
    renderToStaticMarkup(createElement(MemoryRouter, null, createElement(EventRow, { entry: { ...call, decided } })));

  it("is titled by what it did in words, and its detail is the tool and what the tool acted on", () => {
    expect(callTitle({ ...call, decided: { steps: [fetched] } })).toBe('Searched arXiv for "World Models"');
    expect(stepDetail(fetched)).toBe('fetch_url · export.arxiv.org/api/query?search_query=all:"World Models"');
    expect(row({ steps: [fetched] })).toContain("model call");
  });

  it("counts the other tools of the same call", () => {
    expect(callTitle({ ...call, decided: { steps: [fetched, { ...fetched, tool: "bash" }] } })).toMatch(/ and 1 more$/);
  });

  it("names a failed tool and its error under the title", () => {
    expect(row({ steps: [{ ...fetched, tool: "find_tools", ok: false, result: "No tools matched" }] }))
      .toContain("find_tools failed: No tools matched");
  });

  it("reads Answered when it gave the answer, and says why it was called when nothing is known", () => {
    expect(callTitle({ ...call, decided: { answer: "{}" } })).toBe("Answered");
    expect(callTitle(call)).toBe("Model call: the agent's next step");
  });

  it("opens on a click, and only then shows the input", () => {
    const closed = row({ steps: [fetched] });
    expect(closed).toContain('class="kit-row-open"');
    expect(closed).not.toContain("kit-code");
  });
});

describe("a task's timeline", () => {
  const at = (id: string, run?: string, action = "inference_call") =>
    ({ id, run_id: run, action, source: "x", timestamp: "2026-12-08T15:00:00Z" }) as LedgerEntry;

  it("keeps each agent run's rows together, so a late call of run 1 does not land inside run 2", () => {
    const blocks = timelineBlocks([at("start", undefined, "task_received"), at("a1", "r1"), at("b1", "r2"), at("a2", "r1"), at("end", undefined, "task_completed")]);
    expect(blocks.map(block => [block.run, block.entries.map(entry => entry.id)])).toEqual([
      [undefined, ["start"]], ["r1", ["a1", "a2"]], ["r2", ["b1"]], [undefined, ["end"]],
    ]);
  });

  const run = { run_id: "r1", agent: "north", status: "completed", attempt: 0, duration_ms: 73000, models_used: [], tokens_in: 0,
    tokens_out: 0, cost_usd: 0, skills: [{ name: "research-paper-briefing", version: "1" }] } as AgentRun;
  const timeline = (entries: LedgerEntry[], runs: AgentRun[] = [run]) =>
    renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TaskTimeline, { entries, runs })));

  it("puts each agent run in a panel with its skill, its calls and its time, and the task's start on a quiet line", () => {
    const page = timeline([{ ...at("start", undefined, "task_received"), input: "daily-research-briefing: scheduled flow run" },
      { ...at("a1", "r1"), output: "north", tokens_in: 42590, duration_ms: 2900 }]);
    expect(page).toContain("Agent run 1");
    expect(page).toContain("research-paper-briefing · 1 model call · 73s");
    expect(page).toContain("kit-step-quiet");
    expect(page).toContain("Task started · daily-research-briefing: scheduled flow run");
    expect(page).toContain("42.6k in · 2.9s");
  });

  it("shows failed checks as a notice, and says the next run fixes them", () => {
    const page = timeline([at("a1", "r1"), { ...at("x", "r1", "step_checks_failed"), output: "brief failed 1 check, so it runs again:\n- a paper is too old" },
      at("b1", "r2")], [run, { ...run, run_id: "r2" }]);
    expect(page).toContain("kit-notice-warning");
    expect(page).toContain("- a paper is too old");
    expect(page).toContain("fixing the failed checks");
  });

  it("gives the start row no status: it said pending after the task had ended", () => {
    const started = { ...entry, action: "task_received", status: "pending", output: "", input: "daily-research-briefing: scheduled flow run" } as LedgerEntry;
    expect(renderToStaticMarkup(createElement(MemoryRouter, null, createElement(EventRow, { entry: started })))).not.toContain("pending");
  });

  it("opens a long text in full on a click, as a step's failed checks", () => {
    const failed = { ...entry, action: "step_checks_failed", status: "failed", output: "brief failed 2 checks, so it runs again:\n- a\n- b" } as LedgerEntry;
    expect(renderToStaticMarkup(createElement(MemoryRouter, null, createElement(EventRow, { entry: failed })))).toContain('class="kit-row-open"');
  });
});

// "Models tried" listed one walk per model call: 22 for a briefing, each "answered by gpt-6-luna".
describe("model routing on the timeline", () => {
  const call = (id: string, at: string, model = "gpt-6-luna") =>
    ({ id, action: "inference_call", source: "inference_router", output: "north", model_used: model, timestamp: at }) as LedgerEntry;
  const walk = (id: string, at: string, over: Partial<RoutingDecision> = {}) =>
    ({ id, part: "north", requirements: null, considered: 3, skipped: [], endpoints: 3, attempted: 1, chosen_model: "gpt-6-luna",
      chosen_provider: "openai_codex", outcome: "success", created_at: at, ...over }) as RoutingDecision;

  it("shows nothing for a walk that went straight to its model", () => {
    const rows = withRouting([call("c1", "2026-12-08T15:00:02.004Z")], [walk("w1", "2026-12-08T15:00:02.004Z")]);
    expect(rows[0].routing).toBeUndefined();
  });

  it("puts a walk where a model failed first on the call it served, and says so", () => {
    const fell = walk("w1", "2026-12-08T15:00:28.033Z", { attempted: 2, chosen_model: "glm-5.1" });
    const rows = withRouting([call("c1", "2026-12-08T15:00:02Z"), call("c2", "2026-12-08T15:00:28.034Z", "glm-5.1")], [fell]);
    expect(rows.find(row => row.id === "c2")?.routing?.id).toBe("w1");
    expect(rows.find(row => row.id === "c1")?.routing).toBeUndefined();
    expect(fallbackWords(fell)).toBe("1 model failed first; glm-5.1 answered");
  });

  it("makes a walk no model answered a failed step of its own, in time order", () => {
    const rows = withRouting([call("c1", "2026-12-08T15:00:30Z")], [walk("w1", "2026-12-08T15:00:10Z", { chosen_model: null, outcome: "exhausted" })]);
    expect(rows.map(row => row.id)).toEqual(["w1", "c1"]);
    expect(walkMattered(rows[0].routing!)).toBe(true);
    const page = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TaskTimeline, { entries: [call("c1", "2026-12-08T15:00:30Z")], runs: [],
      decisions: [walk("w1", "2026-12-08T15:00:10Z", { chosen_model: null })] })));
    expect(page).toContain("No model could answer");
  });
});

describe("an agent run's panel", () => {
  const run = { run_id: "r1", agent: "north", status: "completed", attempt: 0, duration_ms: 73700, models_used: ["gpt-6-luna"], tokens_in: 0,
    tokens_out: 0, cost_usd: 0, skills: [{ name: "research-paper-briefing", version: "1" }],
    prompt_profiles: [{ turn: 12, estimated_input_tokens: 0, actual_input_tokens: 0, output_tokens: 0, cached_tokens: 0, cache_write_tokens: 0,
      sections: { system_instructions: 6180, memory: 1813, empty: 0 } }],
    cache_summary: { telemetry: "reported", turns: 12, warm_turns: 11, cold_turns: 1, unknown_turns: 0, input_tokens: 0, cached_tokens: 0,
      uncached_input_tokens: 0, cache_write_tokens: 0, input_cache_ratio: 0.85 } } as unknown as AgentRun;

  it("names its skill, model, calls, time and cache share, as the old Agent runs panel did", () => {
    expect(runLabel(run, 13, false)).toBe("research-paper-briefing · gpt-6-luna · 13 model calls · 74s · 85% cached");
  });

  it("keeps the prompt's parts behind About", () => {
    expect(promptBreakdown(run)).toBe("Latest prompt: system instructions 6,180 · memory 1,813 tokens. 11 warm turns, 1 cold.");
  });

  it("says your answer to a card in words", () => {
    const answered = { id: "q1", action: "approval_responded: approved", source: "approval", timestamp: "2026-12-08T15:00:00Z",
      input: "question: Send the invitation?", output: "chosen_option=approved" } as LedgerEntry;
    const page = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TaskTimeline, { entries: [answered], runs: [] })));
    expect(page).toContain("You answered: approved");
    expect(page).toContain("Send the invitation?");
  });
});

describe("walks no model answered, back to back", () => {
  it("are one row with how many tries, not one row each", () => {
    const failed = (id: string, at: string) => ({ id, part: "north", requirements: null, considered: 36, skipped: [], endpoints: 36,
      attempted: 1, chosen_model: null, outcome: "exhausted", created_at: at }) as RoutingDecision;
    const rows = withRouting([], [failed("w1", "2026-12-09T08:26:00Z"), failed("w2", "2026-12-09T08:27:00Z"), failed("w3", "2026-12-09T08:28:00Z")]);
    expect(rows).toHaveLength(1);
    expect(rows[0].tries).toBe(3);
    expect(rows[0].until).toBe("2026-12-09T08:28:00Z");
  });
});
