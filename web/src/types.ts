export type Status = "pending" | "running" | "completed" | "failed" | "cancelled" | "paused" | "queued";

export interface Conversation {
  id: string;
  title: string;
  workspace: string;
  source: "web" | "cli";
  goal: string;
  goal_status: "idle" | "active" | "waiting_for_user" | "blocked" | "achieved";
  pinned: boolean;
  archived: boolean;
  created_at: string;
  updated_at: string;
  turn_count: number;
  turns?: Turn[];
}

export interface WorkspaceListing {
  path: string;
  parent: string;
  directories: { name: string; path: string }[];
}

export interface LedgerEntry {
  id: string;
  timestamp: string;
  source: string;
  task_id?: string;
  run_id?: string;
  agent?: string;
  input?: string;
  action?: string;
  output?: string;
  tools_used?: string[];
  model_used?: string;
  tokens_in?: number;
  tokens_out?: number;
  cached_tokens?: number;
  cost_usd?: number;
  status?: string;
  duration_ms?: number;
  error_type?: string;
  /** A model call of the agent's own turn, on a task's page: the tools it called, or its answer. */
  decided?: CallDecision;
  /** On a task's page: the routing walk of this call, when a model failed first or none answered. */
  routing?: RoutingDecision;
  /** A row for walks no model answered: how many back-to-back walks it stands for, and when the last was. */
  tries?: number;
  until?: string;
}

/** One tool a model call asked for: what it acted on, its input, and the start of its result. */
export interface CallStep {
  tool: string;
  /** What the call did in words: the model's purpose, or fixed wording for its tool. */
  title: string;
  target: string;
  input: string;
  ok?: boolean;
  result?: string;
}

export interface CallDecision {
  steps?: CallStep[];
  answer?: string;
}

export interface AgentRun {
  run_id: string;
  agent: string;
  status: string;
  attempt: number;
  duration_ms?: number;
  output?: string;
  error?: string;
  models_used: string[];
  providers_used?: string[];
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  skills: { name: string; version: string }[];
  prompt_profiles?: {
    turn: number;
    estimated_input_tokens: number;
    actual_input_tokens: number;
    output_tokens: number;
    cached_tokens: number;
    cache_write_tokens: number;
    sections: Record<string, number>;
  }[];
  cache_summary?: {
    telemetry: "reported" | "unreported";
    turns: number;
    warm_turns: number;
    cold_turns: number;
    unknown_turns: number;
    input_tokens: number;
    cached_tokens: number;
    uncached_input_tokens: number;
    cache_write_tokens: number;
    input_cache_ratio: number;
  };
}

export interface TaskDetail {
  task: { task_id: string; status: Status; created_at?: string };
  output?: string;
  outcome_status?: "working" | "response_ready" | "waiting_for_user" | "blocked";
  entries?: LedgerEntry[];
  runs?: AgentRun[];
  inference_categories?: InferenceCategory[];
}

export interface InferenceCategory {
  category: string;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens: number;
  cost_usd: number;
  // Calls to a model North has no price for; not in cost_usd.
  unpriced_calls: number;
  components: string[];
  models: string[];
}

/** One of North's self-checks, captured live from the task stream. */
export interface Signal {
  event: string;
  agent?: string;
  tone: "warn" | "ok" | "info";
  text: string;
  details: string[];
  timestamp: string;
}

export interface Turn {
  id: string;
  conversation_id: string;
  position: number;
  prompt: string;
  task_id?: string;
  created_at: string;
  detail?: TaskDetail;
}

export interface Artifact {
  id: string;
  name: string;
  kind: string;
  /** Task this artifact came out of; empty for files written outside any task. */
  task?: string;
  /** Who made it, by name: the flow, session or task behind `task`. */
  owner?: { kind: "flow" | "session" | "task"; name: string; link: string } | null;
  media_type: string;
  size?: number;
  /** Dashboard-only: whether this file was updated today in North's timezone. */
  is_today?: boolean;
  updated_at?: number;
  content?: string;
}

export interface CardField {
  name: string;
  label: string;
  // "secret": a password field whose value goes to north's secret store; the card never holds it.
  type: "text" | "textarea" | "number" | "boolean" | "select" | "link" | "secret";
  value: unknown;
  editable: boolean;
  options: string[];
}

export interface Approval {
  id: string;
  type: string;
  task_id: string;
  agent: string;
  title: string;
  message: string;
  options: string[];
  // Which of `options` mean no, as the card declared when it was made.
  rejecting: string[];
  status: string;
  chosen_option: string;
  created_at: string;
  // Work North filled in and is handing over. Empty for a plain "may I?" card.
  fields: CardField[];
  // Read-only source material shown beside the fields.
  context: string;
  // The values as decided, once resolved.
  response: Record<string, unknown>;
  // Whether something is waiting on the answer. False for work North has
  // finished and left for you to decide whenever.
  blocking: boolean;
  // What produced a card that outlives the task that made it.
  source: string;
  // What deciding this card will cause, in words. Empty when nothing is
  // registered for its source. "Submits the application" and "saves a draft"
  // must not be identical-looking buttons.
  next_step?: string;
  // Who decided it, why, and what memory led there. Empty while it waits.
  decided_by: string;
  decided_by_label: string;
  reason: string;
  memory_used: MemoryRef[];
  // North's decision, when you overruled it.
  overruled: PriorDecision | null;
}

export interface MemoryRef {
  kind: "fact" | "episode" | "past_decision" | "judgement_rules" | "profile" | "user_message";
  // The kind in words, from the API.
  label: string;
  text: string;
  // Where it lives, when it has an address: a past decision's fingerprint.
  ref: string;
}

export interface PriorDecision {
  status: string;
  chosen_option: string;
  decided_by: string;
  decided_by_label: string;
  reason: string;
  memory_used: MemoryRef[];
}

/** Something north delivered to you - a reminder, how a scheduled run ended - shown until dismissed. */
export interface Notice {
  id: string;
  title: string;
  message: string;
  source: string;
  task_id: string | null;
  created_at: string;
}

export interface DashboardData {
  system: {
    status: string;
    autonomy: string;
    version?: string;
    models?: { name: string; state: string; detail: string }[];
    waiting?: { model: string; until: number; reason: string }[];
    browser?: { name: string; connected: boolean }[];
  };
  attention: Approval[];
  notices: Notice[];
  conversations: Conversation[];
  metrics: Record<string, unknown>;
  background?: BackgroundRun[];
}

// One flow run of the last day, as the dashboard's Background tile lists it.
export interface BackgroundRun {
  run_id: string;
  flow: string;
  status: string;
  trigger: string;
  at: string;
  error: string;
  file_name: string;
  file_id: string;
}

// One endpoint a routing walk passed over, and why. `tried` separates the two
// kinds that "skipped" alone conflates: north called this one and it answered
// badly, or north never called it because it was already known to be blocked.
export interface RoutingSkip {
  model: string;
  provider: string;
  reason: string;
  tried?: boolean;
  status_code?: number | null;
  detail?: string;
  retry_after?: number | null;
}

export interface RoutingDecision {
  id: string;
  task_id?: string;
  part: string;
  requirements: Record<string, unknown> | null;
  considered: number;
  skipped: RoutingSkip[] | null;
  // Totals for the whole walk. `skipped` is capped when stored, so these are
  // what the counts must come from.
  endpoints: number;
  attempted: number;
  chosen_model?: string | null;
  chosen_provider?: string | null;
  outcome: string;
  created_at: string;
}
