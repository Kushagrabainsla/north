// One row for a ledger event on Tasks and in a chat turn. The dashboard's activity strip,
// which used these rows in a short form, is gone (issue #81): its rows said nothing.

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { callPurpose, callUsage, EventRow } from "./events";
import type { LedgerEntry } from "./types";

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
