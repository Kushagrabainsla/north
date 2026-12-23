import { useEffect, useState } from "react";
import { api, post } from "../api";
import { formatDay, Markdown, PageHeader, Panel, timeAgo } from "../components";
import { ActionBar, Badge, Button, confirmDelete, EntityForm, Field, ListRow, Loading, Notice, ResourceView, Stack, Status, Tabs, Toolbar, Note, PaneLabel } from "../kit";
import { UI_PREFERENCE_KEYS, usePersistentState, useResource } from "../hooks";
import { useDialog } from "../dialog";
import { Link, useSearchParams } from "react-router-dom";
import { ApprovalMemoryPanel, CoverageRulesPanel, SafeActionsPanel } from "./Approvals";

// Your profile (user.md) is not listed: North rebuilds it from your facts, so
// facts are edited on their own tab.
export const docs = ["north_stars.md", "judgement_rules.md", "soul.md"];
export const docLabels: Record<string, string> = {
  "north_stars.md": "North stars",
  "judgement_rules.md": "Judgement rules",
  "soul.md": "Soul",
};
export interface ContextDoc {
  document: string;
  content: string;
}
// Everything north has learned, in one place. Four kinds of memory that lived in
// four different states of visibility: the documents were editable here, the
// facts were listed below them, and the episodes and approval decisions had no
// endpoint at all - north was learning things nobody could look at.
// One row of tabs, no tabs inside tabs: each document is a tab of its own, beside the facts,
// the episodes, and what north learned from your approvals (the decisions it repeats for you,
// and the actions it may take without asking).
export type MemoryTab = "north_stars.md" | "judgement_rules.md" | "soul.md" | "facts" | "episodes" | "decisions" | "rules";

export const MEMORY_TABS: [MemoryTab, string][] = [
  ["north_stars.md", "North stars"],
  ["judgement_rules.md", "Judgement rules"],
  ["soul.md", "Soul"],
  ["facts", "Facts"],
  ["episodes", "Episodes"],
  ["decisions", "Learned decisions"],
  ["rules", "Safe actions"],
];

const isDocument = (tab: string) => docs.includes(tab);

/** The tab an old or outside link means: ?tab=documents&doc=soul.md is the Soul tab; ?tab=approvals is Learned decisions. */
export function memoryTabFor(tab: string | null, doc: string | null): MemoryTab | null {
  if (doc && isDocument(doc)) return doc as MemoryTab;
  if (tab === "documents") return docs[0] as MemoryTab;
  if (tab === "approvals") return "decisions";
  return MEMORY_TABS.some(([name]) => name === tab) ? (tab as MemoryTab) : null;
}

export interface Episode {
  id: string;
  task_id: string;
  domain: string;
  outcome: string;
  summary: string;
  timestamp: string;
}
// A record of what happened, so read-only: the honest way to change an episode
// is to do the thing differently, not to edit the note.
export function EpisodesPanel() {
  const resource = useResource<Episode[]>("/web/api/memory/episodes", 10000);
  const rows = resource.data || [];
  return (
    <Panel title="Episodes" label={`${rows.length} remembered`}>
      <Note>
        What north remembers of past tasks, used to recognise a situation it has
        been in before.
      </Note>
      <ResourceView resource={resource} isEmpty={(data) => !data.length} empty="No episodes recorded yet.">
        {(data) =>
          data.map((row) => (
            <ListRow
              key={row.id}
              title={row.summary}
              meta={[row.domain, row.task_id, timeAgo(row.timestamp)]}
              status={<Status value={row.outcome} />}
            />
          ))
        }
      </ResourceView>
    </Panel>
  );
}

interface Learning {
  read_up_to: string | null;
  waiting: number;
  more: boolean;
}
// Learning from your messages once fell two weeks behind with nothing on screen
// to say so. Messages of a task still running count as waiting until it ends.
export function LearningStatus() {
  const { data } = useResource<Learning>("/web/api/memory/learning", 30000);
  if (!data) return null;
  const count = `${data.waiting}${data.more ? "+" : ""} message${data.waiting === 1 ? "" : "s"}`;
  const upTo = data.read_up_to ? ` (read up to ${timeAgo(data.read_up_to)})` : "";
  return (
    <Note>
      Learning from your messages:{" "}
      {data.waiting ? `${count} not read yet${upTo}.` : "up to date."}
    </Note>
  );
}

export interface Fact {
  id: string;
  content: string;
  category: string;
  confidence: number | null;
  status: string;
  updated_at: string;
  valid_from: string | null;
  valid_until: string | null;
  ended: boolean;
}

/** When a fact is true, or that it has ended: an ended fact no longer reaches North's prompts. */
export function factDates(fact: Fact): string {
  if (fact.status === "superseded") return "replaced by a newer fact";
  if (fact.ended && fact.valid_until) return `ended ${formatDay(fact.valid_until)}`;
  if (fact.valid_from && fact.valid_until) return `true ${formatDay(fact.valid_from)} – ${formatDay(fact.valid_until)}`;
  if (fact.valid_until) return `true until ${formatDay(fact.valid_until)}`;
  if (fact.valid_from) return `true from ${formatDay(fact.valid_from)}`;
  return "";
}

// A recalled fact carries a date note, "(true until Aug 14, 2026)", so a link from
// a decision that used it matches the stored text it starts with.
const isFound = (fact: Fact, find: string) => !!find && (find === fact.content || find.startsWith(`${fact.content} (`));

const message = (err: unknown) => (err instanceof Error ? err.message : String(err));

export function Memory() {
  const dialog = useDialog();
  const [tab, setTab] = usePersistentState<MemoryTab>(
    UI_PREFERENCE_KEYS.memoryTab,
    docs[0] as MemoryTab,
    (value) => MEMORY_TABS.some(([name]) => name === value),
  );
  // The document being edited is the tab itself; on another tab it stays the last one opened.
  const doc = isDocument(tab) ? tab : docs[0];
  // A link from a decision opens the tab (and document) holding the memory it
  // used, and marks the row.
  const [params] = useSearchParams();
  const find = params.get("find") || "";
  useEffect(() => {
    const wanted = memoryTabFor(params.get("tab"), params.get("doc"));
    if (wanted) setTab(wanted);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);
  const resource = useResource<ContextDoc>(isDocument(tab) ? `/orchestrator/context/${doc}` : null);
  const facts = useResource<Fact[]>("/web/api/memory/facts", 10000);
  const [draft, setDraft] = useState<string | null>(null);
  const [factDraft, setFactDraft] = useState("");
  const [factFrom, setFactFrom] = useState("");
  const [factUntil, setFactUntil] = useState("");
  const [editingFact, setEditingFact] = useState<Fact | null>(null);
  const [savingFact, setSavingFact] = useState(false);
  // Saving or deleting can fail (the server is down, a request is refused); it
  // used to fail with nothing on screen.
  const [error, setError] = useState("");
  const attempt = async (fn: () => Promise<void>) => {
    setError("");
    try {
      await fn();
    } catch (err) {
      setError(message(err));
    }
  };
  const resetFactDraft = () => {
    setFactDraft("");
    setFactFrom("");
    setFactUntil("");
    setEditingFact(null);
  };
  const content = draft ?? resource.data?.content ?? "";
  const save = () =>
    attempt(async () => {
      await api(`/orchestrator/context/${doc}`, {
        method: "PUT",
        body: JSON.stringify({ content }),
      });
      setDraft(null);
      await resource.reload();
    });
  const removeDocument = async () => {
    const ok = await confirmDelete(dialog, {
      noun: "document",
      name: docLabels[doc],
      verb: "Reset",
      consequence: `This puts ${docLabels[doc]} back to what north ships with. Anything written here is lost.`,
    });
    if (!ok) return;
    await attempt(async () => {
      await api(`/orchestrator/context/${doc}`, { method: "DELETE" });
      setDraft(null);
      await resource.reload();
    });
  };
  const saveFact = async () => {
    if (!factDraft.trim()) return;
    // An edit keeps the fact's own topic; it used to refile every edited fact under "user".
    const body = {
      content: factDraft,
      category: editingFact?.category || "user",
      valid_from: factFrom || null,
      valid_until: factUntil || null,
    };
    setSavingFact(true);
    await attempt(async () => {
      if (editingFact)
        await api(`/web/api/memory/facts/${editingFact.id}`, { method: "PATCH", body: JSON.stringify(body) });
      else await post("/web/api/memory/facts", body);
      resetFactDraft();
      await facts.reload();
    });
    setSavingFact(false);
  };
  const removeFact = async (fact: Fact) => {
    const ok = await confirmDelete(dialog, {
      noun: "fact",
      name: fact.content,
      consequence: "north will stop using it, and stop recalling it for future tasks.",
    });
    if (!ok) return;
    await attempt(async () => {
      await api(`/web/api/memory/facts/${fact.id}`, { method: "DELETE" });
      await facts.reload();
    });
  };
  const editFact = (fact: Fact) => {
    setEditingFact(fact);
    setFactDraft(fact.content);
    setFactFrom(fact.valid_from || "");
    setFactUntil(fact.valid_until || "");
  };
  const onDocuments = isDocument(tab);
  return (
    <div className="page">
      <PageHeader
        title="Memory"
        subtitle="What North knows about you, and what it learned from your decisions."
        actions={
          onDocuments ? (
            <ActionBar danger={<Button variant="danger" onClick={() => void removeDocument()}>Reset document</Button>}>
              <Button variant="primary" disabled={draft === null} onClick={() => void save()}>
                Save document
              </Button>
            </ActionBar>
          ) : null
        }
      />
      <Tabs
        label="Memory views"
        items={MEMORY_TABS.map(([value, label]) => ({ value, label }))}
        value={tab}
        onChange={(next) => { setTab(next); setDraft(null); }}
      />
      {(tab === "facts" || tab === "episodes") && <LearningStatus />}
      {error && <Notice tone="error" onDismiss={() => setError("")}>{error}</Notice>}

      {onDocuments && (
        <>
          {resource.error && <Notice tone="error">{resource.error}</Notice>}
          <Panel title={docLabels[doc]}>
            <div className="memory-editor-grid">
              <section>
                <PaneLabel>Markdown source</PaneLabel>
                {resource.loading ? (
                  <Loading />
                ) : (
                  <textarea
                    className="document-editor"
                    aria-label={`${docLabels[doc]} source`}
                    value={content}
                    onChange={(e) => setDraft(e.target.value)}
                  />
                )}
              </section>
              <section className="memory-preview">
                <PaneLabel>Rendered preview</PaneLabel>
                <Markdown>{content || "Nothing written yet."}</Markdown>
              </section>
            </div>
          </Panel>
        </>
      )}

      {tab === "facts" && (
        <Panel title="Facts" label={`${facts.data?.length || 0} stored`}>
          <Stack>
          <EntityForm
            level={3}
            title={editingFact ? "Edit fact" : "Add a fact"}
            submitLabel={editingFact ? "Save fact" : "Add fact"}
            busy={savingFact}
            canSubmit={Boolean(factDraft.trim())}
            onSubmit={saveFact}
            onCancel={editingFact ? resetFactDraft : undefined}
          >
            <Field label="Fact" wide>
              <input
                value={factDraft}
                onChange={(e) => setFactDraft(e.target.value)}
                placeholder="Add one atomic fact…"
              />
            </Field>
            <Field label="True from">
              <input type="date" value={factFrom} onChange={(e) => setFactFrom(e.target.value)} />
            </Field>
            <Field label="Until">
              <input type="date" value={factUntil} onChange={(e) => setFactUntil(e.target.value)} />
            </Field>
          </EntityForm>
          <ResourceView resource={facts} isEmpty={(data) => !data.length} empty="No durable facts have been captured yet.">
            {(data) =>
              data.map((fact) => (
                  <ListRow
                    key={fact.id}
                    found={isFound(fact, find)}
                    title={fact.content}
                    // An ended or replaced fact is history, so it reads quieter.
                    muted={fact.ended || fact.status === "superseded"}
                    meta={[fact.category || "general", factDates(fact), `updated ${timeAgo(fact.updated_at)}`]}
                    status={
                      <Badge>
                        {fact.confidence != null
                          ? `${Math.round(Number(fact.confidence) * 100)}%`
                          : "Active"}
                      </Badge>
                    }
                    actions={
                      <>
                        <Button variant="quiet" size="sm" onClick={() => editFact(fact)}>
                          Edit
                        </Button>
                        <Button variant="danger" size="sm" onClick={() => void removeFact(fact)}>
                          Delete
                        </Button>
                      </>
                    }
                  />
              ))
            }
          </ResourceView>
          </Stack>
        </Panel>
      )}

      {tab === "episodes" && <EpisodesPanel />}
      {tab === "decisions" && <><CoverageRulesPanel /><ApprovalMemoryPanel find={find} /></>}
      {tab === "rules" && <SafeActionsPanel />}
      {onDocuments && (
        <Note>
          Reading your own files into memory is a step in <Link to="/setup">Setup</Link>.
        </Note>
      )}
    </div>
  );
}
