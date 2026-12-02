import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { DialogProvider } from "./dialog";
import { McpServers, ServerTools, serversSummary, serverStatus, toolEffect, type McpServerRow, type McpToolRow } from "./mcpServers";

const reading = (sends: boolean, spends: boolean, by = "north") => ({ sends, spends, reason: "", by });
const tool = (title: string, mutating: boolean, read: McpToolRow["reading"] = null): McpToolRow =>
  ({ name: `mcp__gmail__${title}`, title, description: `What ${title} does.`, mutating, reading: read });

const servers: McpServerRow[] = [
  {
    name: "gmail", kind: "local", target: "uvx workspace-mcp --tools gmail", keys: ["GMAIL_TOKEN"], state: "running", detail: "",
    tools: [tool("search_messages", false), tool("send_message", true, reading(true, false))],
  },
  { name: "crm", kind: "hosted", target: "https://mcp.example.com/mcp", keys: [], state: "failed", detail: "it did not answer in time", tools: [] },
  { name: "notes", kind: "local", target: "notes-mcp", keys: [], state: "off", detail: "", tools: [] },
];

vi.mock("./hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("./hooks")>(),
  useResource: () => ({ data: { servers }, loading: false, error: "", reload: async () => {} }),
}));

describe("what one call of an MCP tool does, in one word", () => {
  it("says Reads for a tool that changes nothing", () => {
    expect(toolEffect(tool("search", false))).toEqual({ label: "Reads", tone: "neutral" });
  });

  it("names a send and a spend, which always ask, in the warning colour", () => {
    expect(toolEffect(tool("send", true, reading(true, false)))).toEqual({ label: "Sends", tone: "warn" });
    expect(toolEffect(tool("buy", true, reading(false, true)))).toEqual({ label: "Spends", tone: "warn" });
    expect(toolEffect(tool("order", true, reading(true, true)))).toEqual({ label: "Sends and spends", tone: "warn" });
  });

  it("says Changes for a change that is no send and no spend", () => {
    expect(toolEffect(tool("label", true, reading(false, false, "you")))).toEqual({ label: "Changes", tone: "neutral" });
  });

  it("says when North has not read a tool, which then counts as a send", () => {
    expect(toolEffect(tool("label", true, reading(true, false, "")))).toEqual({ label: "Not read yet", tone: "warn" });
  });
});

describe("a server's state", () => {
  it("is green only for one that runs, with how many tools it gives", () => {
    expect(serverStatus(servers[0])).toEqual({ label: "Running · 2 tools", tone: "good" });
    expect(serverStatus({ state: "running", tools: [tool("search", false)] })).toEqual({ label: "Running · 1 tool", tone: "good" });
    expect(serverStatus(servers[1])).toEqual({ label: "Not working", tone: "bad" });
    expect(serverStatus(servers[2])).toEqual({ label: "Off", tone: "neutral" });
    expect(serverStatus({ state: "starting", tools: [] })).toEqual({ label: "Starting", tone: "busy" });
    expect(serverStatus({ state: "not_started", tools: [] })).toEqual({ label: "Not started", tone: "warn" });
  });

  it("is summed up for the row in Settings, a failure first", () => {
    expect(serversSummary(servers)).toEqual({ label: "1 not working", tone: "bad" });
    expect(serversSummary([servers[0]])).toEqual({ label: "1 running", tone: "good" });
    expect(serversSummary([servers[2]])).toEqual({ label: "None running", tone: "neutral" });
    expect(serversSummary([])).toEqual({ label: "None yet", tone: "neutral" });
  });
});

describe("the MCP servers panel", () => {
  const html = renderToStaticMarkup(createElement(DialogProvider, null, createElement(McpServers)));

  it("lists each server with where it is, the names of its keys, and its state", () => {
    for (const text of ["<b>gmail</b>", "uvx workspace-mcp --tools gmail", "Keys: GMAIL_TOKEN", "Running · 2 tools",
      "<b>crm</b>", "https://mcp.example.com/mcp", "Hosted", "Not working", "<b>notes</b>"]) expect(html).toContain(text);
  });

  it("says why a server does not run, and offers to start it again", () => {
    expect(html).toContain("It does not run: it did not answer in time.");
    expect(html.match(/Start again/g)).toHaveLength(1);
    expect(html.match(/>Remove</g)).toHaveLength(3);
  });

  it("keeps a server's tools closed until you ask, so a server with a hundred tools is one row", () => {
    expect(html.match(/Show tools/g)).toHaveLength(1);
    expect(html).not.toContain("send_message");
  });

  it("has the form to add a server: a name, its command or address, and its keys", () => {
    for (const text of ["Add a server", "Command or address", "Keys it needs (optional)", "It keeps the server only if it starts."]) {
      expect(html).toContain(text);
    }
    expect(html).toMatch(/<button type="submit"[^>]*disabled=""[^>]*><span>Add server<\/span>/);
  });
});

describe("a server's tools", () => {
  const render = (correcting: string) => renderToStaticMarkup(createElement(ServerTools, {
    tools: servers[0].tools, correcting, onPick: () => {}, onCorrect: () => {},
  }));

  it("says what each tool does, and offers Change only for one that changes something", () => {
    const html = render("");
    expect(html).toContain("search_messages");
    expect(html).toContain("Reads");
    expect(html).toContain("Sends");
    expect(html.match(/>Change</g)).toHaveLength(1);
    expect(html).not.toContain("checkbox");
  });

  it("shows the two boxes for the tool you picked", () => {
    const html = render("mcp__gmail__send_message");
    expect(html.match(/type="checkbox"/g)).toHaveLength(2);
    expect(html.match(/checked=""/g)).toHaveLength(1);
    expect(html).toContain("North read this from the tool");
  });
});
