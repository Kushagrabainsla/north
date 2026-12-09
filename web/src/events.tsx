// One row for an event on north's ledger, the same on Tasks and in a chat turn's
// details: what happened, who did it, when, and how it ended.

import { Link } from "react-router-dom";
import { formatDateTime } from "./components";
import { ListRow, Status } from "./kit";
import type { LedgerEntry } from "./types";

// What each part of north calls a model for, in words. A model-call row stores the part's id
// ("approval_decider") as its output, and the row showed only "inference call" and that id.
const CALL_PURPOSES: Record<string, string> = {
  north: "the agent's next step",
  embed: "search vectors",
  approval_decider: "an approval decision",
  memory_use: "which memories helped",
  episode_consolidator: "a note on a finished task",
  extraction_pipeline: "learning facts",
  fact_glossary: "naming facts",
  fact_supersede: "replacing an old fact",
  north_star_checker: "a check against your goals",
  critic: "a check of the answer",
  flow_judge: "a check of a flow step",
  mcp_tool_reader: "reading an MCP tool",
  skill_distiller: "learning a skill",
  context_injector: "choosing context",
};

/** Why a model was called, from the part that called it. Nested parts say what they do inside the outer one. */
export function callPurpose(component: string): string {
  if (component.endsWith(":compact")) return "shortening the history";
  if (component.endsWith(":tool-summary")) return "summarising a tool result";
  const root = component.split(":", 1)[0];
  return CALL_PURPOSES[root] || root.replaceAll("_", " ") || "a model call";
}

/** A model call's usage: tokens in (how many came from the cache), tokens out, and cost. */
export function callUsage(entry: LedgerEntry): string[] {
  const tokensIn = entry.tokens_in || 0;
  const cached = entry.cached_tokens ? `, ${entry.cached_tokens.toLocaleString()} cached` : "";
  return [
    tokensIn ? `${tokensIn.toLocaleString()} in${cached}` : "",
    entry.tokens_out ? `${entry.tokens_out.toLocaleString()} out` : "",
    // No cost recorded can mean a subscription, not a free model, so nothing is said then.
    entry.cost_usd ? `$${entry.cost_usd.toFixed(4)}` : "",
  ];
}

const MODEL_CALL = "inference_call";

// `showTask` is on in the unscoped stream and off inside a task, where saying
// which task you are looking at for the fortieth time is noise; there it is a
// link, so nobody copies an id to another page by hand.
export function EventRow({ entry, showTask = false }: { entry: LedgerEntry; showTask?: boolean }) {
  const modelCall = entry.action === MODEL_CALL;
  const body = modelCall ? "" : entry.output || entry.input || "";
  return <ListRow
    title={modelCall ? `Model call: ${callPurpose(entry.output || "")}` : entry.action?.replaceAll("_", " ") || entry.source}
    status={entry.status ? <Status value={entry.status}/> : undefined}
    meta={[
      entry.agent || entry.source,
      // north's own events - startup, cron ticks, recovery sweeps - belong to no
      // run; "system" keeps the column from reading as a missing value.
      showTask && (entry.task_id ? <Link to={`/tasks/${entry.task_id}`}>{entry.task_id}</Link> : "system"),
      formatDateTime(entry.timestamp),
      entry.model_used,
      ...(modelCall ? callUsage(entry) : []),
      entry.duration_ms ? `${(entry.duration_ms / 1000).toFixed(1)}s` : "",
    ]}
    description={body ? body.slice(0, 600) : undefined}
  />;
}

export function EventList({ entries, showTask = false }: { entries: LedgerEntry[]; showTask?: boolean }) {
  return <div>{entries.map(entry => <EventRow key={entry.id} entry={entry} showTask={showTask}/>)}</div>;
}
