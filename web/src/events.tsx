// One row for an event on north's ledger, the same on Tasks and in a chat turn's
// details: what happened, who did it, when, and how it ended.

import { useState } from "react";
import { Link } from "react-router-dom";
import { formatClock, formatDateTime } from "./components";
import { CodeBlock, KeyValues, ListRow, Notice, Panel, Stack, Status, StepRow } from "./kit";
import { RoutingTable } from "./pages/routing";
import type { AgentRun, CallDecision, CallStep, LedgerEntry, RoutingDecision } from "./types";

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

// ── Model routing, where it mattered ─────────────────────────────────────────
// The task page listed one routing walk per model call: 22 for a research briefing, each "answered by
// gpt-6-luna, 1 model, 1 called". Only 192 of 1,972 walks in a week called more than one model. Now a
// walk shows only on the step it served, and only when a model failed first; a walk no model answered
// is a step of its own.

const ROUTING_FAILED = "routing_failed";
// A walk is written within a few milliseconds of its call's row; further apart, it is another call.
const SAME_CALL_MS = 2000;

/** Whether a walk called more than one model, or none answered: the walks worth showing. */
export function walkMattered(decision: RoutingDecision): boolean {
  return !decision.chosen_model || decision.attempted > 1;
}

/** *entries* with each walk that mattered on the call it served, and each walk no model answered as a row. */
export function withRouting(entries: LedgerEntry[], decisions: RoutingDecision[]): LedgerEntry[] {
  const calls = entries.filter(entry => entry.action === MODEL_CALL);
  const used = new Set<string>();
  const served = new Map<string, RoutingDecision>();
  const failed: LedgerEntry[] = [];
  for (const decision of decisions.filter(walkMattered)) {
    if (!decision.chosen_model) {
      failed.push({ id: decision.id, timestamp: decision.created_at, source: "inference_router", action: ROUTING_FAILED,
        output: decision.part, status: "failed", routing: decision });
      continue;
    }
    const at = Date.parse(decision.created_at);
    const call = calls
      .filter(entry => !used.has(entry.id) && entry.output === decision.part && entry.model_used === decision.chosen_model)
      .map(entry => ({ entry, apart: Math.abs(Date.parse(entry.timestamp) - at) }))
      .filter(match => match.apart <= SAME_CALL_MS)
      .sort((a, b) => a.apart - b.apart)[0]?.entry;
    if (call) { used.add(call.id); served.set(call.id, decision); }
  }
  const rows = [...entries.map(entry => served.has(entry.id) ? { ...entry, routing: served.get(entry.id) } : entry), ...failed]
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  return mergeFailedWalks(rows);
}

/** Back-to-back walks of one part that no model answered, as one row: north retries while every model
 *  is limited, and one outreach test made 92 such walks in two minutes. */
function mergeFailedWalks(rows: LedgerEntry[]): LedgerEntry[] {
  const merged: LedgerEntry[] = [];
  for (const row of rows) {
    const last = merged.at(-1);
    if (row.action === ROUTING_FAILED && last?.action === ROUTING_FAILED && last.output === row.output) {
      merged[merged.length - 1] = { ...last, tries: (last.tries || 1) + 1, until: row.timestamp, routing: row.routing };
      continue;
    }
    merged.push(row);
  }
  return merged;
}

/** "2 models failed first; glm-5.1 answered". */
export function fallbackWords(decision: RoutingDecision): string {
  const failed = Math.max(0, decision.attempted - 1);
  return `${failed} model${failed === 1 ? "" : "s"} failed first; ${decision.chosen_model} answered`;
}

function CallStepRow({ entry }: { entry: LedgerEntry }) {
  const [open, setOpen] = useState(false);
  const decided = entry.decided;
  const steps = decided?.steps || [];
  const failed = steps.find(step => step.ok === false);
  const detail = <>
    {steps.length ? stepDetail(steps[0]) : decided?.answer || entry.model_used}
    {failed && <> · <Status value="failed" label={`${failed.tool} failed`}/></>}
    {entry.routing && <> · <Status tone="warn" label={fallbackWords(entry.routing)}/></>}
  </>;
  return <StepRow time={formatClock(entry.timestamp)} title={callTitle(entry)} detail={detail} aside={stepFigures(entry)}
    onOpen={() => setOpen(value => !value)}>
    {open && <Stack gap="sm">
      <CallDetails entry={entry} decided={decided || {}}/>
      {entry.routing && <RoutingTable decision={entry.routing}/>}
    </Stack>}
  </StepRow>;
}

function RoutingFailedRow({ entry }: { entry: LedgerEntry }) {
  const [open, setOpen] = useState(false);
  const walk = entry.routing!;
  const tries = entry.tries && entry.tries > 1 ? ` · ${entry.tries} tries until ${formatClock(entry.until || entry.timestamp)}` : "";
  return <StepRow time={formatClock(entry.timestamp)} title="No model could answer"
    detail={`${callPurpose(walk.part)} · ${walk.considered} models, ${walk.attempted} called${tries}`}
    aside={<Status value="failed"/>} onOpen={() => setOpen(value => !value)}>
    {open && <RoutingTable decision={walk}/>}
  </StepRow>;
}

// Your answers and north's answers for you, in words. The rows held "approval_responded: approved".
function answerWords(action: string): string {
  if (action.startsWith("approval_responded:")) return `You answered: ${action.split(":", 2)[1].trim()}`;
  return ({ auto_approved: "Approved for you", auto_rejected: "Declined for you", auto_answered: "Answered for you",
    clarification_answered: "You answered a question" } as Record<string, string>)[action] || "";
}

function OtherStepRow({ entry }: { entry: LedgerEntry }) {
  const [open, setOpen] = useState(false);
  if (entry.action === ROUTING_FAILED) return <RoutingFailedRow entry={entry}/>;
  const answered = answerWords(entry.action || "");
  const body = answered ? (entry.input || "").replace(/^question:\s*/, "") : entry.output || entry.input || "";
  const long = body.length > SHORT_TEXT || body.includes("\n");
  return <StepRow time={formatClock(entry.timestamp)} title={answered || entry.action?.replaceAll("_", " ") || entry.source}
    detail={body.split("\n")[0]}
    aside={entry.status === "failed" ? <Status value="failed"/> : undefined} onOpen={long ? () => setOpen(value => !value) : undefined}>
    {open && <CodeBlock>{answered ? `${body}\n\n${entry.output || ""}` : body}</CodeBlock>}
  </StepRow>;
}

/** A failed check, as a notice: its first line in bold, then each problem. */
function RerunNotice({ entry }: { entry: LedgerEntry }) {
  const [first, ...problems] = (entry.output || "").split("\n");
  return <Notice tone="warning"><b>{first}</b>{problems.map((line, index) => <div key={index}>{line}</div>)}</Notice>;
}

/** A run's prompt, part by part, and how much of it came from the cache: what "About" on its panel says. */
export function promptBreakdown(run: AgentRun): string {
  const latest = run.prompt_profiles?.at(-1);
  if (!latest) return "";
  const parts = Object.entries(latest.sections || {}).filter(([, tokens]) => tokens > 0)
    .map(([name, tokens]) => `${name.replaceAll("_", " ")} ${tokens.toLocaleString()}`).join(" · ");
  const cache = run.cache_summary;
  const turns = cache && cache.telemetry === "reported" ? ` ${cache.warm_turns} warm turns, ${cache.cold_turns} cold.` : "";
  return `Latest prompt: ${parts} tokens.${turns}`;
}

/** The run's facts beside its name: what it was for, its model, its calls, its time and its cache share. */
export function runLabel(run: AgentRun | undefined, calls: number, fixing: boolean): string {
  const skills = (run?.skills || []).map(skill => skill.name).join(", ");
  const cache = run?.cache_summary?.telemetry === "reported" ? `${Math.round(run.cache_summary.input_cache_ratio * 100)}% cached` : "";
  return [fixing ? "fixing the failed checks" : skills, (run?.models_used || []).join(", "), `${calls} model call${calls === 1 ? "" : "s"}`,
    run?.duration_ms ? `${Math.round(run.duration_ms / 1000)}s` : "", cache].filter(Boolean).join(" · ");
}

function RunPanel({ number, run, entries, fixing }: { number: number; run?: AgentRun; entries: LedgerEntry[]; fixing: boolean }) {
  const calls = entries.filter(entry => entry.action === MODEL_CALL).length;
  const about = run ? promptBreakdown(run) : "";
  return <Panel title={`Agent run ${number}`} label={runLabel(run, calls, fixing)} about={about || undefined}
    actions={run ? <Status value={run.status}/> : undefined}>
    {run?.error && <Notice tone="error">{run.error}</Notice>}
    <div>{entries.filter(entry => entry.action !== "skill_selected" && entry.action !== STEP_RERUN).map(entry => entry.action === MODEL_CALL
      ? <CallStepRow key={entry.id} entry={entry}/>
      : <OtherStepRow key={entry.id} entry={entry}/>)}</div>
    {entries.filter(entry => entry.action === STEP_RERUN).map(entry => <RerunNotice key={entry.id} entry={entry}/>)}
  </Panel>;
}

/** A task's timeline: each agent run a panel of steps; the task's own events quiet lines between them.
 *  *decisions* are the task's routing walks: the ones that mattered show on their steps. */
export function TaskTimeline({ entries, runs, decisions = [] }: { entries: LedgerEntry[]; runs: AgentRun[]; decisions?: RoutingDecision[] }) {
  const byId = new Map(runs.map(run => [run.run_id, run]));
  let number = 0;
  let fixing = false;
  return <Stack gap="md">{timelineBlocks(withRouting(entries, decisions)).map(block => {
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
