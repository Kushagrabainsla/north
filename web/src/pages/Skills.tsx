// Skills: the list (/skills), one skill's own page (/skills/<name>), and a new skill (/skills/new).
// A row opens the skill's page; what else it can do is in its ⋯ menu, and the same items are in
// the page's menu (skillMenu), so a row and its page never disagree.

import { useEffect, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { ViewsAbout } from "./Views";
import { api, del, post } from "../api";
import { MarkdownPane } from "../components";
import { useDialog } from "../dialog";
import { useListFilter, useResource } from "../hooks";
import {
  ActionBar, Button, confirmDelete, DetailPage, EntityForm, EntityTable, Field, ListPage, Notice, PaneLabel,
  ResourceView, Tabs, type MenuItem,
} from "../kit";
import {
  capabilityCell, capabilityColumns, capabilityText, ContentTextarea, failure, skillRunsAs, sourceKind, sourceLabel, sourceTabs,
  type PageMessage, type SkillDetail, type SkillSummary, type ToolSummary,
} from "./capabilities";

export interface SkillCreateDraft {
  name: string;
  description: string;
  domains: string;
  instructions: string;
  tools: string[];
  approval: "never" | "on_mutation" | "before_step";
  inputs: string;
  outputs: string;
  successCriteria: string;
}

export const emptySkill = (): SkillCreateDraft => ({
  name: "",
  description: "",
  domains: "general",
  instructions: "",
  tools: [],
  approval: "never",
  inputs: "",
  outputs: "result",
  successCriteria: "The requested procedure completed and returned verifiable evidence.",
});

export const fieldSchema = (value: string) => {
  const names = value.split(",").map((item) => item.trim()).filter(Boolean);
  return {
    type: "object",
    properties: Object.fromEntries(names.map((name) => [name, { type: "string" }])),
    required: names,
    additionalProperties: true,
  };
};

const SKILL_COLUMNS = capabilityColumns("Skill", "Runs as");
export const skillPath = (name: string) => `/skills/${encodeURIComponent(name)}`;

/** What a skill's row and page offer besides opening it. A built-in has nothing to remove: editing it
 *  on its page makes your own copy, and deleting that copy brings the built-in back. */
export function skillMenu(skill: SkillSummary, remove: (skill: SkillSummary) => void): MenuItem[] {
  if (sourceKind(skill.source) !== "yours") return [];
  return [{ label: skill.overrides_builtin ? "Restore built-in" : "Delete", danger: true, onSelect: () => remove(skill) }];
}

/** Ask, then delete your skill or your copy of a built-in. Returns whether it went. */
async function removeSkill(dialog: ReturnType<typeof useDialog>, skill: SkillSummary): Promise<boolean> {
  const restore = Boolean(skill.overrides_builtin);
  const yes = await confirmDelete(dialog, {
    noun: "skill", name: skill.name, verb: restore ? "Restore" : "Delete",
    consequence: restore ? "Your changes go, and the built-in skill takes their place." : undefined,
  });
  if (!yes) return false;
  await del(`/web/api/skills/${encodeURIComponent(skill.name)}`);
  return true;
}

export function Skills() {
  const dialog = useDialog();
  const skills = useResource<SkillSummary[]>("/web/api/skills", 10000);
  const [message, setMessage] = useState<PageMessage | null>(null);
  const rows = skills.data || [];
  const list = useListFilter(rows, capabilityText, (skill) => sourceKind(skill.source));
  const remove = async (skill: SkillSummary) => {
    try {
      if (!(await removeSkill(dialog, skill))) return;
      setMessage({ tone: "success", text: skill.overrides_builtin ? `${skill.name} is the built-in again.` : `${skill.name} deleted.` });
      await skills.reload();
    } catch (error) {
      setMessage(failure(error));
    }
  };
  return (
    <ListPage
      title="Skills"
      subtitle="The playbooks North follows."
      className="capability-page"
      action={<Button variant="primary" to="/skills/new">+ New skill</Button>}
      tabs={<Tabs label="Show skills" items={sourceTabs(rows)} value={list.filter} onChange={list.setFilter}/>}
      search={{ value: list.query, onChange: list.setQuery, label: "Search skills", count: `${list.shown.length} of ${rows.length}` }}
      notices={<>
        {skills.data && skills.error && <Notice tone="error">{skills.error}</Notice>}
        {message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
      </>}
    >
      <ResourceView resource={skills}>
        {() => (
          <EntityTable
            label="Skills"
            columns={SKILL_COLUMNS}
            rows={list.shown}
            rowKey={(skill) => skill.name}
            to={(skill) => skillPath(skill.name)}
            menu={(skill) => skillMenu(skill, (row) => void remove(row))}
            empty={list.query || list.filter !== "all" ? "No skill matches." : "No skills have been created yet."}
            cell={(skill, key) => capabilityCell(skill, key, (row) => skillRunsAs(row.execution))}
          />
        )}
      </ResourceView>
    </ListPage>
  );
}

/** One skill's page: its instructions to edit on the left, as they read on the right. */
export function SkillPage() {
  const { name = "" } = useParams();
  const navigate = useNavigate();
  const dialog = useDialog();
  const arrived = (useLocation().state as { message?: PageMessage } | null)?.message || null;
  const skills = useResource<SkillSummary[]>("/web/api/skills", 10000);
  const detail = useResource<SkillDetail>(`/web/api/skills/${encodeURIComponent(name)}`);
  const [content, setContent] = useState("");
  const [message, setMessage] = useState<PageMessage | null>(arrived);
  const [saving, setSaving] = useState(false);
  const loaded = detail.data?.content;
  useEffect(() => { if (loaded !== undefined) setContent(loaded); }, [loaded]);
  const skill = skills.data?.find((row) => row.name === name);
  const builtin = (skill?.source || detail.data?.source) === "builtin";
  const save = async () => {
    setSaving(true);
    try {
      await api(`/web/api/skills/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ content }) });
      setMessage({
        tone: "success",
        text: builtin
          ? "Saved as your own copy of the built-in, as a candidate. Validate it before activation."
          : "Skill saved as a candidate. Validate it before activation.",
      });
      await Promise.all([skills.reload(), detail.reload()]);
    } catch (error) {
      setMessage(failure(error));
    } finally {
      setSaving(false);
    }
  };
  const remove = async (row: SkillSummary) => {
    try {
      if (!(await removeSkill(dialog, row))) return;
      if (row.overrides_builtin) {
        setMessage({ tone: "success", text: `${row.name} is the built-in again.` });
        await Promise.all([skills.reload(), detail.reload()]);
      } else navigate("/skills");
    } catch (error) {
      setMessage(failure(error));
    }
  };
  return (
    <DetailPage
      back={{ to: "/skills", label: "Skills" }}
      title={name}
      subtitle={skill?.description}
      className="capability-page"
      actions={<Button variant="primary" busy={saving} busyLabel="Saving…" disabled={!detail.data} onClick={() => void save()}>
        {builtin ? "Save as my copy" : "Save skill"}
      </Button>}
      menu={skill ? skillMenu(skill, (row) => void remove(row)) : []}
      notices={message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
    >
      <ViewsAbout kind="skill" name={name}/>
      <ResourceView resource={detail}>
        {() => (
          <section className="skill-preview-layout">
            <div className="skill-editor-pane">
              <PaneLabel aside={builtin ? `${sourceLabel("builtin")} · saving makes your own copy` : "Markdown instructions · editable"}>
                {name}/SKILL.md
              </PaneLabel>
              <ContentTextarea
                aria-label={`${name} Markdown skill instructions`}
                value={content}
                onChange={(event) => setContent(event.target.value)}
              />
            </div>
            <aside className="skill-preview-pane">
              <MarkdownPane label="Rendered Markdown">{content || "Nothing written yet."}</MarkdownPane>
            </aside>
          </section>
        )}
      </ResourceView>
    </DetailPage>
  );
}

/** A new skill: its procedure and the contract flows rely on, on a page of its own. */
export function NewSkillPage() {
  const navigate = useNavigate();
  const tools = useResource<ToolSummary[]>("/web/api/tools", 10000);
  const [draft, setDraft] = useState<SkillCreateDraft>(emptySkill());
  const [error, setError] = useState("");
  const canCreate = Boolean(
    draft.name.trim() && draft.description.trim() && draft.instructions.trim() && draft.successCriteria.trim(),
  );
  const addableTools = (tools.data || []).filter((tool) => tool.status === "active" && !draft.tools.includes(tool.name));
  const create = async () => {
    setError("");
    try {
      const created = await post<SkillDetail>("/web/api/skills", {
        name: draft.name.trim(),
        description: draft.description.trim(),
        instructions: draft.instructions.trim(),
        domains: draft.domains.split(",").map((domain) => domain.trim()).filter(Boolean),
        tools: draft.tools,
        approval: draft.approval,
        inputs: fieldSchema(draft.inputs),
        outputs: fieldSchema(draft.outputs),
        success_criteria: draft.successCriteria.split("\n").map((item) => item.trim()).filter(Boolean),
      });
      navigate(skillPath(created.name), {
        state: { message: { tone: "success", text: "Skill candidate created. Validate its selection before activation." } },
      });
    } catch (err) {
      setError(failure(err).text);
    }
  };
  return (
    <DetailPage back={{ to: "/skills", label: "Skills" }} title="New skill" subtitle="A procedure North can follow, step by step.">
      <EntityForm
        title="Create skill"
        label="New procedure"
        description="Define the procedure and its executable contract once. Flows will depend only on this skill."
        submitLabel="Create skill"
        canSubmit={canCreate}
        onSubmit={create}
        onCancel={() => navigate("/skills")}
        error={error}
        hint="Use a lowercase, hyphenated name. Descriptions start with “Use when”."
      >
        <Field label="Name">
          <input autoFocus value={draft.name} placeholder="review-job-match"
            onChange={(event) => setDraft({ ...draft, name: event.target.value })}/>
        </Field>
        <Field label="Domains">
          <input value={draft.domains} placeholder="general, research"
            onChange={(event) => setDraft({ ...draft, domains: event.target.value })}/>
        </Field>
        <Field label="Description" wide>
          <input value={draft.description} placeholder="Use when North should review a job match."
            onChange={(event) => setDraft({ ...draft, description: event.target.value })}/>
        </Field>
        <Field label="Minimum approval">
          <select value={draft.approval}
            onChange={(event) => setDraft({ ...draft, approval: event.target.value as SkillCreateDraft["approval"] })}>
            <option value="never">No mutations</option>
            <option value="on_mutation">Ask before each mutation</option>
            <option value="before_step">Ask once before the step</option>
          </select>
        </Field>
        <Field label="Allowed tools" wide
          hint={draft.tools.length ? "Click a tool to take it off the list." : "No tools. This skill can reason only."}>
          <select value="" aria-label="Add a tool" onChange={(event) => {
            const tool = event.target.value;
            if (tool && !draft.tools.includes(tool)) setDraft({ ...draft, tools: [...draft.tools, tool] });
          }}>
            <option value="">Add an atomic tool</option>
            {addableTools.map((tool) => (
              <option key={tool.name} value={tool.name}>{tool.name}{tool.mutating ? " · makes changes" : ""}</option>
            ))}
          </select>
          {draft.tools.length > 0 && (
            <ActionBar align="start">
              {draft.tools.map((tool) => (
                <Button key={tool} size="sm" aria-label={`Remove ${tool}`}
                  onClick={() => setDraft({ ...draft, tools: draft.tools.filter((item) => item !== tool) })}>
                  {tool} ×
                </Button>
              ))}
            </ActionBar>
          )}
        </Field>
        <Field label="Required input fields" hint="Comma-separated names.">
          <input value={draft.inputs} placeholder="resume, job_url"
            onChange={(event) => setDraft({ ...draft, inputs: event.target.value })}/>
        </Field>
        <Field label="Required output fields" hint="Comma-separated names.">
          <input value={draft.outputs} placeholder="result, evidence"
            onChange={(event) => setDraft({ ...draft, outputs: event.target.value })}/>
        </Field>
        <Field label="Success criteria" wide>
          <textarea rows={3} value={draft.successCriteria} placeholder="One verifiable condition per line."
            onChange={(event) => setDraft({ ...draft, successCriteria: event.target.value })}/>
        </Field>
        <Field label="Markdown instructions" wide>
          <textarea rows={10} value={draft.instructions} placeholder="Write the ordered procedure North should follow."
            onChange={(event) => setDraft({ ...draft, instructions: event.target.value })}/>
        </Field>
      </EntityForm>
      {tools.error && <Notice tone="error">Could not read the tools to choose from: {tools.error}</Notice>}
    </DetailPage>
  );
}
