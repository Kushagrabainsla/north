import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { CapabilityName, capabilityColumns, mcpServer, skillRunsAs, sourceLabel } from "./capabilities";
import type { SkillExecution } from "./capabilities";

const contract = (tools: string[]): SkillExecution => ({
  tools,
  approval: "never",
  inputs: {},
  outputs: {},
  success_criteria: ["Done"],
});

describe("how a skill runs, in the Skills list", () => {
  // The API stopped sending an agent once north ran every skill, and the
  // column read "undefined · 2 tools".
  it("says it is a flow step and counts its tools, never naming an agent", () => {
    expect(skillRunsAs(contract(["read_file", "web_search"]))).toBe("flow step · 2 tools");
    expect(skillRunsAs(contract(["read_file"]))).toBe("flow step · 1 tool");
    expect(skillRunsAs(contract(["read_file"]))).not.toContain("undefined");
  });

  it("says plain 'flow step' when the skill uses no tools", () => {
    expect(skillRunsAs(contract([]))).toBe("flow step");
  });

  it("says a skill without a contract is instructions only", () => {
    expect(skillRunsAs(null)).toBe("instructions only");
  });
});

describe("the sibling Skills, Tools and Flows tables", () => {
  it("share one column shape, differing only in the names", () => {
    const shape = (columns: ReturnType<typeof capabilityColumns>) => columns.map(({ key, width }) => [key, width]);
    expect(shape(capabilityColumns("Skill", "Runs as"))).toEqual(shape(capabilityColumns("Flow", "Schedule")));
    expect(capabilityColumns("Tool", "Operation").map(column => column.label)).toEqual(["Tool", "Description", "Operation", "Updated", "Status"]);
  });

  it("names where a thing came from only when it is not built in", () => {
    // "built-in" on 48 of 48 skills said nothing.
    expect(renderToStaticMarkup(createElement(CapabilityName, { name: "daily-brief", source: "builtin" }))).toBe("<b>daily-brief</b>");
    expect(renderToStaticMarkup(createElement(CapabilityName, { name: "mine", source: "learned" }))).toBe('<b>mine</b><span class="kit-badge">learned</span>');
    expect(sourceLabel("learned")).toBe("learned");
  });
});

describe("an MCP tool on the Tools page", () => {
  // Opening one asked the server for its code, which lives in the MCP server: a 404, and nothing opened.
  it("is told apart by its source, which names the server", () => {
    expect(mcpServer("MCP: gmail")).toBe("gmail");
    expect(mcpServer("built-in")).toBe("");
    expect(mcpServer("learned")).toBe("");
  });

  it("shows what it does and which server runs it, with no code to edit", async () => {
    const { McpToolDetail } = await import("./Tools");
    const html = renderToStaticMarkup(createElement(McpToolDetail, {
      tool: { name: "mcp__gmail__search", description: "Search Gmail messages.", source: "MCP: gmail", status: "active", mutating: false },
      server: "gmail",
    }));
    expect(html).toContain("Search Gmail messages.");
    expect(html).toContain("<b>gmail</b>");
    expect(html).not.toContain("textarea");
    expect(html).not.toContain("checkbox");
  });

  // North reads each changing tool one time. You see the answer, and you can correct it.
  it("shows if one call sends or spends, who said so, and two boxes to correct it", async () => {
    const { McpToolDetail } = await import("./Tools");
    const { readingSource } = await import("../mcpServers");
    const reading = { sends: true, spends: false, reason: "Sends an email to the recipients.", by: "north" };
    const html = renderToStaticMarkup(createElement(McpToolDetail, {
      tool: { name: "mcp__gmail__send_message", description: "Send an email.", source: "MCP: gmail", status: "active", mutating: true, reading },
      server: "gmail",
      onCorrect: () => undefined,
    }));
    expect(html).toContain("Sends something to another person");
    expect(html).toContain("Spends money");
    expect(html).toContain("Sends an email to the recipients.");
    expect(html.match(/type="checkbox"/g)).toHaveLength(2);
    expect(html.match(/checked=""/g)).toHaveLength(1);
    expect(readingSource(reading)).toBe("North read this from the tool's description. Sends an email to the recipients.");
    expect(readingSource({ ...reading, by: "you" })).toBe("You set this.");
    expect(readingSource({ ...reading, by: "" })).toBe("North has not read this tool yet, so it counts as one that sends.");
  });
});
