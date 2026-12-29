// The one piece of real logic on the merged page: putting the ledger back into
// the runs it came from. The ledger is a flat stream ordered newest-first, and
// every field the task list shows has to be recovered from it.

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { turnStatus } from "./Chat";
import { callSummary, formatDuration, ledgerPath, summarise, TASK_PAGE, taskSpan, taskStatus, Tasks } from "./Tasks";
import statusTable from "./taskStatus.table.json";
import { ArtifactGrid } from "./Artifacts";
import type { AgentRun, Artifact, LedgerEntry } from "../types";

// What each endpoint returns in the render tests; a path left out is still loading.
const served = vi.hoisted(() => ({ data: {} as Record<string, unknown> }));
vi.mock("../hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../hooks")>(),
  useResource: (path: string) => ({ data: served.data[path] ?? null, loading: !(path in served.data), error: "", reload: async () => {} }),
}));

const page = (url: string) => renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [url] },
  createElement(Routes, null,
    createElement(Route, { path: "/tasks", element: createElement(Tasks) }),
    createElement(Route, { path: "/tasks/:taskId", element: createElement(Tasks) }))));

let counter = 0;
const entry = (over: Partial<LedgerEntry>): LedgerEntry => ({
  id: `e${counter++}`,
  timestamp: "2026-09-09T00:00:00Z",
  source: "agent",
  ...over,
});

describe("grouping the ledger back into tasks", () => {
  it("finds the prompt at the far end of a newest-first stream", () => {
    // The naive read - "the first task_received" - works only because the
    // stream happens to be reversed, and silently picks a retry's prompt when
    // it is not.
    const [task] = summarise([
      entry({ task_id: "t1", action: "task_completed", status: "completed" }),
      entry({ task_id: "t1", action: "agent_completed" }),
      entry({ task_id: "t1", action: "task_received", input: "Book the flight" }),
    ]);

    expect(task.prompt).toBe("Book the flight");
  });

  it("lists as agents only the agents that worked on the task", () => {
    const [task] = summarise([
      entry({ task_id: "t1", source: "agent", agent: "general", action: "agent_completed" }),
      entry({ task_id: "t1", source: "inference_router", agent: "agent", action: "inference_call" }),
      entry({ task_id: "t1", source: "approval", agent: "kasa", action: "approval_responded: approved" }),
      entry({ task_id: "t1", source: "prompt", agent: "user", action: "user_message" }),
      entry({ task_id: "t1", source: "inference_router", agent: "planning", action: "inference_call" }),
    ]);

    expect(task.agents).toEqual(["general"]);
  });

  it("falls back to the id when no prompt was recorded", () => {
    expect(summarise([entry({ task_id: "t1", action: "agent_started" })])[0].prompt).toBe("t1");
  });

  it("takes the status from whichever entry ended the task", () => {
    const [task] = summarise([
      entry({ task_id: "t1", action: "task_failed", status: "failed" }),
      entry({ task_id: "t1", action: "agent_completed", status: "completed" }),
    ]);

    expect(task.status).toBe("failed");
  });

  it("reads a task with no ending as still running", () => {
    expect(summarise([entry({ task_id: "t1", action: "agent_started" })])[0].status).toBe("running");
  });

  it("shows queued and retrying lifecycle states instead of generic running", () => {
    expect(summarise([entry({ task_id: "t1", action: "task_queued", status: "pending" })])[0].status).toBe("queued");
    expect(summarise([entry({ task_id: "t1", action: "task_retrying", status: "pending" })])[0].status).toBe("retrying");
  });

  it("shows exhausted recovery as needs attention", () => {
    expect(summarise([entry({ task_id: "t1", action: "task_needs_attention", status: "failed" })])[0].status)
      .toBe("needs_attention");
  });

  it("keeps each task's events with that task", () => {
    const tasks = summarise([
      entry({ task_id: "t1", action: "task_received", input: "one" }),
      entry({ task_id: "t2", action: "task_received", input: "two" }),
      entry({ task_id: "t1", action: "agent_started" }),
    ]);

    expect(tasks.map(t => t.id)).toEqual(["t1", "t2"]);
    expect(tasks[0].entries).toHaveLength(2);
  });

  it("lists each agent once, in the order it first appears", () => {
    const [task] = summarise([
      entry({ task_id: "t1", agent: "coder" }),
      entry({ task_id: "t1", agent: "reviewer" }),
      entry({ task_id: "t1", agent: "coder" }),
    ]);

    expect(task.agents).toEqual(["coder", "reviewer"]);
  });

  it("leaves out events that belong to no task", () => {
    // north's own events - startup, cron ticks, recovery sweeps. They are not
    // runs, which is why the page keeps a second view for them.
    expect(summarise([entry({ action: "startup_recovery_sweep" }), entry({ task_id: "", action: "boot" })])).toEqual([]);
  });
});

describe("a task's status, from its rows", () => {
  // The same table is run against `status_of` in ledger/status.py (tests/unit/ledger/test_status.py).
  it.each(statusTable)("$name is $status", ({ actions, status }) => {
    const rows = actions.map((action, index) => ({ id: `e${index}`, timestamp: "2026-12-25T10:00:00Z", source: "system", task_id: "t1", action })) as LedgerEntry[];

    expect(taskStatus(rows)).toBe(status);
  });
});

describe("a task whose work was blocked", () => {
  it("is listed as blocked, not as completed work, as the chat shows it", () => {
    const rows = [
      { id: "e2", timestamp: "2026-11-02T10:00:01Z", source: "system", task_id: "t1", action: "task_completed", error_type: "blocked" },
      { id: "e1", timestamp: "2026-11-02T10:00:00Z", source: "prompt", task_id: "t1", action: "task_received", input: "save my plan" },
    ] as LedgerEntry[];

    expect(taskStatus(rows)).toBe("blocked");
    expect(turnStatus("completed", false, "blocked")).toBe("blocked");
  });
});

describe("a task that was paused and started again", () => {
  it("is running, not paused, until it ends", () => {
    const rows = [
      { id: "e3", timestamp: "2026-12-09T10:05:00Z", source: "flow", task_id: "t1", action: "task_resumed" },
      { id: "e2", timestamp: "2026-12-09T10:01:00Z", source: "flow", task_id: "t1", action: "task_paused" },
      { id: "e1", timestamp: "2026-12-09T10:00:00Z", source: "flow", task_id: "t1", action: "task_received", input: "daily-news-briefing: scheduled flow run" },
    ] as LedgerEntry[];

    expect(taskStatus(rows)).toBe("running");
    expect(summarise(rows)[0].prompt).toBe("daily-news-briefing: scheduled flow run");
  });
});

describe("the task list", () => {
  it("keeps its header while the ledger loads", () => {
    served.data = {};
    const html = page("/tasks");
    expect(html).toContain("<h1>Tasks</h1>");
    expect(html).toContain("+ New task");
    expect(html).toContain("kit-loading");
  });

  it("lists each task as a row that opens it, under the kit's tabs and search", () => {
    served.data = { "/orchestrator/ledger?tasks=100": [
      { id: "e1", timestamp: "2026-11-02T10:00:00Z", source: "prompt", task_id: "t1", action: "task_received", input: "Book the flight" },
    ] };
    const html = page("/tasks");
    expect(html).toContain('role="tablist" aria-label="Task views"');
    expect(html).toContain('aria-selected="true" class="kit-tab kit-tab-active">All work');
    expect(html).toContain('aria-label="Filter tasks"');
    expect(html).toMatch(/<a class="kit-table-open" href="\/tasks\/t1"[^>]*>.*Book the flight/);
  });

  it("says why the list is empty", () => {
    served.data = { "/orchestrator/ledger?tasks=100": [] };
    expect(page("/tasks")).toContain("No task history yet.");
  });

  it("offers more tasks when a full page came back, and not when fewer did", () => {
    const tasks = (n: number) => Array.from({ length: n }, (_, i) =>
      ({ id: `e${i}`, timestamp: "2026-11-02T10:00:00Z", source: "prompt", task_id: `t${i}`, action: "task_received", input: `Task ${i}` }));
    served.data = { "/orchestrator/ledger?tasks=100": tasks(TASK_PAGE) };
    expect(page("/tasks")).toContain(`Show ${TASK_PAGE} more tasks`);
    served.data = { "/orchestrator/ledger?tasks=100": tasks(3) };
    expect(page("/tasks")).not.toContain("more tasks");
  });
});

describe("where the list's data comes from", () => {
  // The latest 500 events were 16 of 421 tasks, about a day and a half; older tasks could not be found.
  it("asks the server for whole tasks, and searches there", () => {
    expect(ledgerPath("all", "", 100)).toBe("/orchestrator/ledger?tasks=100");
    expect(ledgerPath("completed", "paneer tikka", 200)).toBe("/orchestrator/ledger?tasks=200&q=paneer%20tikka");
  });

  it("keeps the raw stream for Everything, and searches all of it", () => {
    expect(ledgerPath("everything", "", 100)).toBe("/orchestrator/ledger?limit=500");
    expect(ledgerPath("everything", "nightly", 100)).toBe("/orchestrator/ledger/search?q=nightly&limit=200");
  });
});

describe("one task's page", () => {
  it("keeps its header and the way back while the task loads", () => {
    served.data = {};
    const html = page("/tasks/t1");
    expect(html).toContain("<h1>t1</h1>");
    expect(html).toContain('<a class="kit-back" href="/tasks" data-discover="true">← Tasks</a>');
    expect(html).toContain("kit-loading");
  });
});

// The page said the same figures in three panels; now each is said once, at the top.
describe("a task's figures", () => {
  it("says how long it took", () => {
    expect(formatDuration(49_000)).toBe("49s");
    expect(formatDuration(123_000)).toBe("2m 3s");
    expect(formatDuration(3_840_000)).toBe("1h 4m");
    const span = taskSpan([{ timestamp: "2026-12-08T15:02:03Z" }, { timestamp: "2026-12-08T15:00:00Z" }] as LedgerEntry[]);
    expect(span?.ms).toBe(123_000);
  });

  it("puts every model call in one line: tokens, the cache share and each kind", () => {
    const category = (name: string, calls: number, tokensIn: number, cached: number) =>
      ({ category: name, calls, tokens_in: tokensIn, tokens_out: 0, cached_tokens: cached, cost_usd: 0, unpriced_calls: 0, components: [], models: [] });
    expect(callSummary([category("agent", 20, 500_000, 420_000), category("memory", 2, 40_000, 0)]))
      .toEqual({ calls: 22, detail: "540k tokens · 78% from the cache · 20 agent, 2 memory" });
    expect(callSummary([])).toEqual({ calls: 0, detail: "" });
  });
});

describe("what a task produced", () => {
  it("shows each file as a card that opens the file's own page", () => {
    const file = { id: "a1", name: "plan.md", kind: "notes", task: "t1", media_type: "text/markdown", updated_at: 0 } as Artifact;
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(ArtifactGrid, { files: [file] })));
    expect(html).toContain('class="kit-card-grid"');
    expect(html).toMatch(/<a class="kit-card-head" href="\/artifacts\/a1"[^>]*><span class="kit-card-icon">✎<\/span><b>plan.md<\/b><small>notes<\/small><\/a>/);
  });
});
