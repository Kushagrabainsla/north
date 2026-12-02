import { useState } from "react";
import { api, del, post } from "./api";
import { Panel } from "./components";
import { useDialog } from "./dialog";
import { useResource } from "./hooks";
import { Button, confirmDelete, Empty, EntityForm, Field, ListRow, Loading, Notice, Stack, Status, type NoticeTone, type Tone } from "./kit";

// MCP servers: more tools for North, from servers you connect. North ships none. This panel lives here
// once: Settings shows it, and the Tools page shows the same boxes for one tool.

/** Whether one call of an MCP tool sends something to another person, or spends money. */
export interface ToolReading {
  sends: boolean;
  spends: boolean;
  reason: string;
  /** "north" read the tool, "you" set it, or "" when nobody has read it yet. */
  by: string;
}

export interface McpToolRow {
  /** The name North calls it by: mcp__<server>__<tool>. */
  name: string;
  /** The server's own name for it. */
  title: string;
  description: string;
  mutating: boolean;
  /** Only for a tool that makes changes. */
  reading: ToolReading | null;
}

export interface McpServerRow {
  name: string;
  kind: "local" | "hosted";
  /** Its command line, or its address. */
  target: string;
  /** The names of the keys it gets. North never gives a value back. */
  keys: string[];
  state: "running" | "starting" | "failed" | "off" | "not_started";
  detail: string;
  tools: McpToolRow[];
}

type Said = { tone: NoticeTone; text: string } | null;
type Correction = Pick<ToolReading, "sends" | "spends">;

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;

/** Who answered "does one call send or spend?" for an MCP tool, and why, in plain words. */
export const readingSource = (reading: ToolReading): string =>
  reading.by === "you" ? "You set this."
    : reading.by === "north" ? `North read this from the tool's description. ${reading.reason}`.trim()
    : "North has not read this tool yet, so it counts as one that sends.";

/** What one call of a tool does, in one word. Only a send or a spend always asks. */
export function toolEffect(tool: Pick<McpToolRow, "mutating" | "reading">): { label: string; tone: Tone } {
  const reading = tool.reading;
  if (!tool.mutating || !reading) return { label: "Reads", tone: "neutral" };
  if (!reading.by) return { label: "Not read yet", tone: "warn" };
  if (reading.sends && reading.spends) return { label: "Sends and spends", tone: "warn" };
  if (reading.sends) return { label: "Sends", tone: "warn" };
  if (reading.spends) return { label: "Spends", tone: "warn" };
  return { label: "Changes", tone: "neutral" };
}

/** A server's state in words and colour: only one that runs is green. */
export function serverStatus(server: Pick<McpServerRow, "state" | "tools">): { label: string; tone: Tone } {
  if (server.state === "running") return { label: `Running · ${count(server.tools.length, "tool")}`, tone: "good" };
  if (server.state === "starting") return { label: "Starting", tone: "busy" };
  if (server.state === "failed") return { label: "Not working", tone: "bad" };
  if (server.state === "off") return { label: "Off", tone: "neutral" };
  return { label: "Not started", tone: "warn" };
}

/** All servers in a few words, for the panel's label and its row in Settings. */
export function serversSummary(servers: Pick<McpServerRow, "state">[]): { label: string; tone: Tone } {
  const failed = servers.filter((server) => server.state === "failed").length;
  const running = servers.filter((server) => server.state === "running").length;
  if (failed) return { label: `${failed} not working`, tone: "bad" };
  if (running) return { label: `${running} running`, tone: "good" };
  return { label: servers.length ? "None running" : "None yet", tone: "neutral" };
}

/** The two boxes that say what one call of a changing MCP tool does. You change one only when North is wrong. */
export function ToolReadingField({ reading, onCorrect }: { reading: ToolReading; onCorrect?: (reading: Correction) => void }) {
  return (
    <Field
      label="What one call does"
      wide
      hint={<>{readingSource(reading)} North always asks before a send or a spend, and never repeats one in a task. Change a box only if it is wrong.</>}
    >
      <Stack gap="sm">
        <label>
          <input type="checkbox" checked={reading.sends} disabled={!onCorrect}
            onChange={(event) => onCorrect?.({ sends: event.target.checked, spends: reading.spends })}
          /> Sends something to another person
        </label>
        <label>
          <input type="checkbox" checked={reading.spends} disabled={!onCorrect}
            onChange={(event) => onCorrect?.({ sends: reading.sends, spends: event.target.checked })}
          /> Spends money
        </label>
      </Stack>
    </Field>
  );
}

/** One server's tools: what each does, and the boxes for one whose answer you want to change. */
export function ServerTools({ tools, correcting, onPick, onCorrect }: {
  tools: McpToolRow[];
  /** The tool whose boxes are open. */
  correcting: string;
  onPick: (tool: string) => void;
  onCorrect: (tool: string, reading: Correction) => void;
}) {
  if (!tools.length) return <Empty>This server offers no tools.</Empty>;
  return <div>{tools.map((tool) => {
    const effect = toolEffect(tool);
    return <ListRow key={tool.name} title={tool.title} description={tool.description}
      status={<Status label={effect.label} tone={effect.tone}/>}
      actions={tool.reading && <Button size="sm" variant="quiet" aria-expanded={correcting === tool.name}
        onClick={() => onPick(correcting === tool.name ? "" : tool.name)}>Change</Button>}>
      {tool.reading && correcting === tool.name &&
        <ToolReadingField reading={tool.reading} onCorrect={(reading) => onCorrect(tool.name, reading)}/>}
    </ListRow>;
  })}</div>;
}

export function McpServers() {
  const dialog = useDialog();
  const resource = useResource<{ servers: McpServerRow[] }>("/web/api/mcp", 5000);
  // The server whose tools are shown, and the tool whose boxes are open.
  const [shown, setShown] = useState("");
  const [correcting, setCorrecting] = useState("");
  const [name, setName] = useState("");
  const [target, setTarget] = useState("");
  const [keys, setKeys] = useState("");
  const [busy, setBusy] = useState("");
  const [said, setSaid] = useState<Said>(null);
  const [addError, setAddError] = useState("");
  const servers = resource.data?.servers ?? [];
  const summary = serversSummary(servers);

  const perform = async (what: string, work: () => Promise<string>) => {
    setBusy(what); setSaid(null);
    try { const text = await work(); await resource.reload(); setSaid({ tone: "success", text }); }
    catch (error) { setSaid({ tone: "error", text: errorText(error) }); }
    finally { setBusy(""); }
  };
  // Why the add did not work is said at the form, which keeps what you typed: you correct it and add again.
  const add = async () => {
    setBusy("add"); setSaid(null); setAddError("");
    try {
      const added = await post<McpServerRow>("/web/api/mcp", { name: name.trim(), target: target.trim(), keys });
      setName(""); setTarget(""); setKeys(""); setShown(added.name);
      await resource.reload();
      setSaid({ tone: "success", text: `Added ${added.name} with ${count(added.tools.length, "tool")}.` });
    } catch (error) { setAddError(errorText(error)); }
    finally { setBusy(""); }
  };
  const start = (server: McpServerRow) => perform(server.name, async () => {
    const started = await post<McpServerRow>(`/web/api/mcp/${encodeURIComponent(server.name)}/start`, {});
    if (started.state !== "running") throw new Error(`${started.name} did not start: ${started.detail || "no reason given"}`);
    return `${started.name} runs, with ${count(started.tools.length, "tool")}.`;
  });
  const remove = async (server: McpServerRow) => {
    const yes = await confirmDelete(dialog, {
      noun: "MCP server", name: server.name, verb: "Remove",
      consequence: "North stops it and forgets its tools and its keys. You can add it again later.",
    });
    if (!yes) return;
    await perform(server.name, async () => {
      await del(`/web/api/mcp/${encodeURIComponent(server.name)}`);
      return `Removed ${server.name}.`;
    });
  };
  const correct = async (tool: string, reading: Correction) => {
    try {
      await api(`/web/api/tools/${encodeURIComponent(tool)}/reading`, { method: "PUT", body: JSON.stringify(reading) });
      await resource.reload();
    } catch (error) { setSaid({ tone: "error", text: errorText(error) }); }
  };

  return <Panel title="MCP servers" label={summary.label}
    about={<><p>An MCP server gives North more tools: your mail, your calendar, a database. North ships none. Each server here is one you added.</p><p>North reads each tool that can change something one time, to know if one call sends something to another person or spends money. North always asks before those.</p></>}>
    {said && <Notice tone={said.tone} onDismiss={() => setSaid(null)}>{said.text}</Notice>}
    {resource.error && !resource.data && <Notice tone="error">{resource.error}</Notice>}
    {resource.loading && !resource.data && <Loading/>}
    {resource.data && !servers.length && <Empty>No server yet.</Empty>}
    {servers.map((server) => {
      const status = serverStatus(server);
      const stopped = server.state === "failed" || server.state === "not_started";
      return <ListRow key={server.name} title={server.name} description={server.target}
        meta={[server.kind === "hosted" ? "Hosted" : "Runs on this computer", server.keys.length ? `Keys: ${server.keys.join(", ")}` : ""]}
        status={<Status label={status.label} tone={status.tone}/>}
        actions={<>
          {server.tools.length > 0 && <Button size="sm" aria-expanded={shown === server.name}
            onClick={() => { setShown(shown === server.name ? "" : server.name); setCorrecting(""); }}>
            {shown === server.name ? "Hide tools" : "Show tools"}
          </Button>}
          {stopped && <Button size="sm" busy={busy === server.name} busyLabel="Starting…" onClick={() => void start(server)}>
            {server.state === "failed" ? "Start again" : "Start"}
          </Button>}
          <Button size="sm" variant="danger" disabled={busy === server.name} onClick={() => void remove(server)}>Remove</Button>
        </>}>
        {server.state === "failed" && <Notice tone="error">It does not run: {server.detail || "no reason given"}.</Notice>}
        {server.state === "off" && <Notice>It is off in mcp.json (<code>"disabled": true</code>).</Notice>}
        {server.state === "not_started" && <Notice>It was written to mcp.json after North started.</Notice>}
        {shown === server.name && <ServerTools tools={server.tools} correcting={correcting} onPick={setCorrecting}
          onCorrect={(tool, reading) => void correct(tool, reading)}/>}
      </ListRow>;
    })}
    <EntityForm title="Add a server" level={3} onSubmit={add} submitLabel="Add server" busy={busy === "add"} busyLabel="Starting the server…"
      description="North starts the server and reads its tools one time. It keeps the server only if it starts."
      canSubmit={Boolean(name.trim() && target.trim())} error={addError || undefined}>
      <Field label="Name"><input value={name} autoComplete="off" placeholder="gmail" onChange={(event) => setName(event.target.value)}/></Field>
      <Field label="Command or address" wide
        hint="The command that starts the server, as its instructions give it. For a hosted server, its https address.">
        <input value={target} autoComplete="off" spellCheck={false} placeholder="uvx workspace-mcp --tools gmail"
          onChange={(event) => setTarget(event.target.value)}/>
      </Field>
      <Field label="Keys it needs (optional)" wide
        hint="North keeps them on this computer and never shows a value again. A local server gets them as environment variables. A hosted server gets them as request headers.">
        <textarea value={keys} autoComplete="off" spellCheck={false} placeholder={"NAME=value, one on each line"}
          onChange={(event) => setKeys(event.target.value)}/>
      </Field>
    </EntityForm>
  </Panel>;
}
