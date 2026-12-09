// One row for an event on north's ledger, the same on Tasks and in a chat turn's
// details: what happened, who did it, when, and how it ended.

import { useState } from "react";
import { Link } from "react-router-dom";
import { formatClock, formatDateTime } from "./components";
import { CodeBlock, KeyValues, ListRow, Notice, Panel, Stack, Status, StepRow } from "./kit";
import type { AgentRun, CallDecision, CallStep, LedgerEntry } from "./types";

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
// A row's text longer than this, or on more than one line, opens in full on a click.
const SHORT_TEXT = 240;
// Its status is the task's at the start ("pending"), which reads wrong once the task has ended.
const NO_STATUS = new Set(["task_received"]);

/** A tool call's detail line: the tool, and what it acted on (an address without its https://). */
export function stepDetail(step: CallStep): string {
  const target = step.target.replace(/^https?:\/\//, "");
  return target ? `${step.tool} · ${target}` : step.tool;
}

/** A model call's title: what it did in words (the model's purpose, or fixed wording); else why it was called. */
export function callTitle(entry: LedgerEntry): string {
  const steps = entry.decided?.steps || [];
  if (steps.length) return steps[0].title + (steps.length > 1 ? ` and ${steps.length - 1} more` : "");
  if (entry.decided?.answer) return "Answered";
  return `Model call: ${callPurpose(entry.output || "")}`;
}

/** What opens under a model call: each tool with its input and result, or the answer; then the model. */
function CallDetails({ entry, decided }: { entry: LedgerEntry; decided: CallDecision }) {
  const model = [entry.model_used, ...callUsage(entry)].filter(Boolean).join(" · ");
  return <Stack gap="sm">
    {decided.answer && <CodeBlock>{decided.answer}</CodeBlock>}
    {(decided.steps || []).map((step, index) => <KeyValues key={index} items={[
      ["Tool", step.ok === false ? `${step.tool} (failed)` : step.tool],
      ["Input", <CodeBlock>{step.input}</CodeBlock>],
      ["Result", step.result ? <CodeBlock>{step.result}</CodeBlock> : undefined],
    ]}/>)}
    <KeyValues items={[["Model", model]]}/>
  </Stack>;
}

// `showTask` is on in the unscoped stream and off inside a task, where saying
// which task you are looking at for the fortieth time is noise; there it is a
// link, so nobody copies an id to another page by hand.
export function EventRow({ entry, showTask = false }: { entry: LedgerEntry; showTask?: boolean }) {
  const [open, setOpen] = useState(false);
  const modelCall = entry.action === MODEL_CALL;
  const decided = modelCall ? entry.decided : undefined;
  const failed = decided?.steps?.find(step => step.ok === false);
  const body = modelCall ? (failed ? `${failed.tool} failed: ${failed.result || ""}` : decided?.answer || "") : entry.output || entry.input || "";
  const long = !modelCall && (body.length > SHORT_TEXT || body.includes("\n"));
  const opens = Boolean(decided) || long;
  return <ListRow
    title={modelCall ? callTitle(entry) : entry.action?.replaceAll("_", " ") || entry.source}
    status={entry.status && !NO_STATUS.has(entry.action || "") ? <Status value={entry.status}/> : undefined}
    onOpen={opens ? () => setOpen(value => !value) : undefined}
    meta={[
      // A call that says what it did is still a model call; the meta says so.
      decided ? "model call" : entry.agent || entry.source,
      // north's own events - startup, cron ticks, recovery sweeps - belong to no
      // run; "system" keeps the column from reading as a missing value.
      showTask && (entry.task_id ? <Link to={`/tasks/${entry.task_id}`}>{entry.task_id}</Link> : "system"),
      formatDateTime(entry.timestamp),
      entry.model_used,
      ...(modelCall ? callUsage(entry) : []),
      entry.duration_ms ? `${(entry.duration_ms / 1000).toFixed(1)}s` : "",
    ]}
    description={body ? body.slice(0, 600) : undefined}>
    {open && (decided ? <CallDetails entry={entry} decided={decided}/> : <CodeBlock>{body}</CodeBlock>)}
  </ListRow>;
}

export type TimelineBlock = { run?: string; entries: LedgerEntry[] };

/** A task's rows with each agent run's rows together, in the order the runs began.
 *  A row of no run (the task's start and end) stands where it happened. */
export function timelineBlocks(entries: LedgerEntry[]): TimelineBlock[] {
  const blocks: TimelineBlock[] = [];
  const byRun = new Map<string, TimelineBlock>();
  for (const entry of entries) {
    const run = entry.run_id;
    if (!run) { blocks.push({ entries: [entry] }); continue; }
    const block = byRun.get(run);
    if (block) { block.entries.push(entry); continue; }
    const started = { run, entries: [entry] };
    byRun.set(run, started);
    blocks.push(started);
  }
  return blocks;
}

export function EventList({ entries, showTask = false }: { entries: LedgerEntry[]; showTask?: boolean }) {
  return <div>{entries.map(entry => <EventRow key={entry.id} entry={entry} showTask={showTask}/>)}</div>;
}

// ── A task's timeline ─────────────────────────────────────────────────────────
// Every row looked the same: a bold title, a grey line and a status, whether it was the task's start, a
// skill choice, a model call or a failure (Dec 2026). Now each agent run is a panel; a model call is one
// step, titled by what it did; the task's start and end are quiet lines; a failure is a notice.

const STEP_RERUN = "step_checks_failed";
const TASK_WORDS: Record<string, string> = {
  task_received: "Task started",
  task_completed: "Task completed",
  task_failed: "Task failed",
  task_cancelled: "Task cancelled",
  task_paused: "Task paused",
  task_resumed: "Task resumed",
  notice_delivered: "Sent to your Inbox",
};

/** "42.6k in · 2.9s": a call's size and time, short. */
export function stepFigures(entry: LedgerEntry): string {
  const tokens = entry.tokens_in || 0;
  const size = tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k in` : tokens ? `${tokens} in` : "";
  const time = entry.duration_ms ? `${(entry.duration_ms / 1000).toFixed(1)}s` : "";
  return [size, time].filter(Boolean).join(" · ");
}

function CallStepRow({ entry }: { entry: LedgerEntry }) {
  const [open, setOpen] = useState(false);
  const decided = entry.decided;
  const steps = decided?.steps || [];
  const failed = steps.find(step => step.ok === false);
  const detail = steps.length
    ? <>{stepDetail(steps[0])}{failed && <> · <Status value="failed" label={`${failed.tool} failed`}/></>}</>
    : decided?.answer || entry.model_used;
  return <StepRow time={formatClock(entry.timestamp)} title={callTitle(entry)} detail={detail} aside={stepFigures(entry)}
    onOpen={() => setOpen(value => !value)}>
    {open && <CallDetails entry={entry} decided={decided || {}}/>}
  </StepRow>;
}

function OtherStepRow({ entry }: { entry: LedgerEntry }) {
  const [open, setOpen] = useState(false);
  const body = entry.output || entry.input || "";
  const long = body.length > SHORT_TEXT || body.includes("\n");
  return <StepRow time={formatClock(entry.timestamp)} title={entry.action?.replaceAll("_", " ") || entry.source} detail={body}
    aside={entry.status === "failed" ? <Status value="failed"/> : undefined} onOpen={long ? () => setOpen(value => !value) : undefined}>
    {open && <CodeBlock>{body}</CodeBlock>}
  </StepRow>;
}

/** A failed check, as a notice: its first line in bold, then each problem. */
function RerunNotice({ entry }: { entry: LedgerEntry }) {
  const [first, ...problems] = (entry.output || "").split("\n");
  return <Notice tone="warning"><b>{first}</b>{problems.map((line, index) => <div key={index}>{line}</div>)}</Notice>;
}

function RunPanel({ number, run, entries, fixing }: { number: number; run?: AgentRun; entries: LedgerEntry[]; fixing: boolean }) {
  const calls = entries.filter(entry => entry.action === MODEL_CALL).length;
  const skills = (run?.skills || []).map(skill => skill.name).join(", ");
  const label = [fixing ? "fixing the failed checks" : skills, `${calls} model call${calls === 1 ? "" : "s"}`,
    run?.duration_ms ? `${Math.round(run.duration_ms / 1000)}s` : ""].filter(Boolean).join(" · ");
  return <Panel title={`Agent run ${number}`} label={label} actions={run ? <Status value={run.status}/> : undefined}>
    <div>{entries.filter(entry => entry.action !== "skill_selected" && entry.action !== STEP_RERUN).map(entry => entry.action === MODEL_CALL
      ? <CallStepRow key={entry.id} entry={entry}/>
      : <OtherStepRow key={entry.id} entry={entry}/>)}</div>
    {entries.filter(entry => entry.action === STEP_RERUN).map(entry => <RerunNotice key={entry.id} entry={entry}/>)}
  </Panel>;
}

/** A task's timeline: each agent run a panel of steps; the task's own events quiet lines between them. */
export function TaskTimeline({ entries, runs }: { entries: LedgerEntry[]; runs: AgentRun[] }) {
  const byId = new Map(runs.map(run => [run.run_id, run]));
  let number = 0;
  let fixing = false;
  return <Stack gap="md">{timelineBlocks(entries).map(block => {
    if (!block.run) {
      const entry = block.entries[0];
      const words = TASK_WORDS[entry.action || ""];
      if (!words) return <OtherStepRow key={entry.id} entry={entry}/>;
      const about = entry.action === "task_received" ? entry.input : entry.action === "notice_delivered" ? entry.input : "";
      return <StepRow key={entry.id} quiet time={formatClock(entry.timestamp)} title={about ? `${words} · ${about}` : words}/>;
    }
    number += 1;
    const panel = <RunPanel key={block.run} number={number} run={byId.get(block.run)} entries={block.entries} fixing={fixing}/>;
    fixing = block.entries.some(entry => entry.action === STEP_RERUN);
    return panel;
  })}</Stack>;
}
