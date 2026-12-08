// Each list row's ⋯ menu, and the same items on the thing's own page. Before, create, edit and delete
// were inside a pop-up, and only for some things; the row did not say what it could do.

import { describe, expect, it } from "vitest";
import { flowMenu, flowPath } from "./Flows";
import { skillMenu, skillPath } from "./Skills";
import { toolMenu, toolPath } from "./Tools";
import type { SkillSummary, ToolSummary } from "./capabilities";

const skill = (source: string, overrides_builtin = false): SkillSummary => ({
  name: "digest", description: "", source, version: "1", status: "active", domains: [], execution: null, overrides_builtin,
});
const tool = (source: string): ToolSummary => ({ name: "search", description: "", source, status: "active", mutating: false });
const flow = (source: string, status = "active") => ({ name: "nightly", description: "", source, status, domains: [], steps: 1 });
const labels = (items: { label: string; danger?: boolean }[]) => items.map(item => (item.danger ? `!${item.label}` : item.label));
const none = () => undefined;

describe("a row's ⋯ menu", () => {
  it("deletes your own skill, restores a built-in you changed, and has nothing to remove on a built-in", () => {
    expect(labels(skillMenu(skill("learned"), none))).toEqual(["!Delete"]);
    expect(labels(skillMenu(skill("learned", true), none))).toEqual(["!Restore built-in"]);
    expect(skillMenu(skill("builtin"), none)).toEqual([]);
  });

  it("deletes your own tool, and sends an MCP tool to its server's settings", () => {
    expect(labels(toolMenu(tool("learned"), none, none))).toEqual(["!Delete"]);
    expect(labels(toolMenu(tool("MCP: gmail"), none, none))).toEqual(["Manage server in Settings"]);
    expect(toolMenu(tool("built-in"), none, none)).toEqual([]);
  });

  it("runs an active flow, copies a built-in one, and deletes only your own", () => {
    const act = { run: none, customize: none, remove: none };
    expect(labels(flowMenu(flow("learned"), act))).toEqual(["Run now", "!Delete"]);
    expect(labels(flowMenu(flow("learned", "candidate"), act))).toEqual(["!Delete"]);
    expect(labels(flowMenu(flow("builtin"), act))).toEqual(["Run now", "Customize"]);
    // On the flow's own page, Run now and Customize are buttons already.
    expect(labels(flowMenu(flow("learned"), act, true))).toEqual(["!Delete"]);
  });
});

describe("each thing's own page", () => {
  it("has a link of its own", () => {
    expect(skillPath("daily-brief")).toBe("/skills/daily-brief");
    expect(toolPath("mcp__gmail__send")).toBe("/tools/mcp__gmail__send");
    expect(flowPath("nightly-check")).toBe("/flows/nightly-check");
  });
});
