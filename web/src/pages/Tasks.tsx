// A task, and everything it did.
//
// This was two pages describing one thing. Tasks listed the runs and, on
// click, showed which models were tried. Activity was the same ledger with the
// task grouping taken off - so answering "what happened in this run?" meant
// opening Activity, filtering by hand for a task id copied from the other page,
// and reading events with no idea which belonged to which attempt.
//
// So: the list stays the way it was, and opening a task shows everything that
// task did - its agent runs, its full timeline, the models it tried, what it
// produced, and what it stopped to ask.
//
// The unscoped stream is still reachable, because not every event has a task.
// Startup, cron ticks and recovery sweeps belong to north rather than to any
// run, and dropping them would lose the only place they are visible.

import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { post } from "../api";
import { useResource } from "../hooks";
import { formatClock, Panel, timeAgo } from "../components";
import { Button, DetailPage, Empty, EntityTable, ListPage, ListRow, Loading, Notice, ResourceView, SectionHeader, Stack, Stat, StatGrid, Status, Tabs, type Column, type TabItem } from "../kit";
import type { Approval, Artifact, Conversation, InferenceCategory, LedgerEntry, RoutingDecision, TaskDetail } from "../types";
import { EventList, TaskTimeline } from "../events";
import { ArtifactGrid } from "./Artifacts";
import { turnStatus } from "./Chat";

/** The lifecycle actions and the status each one means. The same table as `status_of` in ledger/status.py:
 *  taskStatus.table.json is run against both, so the list and the server cannot disagree. */
const TASK_ACTION_STATUS: Record<string, string> = {
  task_completed: "completed",
  task_completed_with_failures: "failed",
  task_failed: "failed",
  task_cancelled: "cancelled",
  task_stuck: "failed",
  task_skipped_model_unavailable: "skipped",
  task_needs_attention: "needs_attention",
  task_queued: "queued",
  task_retrying: "retrying",
  task_paused: "paused",
  // A paused task that started again read "paused" until it ended.
  task_resumed: "running",
};

export const taskStatus = (rows: LedgerEntry[]) => {
  const lifecycle = rows.find(row => row.action && TASK_ACTION_STATUS[row.action]);
  if (!lifecycle?.action) return "running";
  // Finished, but what was asked did not happen: the chat says BLOCKED, so the list does too.
  if (lifecycle.action === "task_completed" && lifecycle.error_type === "blocked") return "blocked";
  return TASK_ACTION_STATUS[lifecycle.action];
};

export interface TaskSummary {
  id: string;
  prompt: string;
  agents: string[];
  status: string;
  latest: string;
  entries: LedgerEntry[];
}

/** The ledger, grouped back into the runs it came from. */
export function summarise(entries: LedgerEntry[]): TaskSummary[] {
  const byTask = new Map<string, LedgerEntry[]>();
  for (const entry of entries) {
    if (!entry.task_id) continue;
    byTask.set(entry.task_id, [...(byTask.get(entry.task_id) || []), entry]);
  }
  return [...byTask].map(([id, rows]) => ({
    id,
    // The ledger arrives newest first, so the prompt is at the far end.
    prompt: [...rows].reverse().find(row => row.action === "task_received")?.input || id,
    // Only an agent's own rows name an agent: model calls ("agent", "planning"), cards ("kasa") and your
    // messages ("user") listed as agents beside "general" (issue #76, P16).
    agents: [...new Set(rows.filter(row => row.source === "agent").map(row => row.agent).filter(Boolean))] as string[],
    status: taskStatus(rows),
    latest: rows[0].timestamp,
    entries: rows,
  }));
}

// ── One event ────────────────────────────────────────────────────────────────


// ── Everything one task did ──────────────────────────────────────────────────

// The task page was seven panels, and some said the same thing twice: an "Agent runs" panel beside
// the runs in the timeline, a "Model calls" count beside the calls, 22 routing walks that each said
// "answered by gpt-6-luna" (Dec 2026). Now it is three blocks: the figures, once; the result; and
// the timeline, which holds everything else where it happened.

/** "2m 3s", "49s", "1h 4m". */
export function formatDuration(ms: number): string {
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/** When a task's rows start and end, and how long that is. */
export function taskSpan(entries: LedgerEntry[]): { start: string; end: string; ms: number } | null {
  const times = entries.map(entry => Date.parse(entry.timestamp)).filter(Number.isFinite);
  if (!times.length) return null;
  const start = Math.min(...times);
  const end = Math.max(...times);
  return { start: new Date(start).toISOString(), end: new Date(end).toISOString(), ms: end - start };
}

/** The model calls of a task in one line: "540k tokens · 84% from the cache · 20 agent, 2 memory". */
export function callSummary(categories: InferenceCategory[]): { calls: number; detail: string } {
  const calls = categories.reduce((total, item) => total + item.calls, 0);
  const tokensIn = categories.reduce((total, item) => total + item.tokens_in, 0);
  const tokens = categories.reduce((total, item) => total + item.tokens_in + item.tokens_out, 0);
  const cached = categories.reduce((total, item) => total + item.cached_tokens, 0);
  const size = tokens >= 1000 ? `${Math.round(tokens / 1000).toLocaleString()}k tokens` : `${tokens} tokens`;
  const share = tokensIn && cached ? `${Math.round((cached / tokensIn) * 100)}% from the cache` : "";
  const kinds = categories.length > 1 ? categories.map(item => `${item.calls} ${item.category}`).join(", ") : "";
  return { calls, detail: [calls ? size : "", share, kinds].filter(Boolean).join(" · ") };
}

function TaskActivity({ taskId }: { taskId: string }) {
  const detail = useResource<TaskDetail>(`/web/api/tasks/${encodeURIComponent(taskId)}`, 5000);
  // Artifacts and approvals are whole-collection endpoints; filtering here beats
  // adding a per-task variant of each for a page that already has them cached.
  const artifacts = useResource<Artifact[]>("/web/api/artifacts", 30000);
  const approvals = useResource<Approval[]>("/web/api/approvals", 30000);
  // The task's routing walks: the timeline shows the ones where a model failed first or none answered.
  const decisions = useResource<RoutingDecision[]>(`/web/api/routing/decisions?task_id=${encodeURIComponent(taskId)}&limit=1000`, 30000);
  const back = { to: "/tasks", label: "Tasks" };

  // The header stays while the task loads or fails, so the way back is always there.
  if (!detail.data) return <DetailPage back={back} title={taskId} className="task-detail">
    {detail.error ? <Notice tone="error">{detail.error}</Notice> : <Loading/>}
  </DetailPage>;

  const entries = detail.data?.entries || [];
  const runs = detail.data?.runs || [];
  const inferenceCategories = detail.data?.inference_categories || [];
  const prompt = entries.find(entry => entry.action === "task_received")?.input || taskId;
  const asked = (approvals.data || []).filter(card => card.task_id === taskId);
  // The same status the chat shows for this task, from the same record.
  const status = turnStatus(
    String(detail.data?.task?.status || taskStatus(entries)),
    asked.some(card => card.status === "pending"),
    detail.data?.outcome_status,
  );
  const mine = (artifacts.data || []).filter(file => file.task === taskId);
  const spend = inferenceCategories.length
    ? inferenceCategories.reduce((total, item) => total + item.cost_usd, 0)
    : runs.reduce((total, run) => total + (run.cost_usd || 0), 0);

  // A task that has not finished has no result yet. The API falls back to the
  // last entry carrying any output, which for a running task is whatever it
  // happened to log - a skill list, a classification - presented under a
  // heading that claims it is the answer.
  const finished = !["running", "queued", "retrying", "paused", "working", "waiting_for_approval"].includes(status);
  const waiting = asked.filter(card => card.status === "pending");
  const reruns = entries.filter(entry => entry.action === "step_checks_failed").length;
  const span = taskSpan(entries);
  const calls = callSummary(inferenceCategories);
  const unpriced = inferenceCategories.reduce((total, item) => total + item.unpriced_calls, 0);

  return <DetailPage back={back} title={prompt} className="task-detail"
    subtitle={`${taskId} · ${timeAgo(detail.data?.task?.created_at || entries[0]?.timestamp || "")}`}
    notices={<>
      {detail.error && <Notice tone="error">{detail.error}</Notice>}
      {/* A card that waits for you is the one thing on this page you must act on, so it is first. */}
      {waiting.map(card => <Notice key={card.id} tone="warning">
        Waiting for your answer: <b>{card.title}</b> · <Link to={`/inbox?focus=${encodeURIComponent(card.id)}`}>Answer in the Inbox →</Link>
      </Notice>)}
    </>}>

    <StatGrid>
      <Stat label="Status" value={<Status value={status}/>}
        detail={[`${runs.length} agent run${runs.length === 1 ? "" : "s"}`, reruns ? `${reruns} step check${reruns === 1 ? "" : "s"} failed` : ""].filter(Boolean).join(" · ")}/>
      <Stat label="Time" value={span ? formatDuration(span.ms) : "–"} detail={span ? `${formatClock(span.start)} – ${formatClock(span.end)}` : undefined}/>
      <Stat label="Model calls" value={calls.calls} detail={calls.detail || undefined}/>
      <Stat label="Cost" value={`$${spend.toFixed(4)}`} detail={unpriced ? `+ ${unpriced} call${unpriced === 1 ? "" : "s"} with no known price` : undefined}/>
    </StatGrid>

    {finished && (detail.data?.output || mine.length > 0) && <Panel title="Result">
      {detail.data?.output && <p className="task-output">{detail.data.output}</p>}
      {mine.length > 0 && <ArtifactGrid files={mine}/>}
    </Panel>}

    {/* Everything the task did, where it happened: each agent run a panel of steps, its prompt behind
        "About"; your answers; and a routing walk only where a model failed first or none answered. */}
    <Stack gap="md">
      <SectionHeader title="Timeline"/>
      {entries.length
        ? <TaskTimeline entries={entries} runs={runs} decisions={decisions.data || []}/>
        : <Empty>Nothing was recorded for this task.</Empty>}
    </Stack>
  </DetailPage>;
}

// ── The list ─────────────────────────────────────────────────────────────────

function AllEvents({ entries }: { entries: LedgerEntry[] }) {
  if (!entries.length) return <Empty>No events match.</Empty>;
  return <EventList entries={entries} showTask/>;
}

// How many tasks the list loads at first, and how many more each "Show more" adds. The list asks the
// server for whole tasks: the latest 500 events were 16 of 421 tasks, about a day and a half.
export const TASK_PAGE = 100;
// A search goes to the server once typing pauses this long, not on every key.
const SEARCH_PAUSE_MS = 300;

/** Where the list's data comes from: whole tasks, or for "Everything" the raw stream; searched on the server. */
export function ledgerPath(view: string, searched: string, tasks: number): string {
  const q = encodeURIComponent(searched);
  if (view === "everything") return searched ? `/orchestrator/ledger/search?q=${q}&limit=200` : "/orchestrator/ledger?limit=500";
  return `/orchestrator/ledger?tasks=${tasks}${searched ? `&q=${q}` : ""}`;
}

/** A search answers with matches that each hold their event; the stream answers with events. */
function asEntries(data: Array<LedgerEntry | { entry: LedgerEntry }> | null): LedgerEntry[] {
  return (data || []).map(item => ("entry" in item ? item.entry : item));
}

export function Tasks() {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const [searched, setSearched] = useState("");
  const [taskCount, setTaskCount] = useState(TASK_PAGE);
  useEffect(() => {
    const timer = window.setTimeout(() => setSearched(query.trim()), SEARCH_PAUSE_MS);
    return () => window.clearTimeout(timer);
  }, [query]);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState<"refresh" | "create" | "">("");
  // The tab is in the URL so the old /activity path can land on the stream
  // rather than dropping someone on the task list and making them find it.
  const [params, setParams] = useSearchParams();
  const requested = params.get("view");
  const tab: TaskView = ["active", "queued", "completed", "everything"].includes(requested || "")
    ? requested as TaskView : "all";
  const showTab = (next: TaskView) => setParams(next === "all" ? {} : { view: next }, { replace: true });
  const resource = useResource<Array<LedgerEntry | { entry: LedgerEntry }>>(
    taskId ? null : ledgerPath(tab, searched, taskCount), 7000);

  if (taskId) return <TaskActivity taskId={taskId}/>;

  const entries = asEntries(resource.data);
  const tasks = summarise(entries);
  const shown = tasks.filter(task => {
    if (tab === "active") return ["running", "retrying", "paused"].includes(task.status);
    if (tab === "queued") return task.status === "queued";
    if (tab === "completed") return task.status === "completed";
    return true;
  });
  const more = tab !== "everything" && tasks.length >= taskCount;
  const active = tasks.filter(task => ["running", "retrying", "paused"].includes(task.status)).length;
  const approvalsCount = tasks.filter(task => task.status === "needs_attention").length;
  const queued = tasks.filter(task => task.status === "queued").length;
  const completed = tasks.filter(task => task.status === "completed").length;
  const refresh = async () => {
    setBusy("refresh"); setActionError("");
    try { await resource.reload(); }
    catch (error) { setActionError(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(""); }
  };
  const createTask = async () => {
    setBusy("create"); setActionError("");
    try {
      const chat = await post<Conversation>("/web/api/conversations", { title: "New task" });
      navigate(`/chat/${chat.id}`);
    } catch (error) { setActionError(error instanceof Error ? error.message : String(error)); setBusy(""); }
  };

  // The counts sit on the tabs, as on every list page; they were a second row of filter chips.
  const counts: Partial<Record<TaskView, number>> = { all: tasks.length, active, queued, completed };
  return <ListPage
    title="Tasks"
    subtitle="What North is doing and has done."
    className="tasks-ledger-page"
    action={<>
      <Button disabled={Boolean(busy)} busy={busy === "refresh"} busyLabel="Refreshing…" onClick={() => void refresh()}>Refresh</Button>
      <Button variant="primary" disabled={Boolean(busy)} busy={busy === "create"} busyLabel="Creating…" onClick={() => void createTask()}>+ New task</Button>
    </>}
    // Most of the time you want the runs. The raw stream is still here because
    // startup, cron ticks and recovery sweeps have no task to belong to.
    tabs={<Tabs label="Task views" items={TASK_VIEWS.map(item => ({ ...item, count: counts[item.value] }))} value={tab} onChange={showTab}/>}
    search={{ value: query, onChange: setQuery, label: tab === "everything" ? "Filter events" : "Filter tasks" }}
    notices={<>
      {resource.error && resource.data && <Notice tone="error">{resource.error}</Notice>}
      {actionError && <Notice tone="error">{actionError}</Notice>}
      {/* What waits for you is in the Inbox, and usage over time is on System, so neither is repeated here. */}
      {approvalsCount > 0 && <Notice>{approvalsCount} wait for you. <Link to="/inbox">Open the Inbox →</Link></Notice>}
    </>}
  >
    <ResourceView resource={resource}>
      {() => tab !== "everything"
        ? <>
            <EntityTable label="Tasks" columns={TASK_COLUMNS} rows={shown} rowKey={task => task.id}
              to={task => `/tasks/${task.id}`} cell={taskCell}
              empty={searched ? "No task matches this search." : tasks.length ? "No tasks match this view." : "No task history yet."}/>
            {more && <Button onClick={() => setTaskCount(count => count + TASK_PAGE)}>Show {TASK_PAGE} more tasks</Button>}
          </>
        : <AllEvents entries={entries}/>}
    </ResourceView>
  </ListPage>;
}

type TaskView = "all" | "active" | "queued" | "completed" | "everything";

const TASK_VIEWS: TabItem<TaskView>[] = [
  { value: "all", label: "All work" },
  { value: "active", label: "Active" },
  { value: "queued", label: "Queued" },
  { value: "completed", label: "Completed" },
  { value: "everything", label: "Everything" },
];

const TASK_COLUMNS: Column[] = [
  { key: "task", label: "Task", width: "minmax(0, 2.4fr)" },
  { key: "agent", label: "Agent" },
  { key: "events", label: "Events", width: "minmax(0, .5fr)" },
  { key: "updated", label: "Updated", width: "88px" },
  { key: "state", label: "Status", width: "112px" },
];

function taskCell(task: TaskSummary, key: string) {
  if (key === "task") return <><b>{taskTitle(task)}</b><small>{task.id}</small></>;
  if (key === "agent") return task.agents.join(", ") || "orchestrator";
  if (key === "updated") return timeAgo(task.latest);
  if (key === "events") return task.entries.length;
  return <Status value={task.status}/>;
}

/** A task's name. A task with no prompt (north's own work) showed its id twice: as the title and under it. */
export function taskTitle(task: { prompt: string; id: string }): string {
  if (task.prompt && task.prompt !== task.id) return task.prompt;
  if (task.id.startsWith("flow_")) return "Flow run";
  return "Background task";
}
