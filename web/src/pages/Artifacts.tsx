import { useEffect, useState } from "react";
import "highlight.js/styles/github-dark.css";
import { useNavigate, useParams } from "react-router-dom";
import { del, post } from "../api";
import { askNorth } from "../askNorth";
import { MarkdownPane, timeAgo } from "../components";
import { useDialog } from "../dialog";
import {
  Button, CardGrid, confirmDelete, DetailPage, Empty, EntityCard, EntityTable, ListPage, Loading, Notice, ResourceView, Tabs,
  type Column, type MenuItem,
} from "../kit";
import { useListFilter, useResource } from "../hooks";
import { failure, type PageMessage } from "./capabilities";
import type { Artifact } from "../types";

// The pipeline stages, in the order they run - so a task's artifacts read as the
// story of that run rather than in whatever order the filesystem returned them.
export const stageOrder = ["research", "architecture", "implementation", "qa"];
export const stageIcon: Record<string, string> = {
  news: "☼",
  notes: "✎",
  wellness: "♥",
  research: "◇",
  architecture: "▣",
  implementation: "▸",
  qa: "✓",
};

const OWNER_KIND: Record<string, string> = { flow: "Flow", session: "Session", task: "Task" };

/** The line under a file's name: its kind, its size when known, and when it changed. */
export function artifactMeta(file: Artifact): string {
  return [file.kind, file.size ? `${Math.ceil(file.size / 1024)} KB` : "", timeAgo(file.updated_at)].filter(Boolean).join(" · ");
}

/** How a file is shown: as a page, as Markdown, as colored text, by the browser's own player or viewer,
 *  or not at all (only a download). */
export type ArtifactView = "page" | "markdown" | "code" | "image" | "audio" | "video" | "pdf" | "file";

const TEXT_APPLICATION_TYPES = new Set(["application/json", "application/xml", "application/x-yaml", "application/yaml"]);
const PAGE_TYPES = new Set(["text/html", "application/xhtml+xml"]);

/** The view for a file. Every text type the viewer does not know is colored text, so a new kind of file
 *  needs no new code: before, every text file went through the Markdown pane, and an HTML page or a JSON
 *  file showed as raw text. Shown as text, a 5-second recording was a screen of bytes (issue #81). */
export function artifactView(mediaType: string): ArtifactView {
  if (PAGE_TYPES.has(mediaType)) return "page";
  if (mediaType === "text/markdown") return "markdown";
  if (mediaType.startsWith("text/") || TEXT_APPLICATION_TYPES.has(mediaType)) return "code";
  for (const view of ["image", "audio", "video"] as const) if (mediaType.startsWith(`${view}/`)) return view;
  return mediaType === "application/pdf" ? "pdf" : "file";
}

/** Whether the viewer needs the file's text, which only /artifacts/{id} returns. */
const needsText = (view: ArtifactView) => view === "markdown" || view === "code";

/** The file's extension, which names its language for coloring ("" when it has none). */
export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/** JSON indented, so a one-line file reads as a structure; anything that does not parse stays as it is. */
export function readable(text: string, extension: string): string {
  if (extension !== "json") return text;
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

// Larger text is shown plain: coloring two megabytes would hold the page for seconds.
const COLOR_LIMIT_CHARS = 300_000;

/** Text colored by its language, plain until the colorer loads. highlight.js names the language from the
 *  extension when it knows it, and detects it from the text when it does not, so a new kind of file needs
 *  nothing. It is one file loaded when a file opens: Shiki, tried first, made the built dashboard 11 MB
 *  in 314 files, one per language and theme. */
function CodeView({ name, text }: { name: string; text: string }) {
  const extension = extensionOf(name);
  const shown = readable(text, extension);
  const [colored, setColored] = useState("");
  useEffect(() => {
    if (shown.length > COLOR_LIMIT_CHARS) return;
    let current = true;
    import("highlight.js/lib/common")
      .then(({ default: hljs }) => {
        const result = extension && hljs.getLanguage(extension)
          ? hljs.highlight(shown, { language: extension, ignoreIllegals: true })
          : hljs.highlightAuto(shown);
        if (current) setColored(result.value);
      })
      .catch(() => undefined);  // plain text stays: coloring is a help, not the content
    return () => { current = false; };
  }, [shown, extension]);
  // highlight.js escapes the text it colors; the file's own markup never becomes part of the page.
  return <pre className="artifact-code hljs">{colored
    ? <code dangerouslySetInnerHTML={{ __html: colored }}/>
    : <code>{shown}</code>}</pre>;
}

/** Where the file itself is served, with its media type. */
export const artifactFileUrl = (file: Artifact) => `/web/api/artifacts/${file.id}/file`;

/** The file manager's name on this computer. The dashboard is served to this computer only (§12.6),
 *  so the browser's platform is north's. */
export function fileManagerName(platform: string): string {
  if (/mac/i.test(platform)) return "Finder";
  if (/win/i.test(platform)) return "Explorer";
  return "folder";
}

const thisPlatform = () => {
  const nav = typeof navigator === "undefined" ? undefined : navigator as Navigator & { userAgentData?: { platform?: string } };
  return nav?.userAgentData?.platform || nav?.platform || "";
};

/** A video file, or a sound bar when the file holds only sound: north records audio into `.mov`,
 *  which showed an empty black picture box above the controls. */
function Recording({ url }: { url: string }) {
  const [soundOnly, setSoundOnly] = useState(false);
  return <video className={`artifact-media${soundOnly ? " artifact-sound-only" : ""}`} src={url} controls preload="metadata"
    onLoadedMetadata={event => setSoundOnly(event.currentTarget.videoWidth === 0)}/>;
}

/** The file as the browser shows it; text goes through the shared Markdown pane. */
export function ArtifactBody({ file }: { file: Artifact }) {
  const url = artifactFileUrl(file);
  const view = artifactView(file.media_type);
  const download = <p className="artifact-download"><a href={url} download={file.name}>Download {file.name}</a></p>;
  if (view === "markdown") return <MarkdownPane>{file.content || ""}</MarkdownPane>;
  if (view === "code") return <CodeView name={file.name} text={file.content || ""}/>;
  // A page, sealed by the file route's own `Content-Security-Policy: sandbox`: its scripts run, with no
  // access to north. The seal is on the file, not this frame, so it holds when the file is opened alone;
  // a `sandbox` attribute here was refused outright by some browsers, which showed an empty frame.
  if (view === "page") return <iframe className="artifact-media artifact-page" src={url} title={file.name}/>;
  if (view === "image") return <><img className="artifact-media" src={url} alt={file.name}/>{download}</>;
  if (view === "video") return <><Recording url={url}/>{download}</>;
  if (view === "audio") return <><audio className="artifact-media" src={url} controls preload="metadata"/>{download}</>;
  if (view === "pdf") return <><iframe className="artifact-media artifact-pdf" src={url} title={file.name}/>{download}</>;
  return <><Empty>This kind of file ({file.media_type}) cannot be shown here.</Empty>{download}</>;
}

/** A file's own page. Every page that lists files links here. */
export const artifactPath = (file: Pick<Artifact, "id">) => `/artifacts/${encodeURIComponent(file.id)}`;

/** One file as a card that opens its page: a task's outputs on the task's page. */
export function ArtifactCard({ file }: { file: Artifact }) {
  return <EntityCard icon={stageIcon[file.kind] || "◇"} title={file.name} meta={artifactMeta(file)} to={artifactPath(file)}/>;
}

/** Files as cards, each opening its own page. */
export function ArtifactGrid({ files }: { files: Artifact[] }) {
  return <CardGrid>{files.map(file => <ArtifactCard key={file.id} file={file}/>)}</CardGrid>;
}

/** Show in Finder, ask North to change it, delete it: the same from a file's row and from its page. */
function useArtifactActions(say: (message: PageMessage) => void, deleted: () => void) {
  const dialog = useDialog();
  const navigate = useNavigate();
  const manager = fileManagerName(thisPlatform());
  /** North shows the file in the file manager; it never opens it (CODING_STYLE §5.1). */
  const reveal = async (file: Artifact) => {
    try {
      await post(`/web/api/artifacts/${encodeURIComponent(file.id)}/reveal`, {});
      say({ tone: "success", text: `Shown in ${manager}.` });
    } catch (error) {
      say(failure(error));
    }
  };
  const ask = async (file: Artifact) => {
    try {
      navigate(await askNorth(`Change ${file.name}`, `Change the file ${file.name} (${file.kind}): `));
    } catch (error) {
      say(failure(error));
    }
  };
  const remove = async (file: Artifact) => {
    if (!(await confirmDelete(dialog, { noun: "file", name: file.name }))) return;
    try {
      await del(`/web/api/artifacts/${encodeURIComponent(file.id)}`);
      say({ tone: "success", text: `${file.name} deleted.` });
      deleted();
    } catch (error) {
      say(failure(error));
    }
  };
  const menu = (file: Artifact, onPage = false): MenuItem[] => [
    ...(onPage ? [] : [{ label: `Show in ${manager}`, onSelect: () => void reveal(file) }]),
    { label: "Ask North to change this", onSelect: () => void ask(file) },
    { label: "Delete", danger: true, onSelect: () => void remove(file) },
  ];
  return { reveal, menu, manager };
}

// The list pages' one column order: the thing, its facts, when it last changed.
const ARTIFACT_COLUMNS: Column[] = [
  { key: "file", label: "File", width: "minmax(0, 2fr)" },
  { key: "owner", label: "Made by", width: "minmax(0, 1.6fr)" },
  { key: "size", label: "Size", width: "72px" },
  { key: "updated", label: "Updated", width: "88px" },
];

const OWNER_TABS = [
  { value: "all", label: "All" },
  { value: "session", label: "Sessions" },
  { value: "flow", label: "Flows" },
  { value: "task", label: "Tasks" },
];

/** Every file north made, newest first, with the flow, session or task that made it. */
export function ArtifactLibrary() {
  const resource = useResource<Artifact[]>("/web/api/artifacts", 10000);
  const [message, setMessage] = useState<PageMessage | null>(null);
  const act = useArtifactActions(setMessage, () => void resource.reload());
  const files = resource.data || [];
  const list = useListFilter(files, file => `${file.name} ${file.kind} ${file.owner?.name || ""}`, file => file.owner?.kind || "");
  const tabs = OWNER_TABS.map(tab => ({
    ...tab, count: tab.value === "all" ? files.length : files.filter(file => file.owner?.kind === tab.value).length,
  }));
  return <ListPage
    title="Artifacts"
    subtitle="Everything North has made."
    tabs={<Tabs label="Made by" items={tabs} value={list.filter} onChange={list.setFilter}/>}
    search={{ value: list.query, onChange: list.setQuery, label: "Search files", count: `${list.shown.length} of ${files.length}` }}
    notices={<>
      {resource.error && resource.data && <Notice tone="error">{resource.error}</Notice>}
      {message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
    </>}
  >
    <ResourceView resource={resource}>
      {() => <EntityTable label="Artifacts" columns={ARTIFACT_COLUMNS} rows={list.shown} rowKey={file => file.id}
        rowName={file => file.name} to={artifactPath} menu={file => act.menu(file)}
        empty={list.query || list.filter !== "all" ? "No file matches." : "No files have been generated yet."}
        cell={(file, key) => {
          if (key === "file") return <><b>{stageIcon[file.kind] || "◇"} {file.name}</b><small>{file.kind}</small></>;
          if (key === "owner") return file.owner ? <>{OWNER_KIND[file.owner.kind]} · {file.owner.name}</> : "—";
          if (key === "size") return file.size ? `${Math.ceil(file.size / 1024)} KB` : "—";
          return timeAgo(file.updated_at);
        }}/>}
    </ResourceView>
  </ListPage>;
}

export function Artifacts() {
  return <ArtifactLibrary/>;
}

/** One file's page: the file as the browser shows it, who made it, and what you can do with it. */
export function ArtifactPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const files = useResource<Artifact[]>("/web/api/artifacts", 30000);
  const listed = files.data?.find(file => file.id === id);
  // Only a text file needs its content read; any other file is shown from its own address.
  const needs = listed ? needsText(artifactView(listed.media_type)) : true;
  const detail = useResource<Artifact>(needs ? `/web/api/artifacts/${encodeURIComponent(id)}` : null);
  const [message, setMessage] = useState<PageMessage | null>(null);
  const act = useArtifactActions(setMessage, () => navigate("/artifacts"));
  const file: Artifact | undefined = detail.data ? { ...listed, ...detail.data } : listed;
  const owner = listed?.owner;
  return <DetailPage
    back={{ to: "/artifacts", label: "Artifacts" }}
    title={file?.name || "File"}
    subtitle={file ? artifactMeta(file) : undefined}
    actions={<>
      {owner && <Button to={owner.link}>{`${OWNER_KIND[owner.kind]}: ${owner.name}`}</Button>}
      {file && <Button onClick={() => void act.reveal(file)}>Show in {act.manager}</Button>}
    </>}
    menu={file ? act.menu(file, true) : []}
    notices={<>
      {message && <Notice tone={message.tone} onDismiss={() => setMessage(null)}>{message.text}</Notice>}
      {detail.error && <Notice tone="error">{detail.error}</Notice>}
    </>}
  >
    {file ? <ArtifactBody file={file}/> : !detail.error && <Loading/>}
  </DetailPage>;
}
