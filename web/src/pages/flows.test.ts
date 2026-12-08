import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { DialogProvider } from "../dialog";
import { Flows } from "./Flows";

const resources: Record<string, unknown> = {
  "/web/api/flow-definitions": [
    { name: "nightly-check", description: "Check north every night.", source: "learned", status: "active", steps: 2 },
  ],
  "/web/api/skills": [],
  "/orchestrator/cron": [],
  "/orchestrator/jobs?limit=50": [],
  "/web/api/flow-runs?limit=100": [
    { run_id: "r1", flow: "nightly-check", status: "failed", trigger: "manual", started_at: "2026-12-07T08:00:00Z", steps: [] },
  ],
};

vi.mock("../hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../hooks")>(),
  useResource: (path: string | null) => ({
    data: path ? resources[path] ?? null : null, loading: false, error: "", reload: async () => {}, setData: () => {},
  }),
}));

const render = () =>
  renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DialogProvider, null, createElement(Flows))));

// Runs were listed a fourth time under the table: each flow's Runs tab, Tasks and Home already show them.
describe("the Flows page", () => {
  it("has no Recent runs panel, and still marks a flow whose last run did not finish", () => {
    const markup = render();
    expect(markup).not.toContain("Recent runs");
    expect(markup).toContain('class="last-run-bad"');
  });
});
