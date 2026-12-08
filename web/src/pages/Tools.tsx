// Tools: the list (/tools), one tool's own page (/tools/<name>), and a new tool (/tools/new).
// An MCP tool's code runs in its server, so its page shows what it does and who runs it; the
// server itself is managed in Settings → MCP servers.

import { useEffect, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { ViewsAbout } from "./Views";
import { api, del, post } from "../api";
import { useDialog } from "../dialog";
import { useListFilter, useResource } from "../hooks";
import {
  Button, confirmDelete, DetailPage, EntityForm, EntityTable, Field, ListPage, Loading, Notice, PaneLabel, ResourceView, Tabs,
  type MenuItem,
} from "../kit";
import { ToolReadingField } from "../mcpServers";
import {
  capabilityCell, capabilityColumns, capabilityText, ContentTextarea, failure, mcpServer, sourceKind, sourceTabs,
  type PageMessage, type ToolDetail, type ToolReading, type ToolSummary,
} from "./capabilities";

const TOOL_COLUMNS = capabilityColumns("Tool", "Operation");
export const toolPath = (name: string) => `/tools/${encodeURIComponent(name)}`;

/** An MCP tool: what it does and which server runs it. Its code is the server's, so it is not shown or edited. */
export function McpToolDetail({ tool, server, onCorrect }: {
  tool: ToolSummary;
  server: string;
  onCorrect?: (reading: Pick<ToolReading, "sends" | "spends">) => void;
}) {
  const reading = tool.reading;
  return (
    <section className="mcp-tool-detail">
      <p>{tool.description}</p>
      <p className="muted">
        {tool.mutating ? "Makes changes" : "Read-only"} · provided by the MCP server <b>{server}</b>. Its code runs
        in that server, so north cannot show or edit it here.
      </p>
      {/* The same boxes as the MCP servers panel in Settings. */}
      {reading && <ToolReadingField reading={reading} onCorrect={onCorrect}/>}
    </section>
  );
}

/** What a tool's row and page offer besides opening it: delete your own tool; manage an MCP tool's server. */
export function toolMenu(tool: ToolSummary, remove: (tool: ToolSummary) => void, go: (path: string) => void): MenuItem[] {
  const kind = sourceKind(tool.source);
  if (kind === "mcp") return [{ label: "Manage server in Settings", onSelect: () => go("/settings") }];
  if (kind === "yours") return [{ label: "Delete", danger: true, onSelect: () => remove(tool) }];
  return [];
}

async function removeTool(dialog: ReturnType<typeof useDialog>, tool: ToolSummary): Promise<boolean> {
  if (!(await confirmDelete(dialog, { noun: "tool", name: tool.name }))) return false;
  await del(`/web/api/tools/${encodeURIComponent(tool.name)}`);
  return true;
}

export function Tools() {
  const dialog = useDialog();
  const navigate = useNavigate();
  const tools = useResource<ToolSummary[]>("/web/api/tools", 10000);
  const [message, setMessage] = useState<PageMessage | null>(null);
  const rows = tools.data || [];
  const list = useListFilter(rows, capabilityText, (tool) => sourceKind(tool.source));
  const remove = async (tool: ToolSummary) => {
    try {
      if (!(await removeTool(dialog, tool))) return;
      setMessage({ tone: "success", text: `${tool.name} deleted.` });
      await tools.reload();
    } catch (error) {
      setMessage(failure(error));
    }
  };
  return (
    <ListPage
      title="Tools"
      subtitle="What North's skills can do."
      className="capability-page"
      action={<Button variant="primary" to="/tools/new">+ New tool</Button>}
      tabs={<Tabs label="Show tools" items={sourceTabs(rows)} value={list.filter} onChange={list.setFilter}/>}
      search={{ value: list.query, onChange: list.setQuery, label: "Search tools", count: `${list.shown.length} of ${rows.length}` }}
      notices={<>
        {tools.data && tools.error && <Notice tone="error">{tools.error}</Notice>}
        {message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
      </>}
    >
      <ResourceView resource={tools}>
        {() => (
          <EntityTable
            label="Tools"
            columns={TOOL_COLUMNS}
            rows={list.shown}
            rowKey={(tool) => tool.name}
            to={(tool) => toolPath(tool.name)}
            menu={(tool) => toolMenu(tool, (row) => void remove(row), navigate)}
            empty={list.query || list.filter !== "all" ? "No tool matches." : "No tools are registered yet."}
            cell={(tool, key) => capabilityCell(tool, key, (row) => (row.mutating ? "Makes changes" : "Read-only"))}
          />
        )}
      </ResourceView>
    </ListPage>
  );
}

/** One tool's page: its Python code to edit, or for an MCP tool what it does and who runs it. */
export function ToolPage() {
  const { name = "" } = useParams();
  const navigate = useNavigate();
  const dialog = useDialog();
  const arrived = (useLocation().state as { message?: PageMessage } | null)?.message || null;
  const tools = useResource<ToolSummary[]>("/web/api/tools", 10000);
  const tool = tools.data?.find((row) => row.name === name);
  const server = tool ? mcpServer(tool.source) : "";
  // An MCP tool's code runs in its server: there is no file to fetch, and asking for one was a 404.
  const detail = useResource<ToolDetail>(tool && !server ? `/web/api/tools/${encodeURIComponent(name)}` : null);
  const [content, setContent] = useState("");
  const [message, setMessage] = useState<PageMessage | null>(arrived);
  const [saving, setSaving] = useState(false);
  const loaded = detail.data?.content;
  useEffect(() => { if (loaded !== undefined) setContent(loaded); }, [loaded]);
  const save = async () => {
    setSaving(true);
    try {
      await api(`/web/api/tools/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ content }) });
      setMessage({ tone: "success", text: "Tool saved as a candidate. Validate and test it before activation." });
      await tools.reload();
    } catch (error) {
      setMessage(failure(error));
    } finally {
      setSaving(false);
    }
  };
  const correctReading = async (reading: Pick<ToolReading, "sends" | "spends">) => {
    try {
      await api(`/web/api/tools/${encodeURIComponent(name)}/reading`, { method: "PUT", body: JSON.stringify(reading) });
      await tools.reload();
    } catch (error) {
      setMessage(failure(error));
    }
  };
  const remove = async (row: ToolSummary) => {
    try {
      if (await removeTool(dialog, row)) navigate("/tools");
    } catch (error) {
      setMessage(failure(error));
    }
  };
  const missing = tools.data && !tool;
  return (
    <DetailPage
      back={{ to: "/tools", label: "Tools" }}
      title={name}
      subtitle={tool && tool.status !== "unavailable" ? tool.description : undefined}
      className="capability-page"
      actions={tool && !server && <Button variant="primary" busy={saving} busyLabel="Saving…" disabled={!detail.data}
        onClick={() => void save()}>Save tool</Button>}
      menu={tool ? toolMenu(tool, (row) => void remove(row), navigate) : []}
      notices={<>
        {message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
        {tool?.status === "unavailable" && <Notice tone="warning">{tool.description}</Notice>}
        {missing && <Notice tone="error">There is no tool named {name}.</Notice>}
      </>}
    >
      <ViewsAbout kind="tool" name={name}/>
      {!tool ? (!missing && <Loading/>) : server ? (
        <McpToolDetail tool={tool} server={server} onCorrect={(reading) => void correctReading(reading)}/>
      ) : (
        <ResourceView resource={detail}>
          {() => (
            <section className="tool-preview-layout">
              <div className="skill-editor-pane tool-editor">
                <PaneLabel aside="Python implementation · editable">{name}.py</PaneLabel>
                <ContentTextarea aria-label={`${name} Python implementation`} value={content}
                  onChange={(event) => setContent(event.target.value)}/>
              </div>
              <aside className="tool-preview-pane">
                <PaneLabel>Python preview</PaneLabel>
                <pre><code>{content || "# Nothing implemented yet."}</code></pre>
              </aside>
            </section>
          )}
        </ResourceView>
      )}
    </DetailPage>
  );
}

/** A new tool: a name and what it does. North writes a stub you then implement and test. */
export function NewToolPage() {
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [error, setError] = useState("");
  const create = async () => {
    setError("");
    try {
      const created = await post<ToolSummary>("/web/api/tools", { name: name.trim(), description: description.trim() });
      navigate(toolPath(created.name), {
        state: { message: { tone: "success", text: "Tool candidate created. Implement and test it before activation." } },
      });
    } catch (err) {
      setError(failure(err).text);
    }
  };
  return (
    <DetailPage back={{ to: "/tools", label: "Tools" }} title="New tool" subtitle="One operation a skill can call.">
      <EntityForm
        title="Create tool"
        label="New capability"
        description="Tools are atomic Python operations called by skills."
        submitLabel="Create tool"
        canSubmit={Boolean(name.trim() && description.trim())}
        onSubmit={create}
        onCancel={() => navigate("/tools")}
        error={error}
        hint="North creates a non-runnable candidate stub. Activation requires a successful test."
      >
        <Field label="Name">
          <input autoFocus value={name} placeholder="search_jobs" onChange={(event) => setName(event.target.value)}/>
        </Field>
        <Field label="Description">
          <input value={description} placeholder="What should this operation do?"
            onChange={(event) => setDescription(event.target.value)}/>
        </Field>
      </EntityForm>
    </DetailPage>
  );
}
