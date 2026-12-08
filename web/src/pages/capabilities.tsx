import { useEffect, useRef } from "react";
import type { ChangeEvent, ReactNode, TextareaHTMLAttributes } from "react";
import { timeAgo } from "../components";
import { Badge, Status, type Column, type TabItem } from "../kit";
import type { ToolReading } from "../mcpServers";

export type { ToolReading };

// North runs every skill itself, so a skill's contract names what it may use,
// never who runs it: the API no longer sends an agent.
export interface SkillExecution {
  tools: string[];
  approval: "never" | "on_mutation" | "before_step";
  inputs: {
    properties?: Record<string, { type?: string; enum?: unknown[] }>;
    required?: string[];
  };
  outputs: {
    properties?: Record<string, { type?: string; enum?: unknown[] }>;
    required?: string[];
  };
  success_criteria: string[];
}
export interface SkillSummary {
  name: string;
  description: string;
  source: string;
  version: string;
  status: string;
  domains: string[];
  execution: SkillExecution | null;
  updated_at?: number | null;
  /** Your copy of a built-in skill: deleting it brings the built-in back. */
  overrides_builtin?: boolean;
}
export interface SkillDetail {
  name: string;
  content: string;
  source: string;
  execution: SkillExecution | null;
}
export function ContentTextarea({
  value,
  onChange,
  ...props
}: TextareaHTMLAttributes<HTMLTextAreaElement> & {
  value: string;
  onChange: (event: ChangeEvent<HTMLTextAreaElement>) => void;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const resize = () => {
    const element = ref.current;
    if (!element) return;
    element.style.height = "0px";
    element.style.height = `${element.scrollHeight}px`;
  };
  useEffect(() => {
    resize();
  }, [value]);
  return (
    <textarea
      {...props}
      ref={ref}
      value={value}
      onChange={(event) => {
        onChange(event);
        requestAnimationFrame(resize);
      }}
    />
  );
}

export interface ToolSummary {
  name: string;
  description: string;
  source: string;
  status: string;
  mutating: boolean;
  /** Only for an MCP tool that makes changes. */
  reading?: ToolReading | null;
  updated_at?: number | null;
}
export interface ToolDetail extends ToolSummary {
  content: string;
}

/** How a skill runs, in the Skills list: a step of a flow, and how many tools it may use. */
export function skillRunsAs(execution: SkillExecution | null): string {
  if (!execution) return "instructions only";
  const count = execution.tools.length;
  return count ? `flow step · ${count} tool${count === 1 ? "" : "s"}` : "flow step";
}

// Skills, Tools and Flows are sibling lists, so they share one table shape: the thing, what it is
// for in one line (the whole of it is on its page), one fact about it, when you or north last changed
// it, and its state. A column goes when every row says the same: 48 skills all "active" said nothing.
export const capabilityColumns = (thing: string, fact: string): Column[] => [
  { key: "name", label: thing, width: "minmax(0, 1fr)" },
  { key: "description", label: "Description", width: "minmax(0, 2fr)", lines: 1 },
  { key: "fact", label: fact, width: "minmax(0, 1fr)" },
  { key: "updated", label: "Updated", width: "88px", same: (row: { updated_at?: number | null }) => String(row.updated_at ?? "") },
  { key: "status", label: "Status", width: "112px", same: (row: { status: string }) => row.status },
];

/** What every capability row shares; `updated_at` is null for what north ships. */
export interface CapabilityRow { name: string; description: string; source: string; status: string; updated_at?: number | null }

/** A capability row's cells: the same four on Skills, Tools and Flows; only the fact is each page's own. */
export function capabilityCell<R extends CapabilityRow>(row: R, key: string, fact: (row: R) => ReactNode): ReactNode {
  if (key === "name") return <CapabilityName name={row.name} source={row.source}/>;
  if (key === "description") return row.description;
  if (key === "fact") return fact(row);
  if (key === "updated") return row.updated_at ? timeAgo(row.updated_at) : "—";
  return <CapabilityStatus value={row.status}/>;
}

/** Which tab of a capability list a row is under: yours, north's own, or an MCP server's. */
export function sourceKind(source: string): "yours" | "builtin" | "mcp" {
  if (source === "builtin" || source === "built-in") return "builtin";
  return source.startsWith("MCP: ") ? "mcp" : "yours";
}

/** The filter tabs of a capability list, each with its count. MCP shows only where a row comes from a server. */
export function sourceTabs(rows: CapabilityRow[]): TabItem<string>[] {
  const count = (kind: string) => rows.filter(row => sourceKind(row.source) === kind).length;
  const tabs = [{ value: "all", label: "All", count: rows.length }, { value: "yours", label: "Yours", count: count("yours") },
    { value: "builtin", label: "Built-in", count: count("builtin") }];
  return count("mcp") ? [...tabs, { value: "mcp", label: "MCP", count: count("mcp") }] : tabs;
}

/** The words a capability list's search looks in. */
export const capabilityText = (row: CapabilityRow) => `${row.name} ${row.description} ${row.source}`;

/** The first cell of a capability row: its name, and where it came from when that is not north itself. */
export function CapabilityName({ name, source }: { name: string; source: string }) {
  return <><b>{name}</b>{source !== "builtin" && <Badge>{sourceLabel(source)}</Badge>}</>;
}

/** A capability's state in its list: only one that is not the usual "active". */
export function CapabilityStatus({ value }: { value: string }) {
  return value === "active" ? null : <Status value={value}/>;
}

/** The MCP server a tool comes from, or "" for a tool whose code is north's own. */
export const mcpServer = (source: string): string => (source.startsWith("MCP: ") ? source.slice(5) : "");

/** Where a skill, tool or flow came from, in plain words. */
export const sourceLabel = (source: string): string =>
  source === "builtin" ? "built-in" : source;

/** What a page says after an action: a result, or a failure in the error colour. */
export interface PageMessage {
  tone: "success" | "error" | "info";
  text: string;
}
export const failure = (error: unknown): PageMessage => ({
  tone: "error",
  text: error instanceof Error ? error.message : String(error),
});

