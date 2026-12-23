import { useState } from "react";
import { post } from "../api";
import { BrowserProfiles, browserProfilesSummary, type BrowserEngine, type BrowserProfile } from "../browserProfiles";
import {
  CodingAgents, ProviderConnections, providersSummary, Secrets, secretsSummary, TelegramConnection, telegramSummary,
  type SecretsList, type TelegramStatus,
} from "../connections";
import { configureDisplayTimezone, Modal, PageHeader, Panel, YoloBadge } from "../components";
import { useResource } from "../hooks";
import { Button, Field, ListRow, Loading, Notice, Status, Tabs, Note, type Tone } from "../kit";
import { McpServers, serversSummary, type McpServerRow } from "../mcpServers";
import { ReadinessMeter } from "../readiness";

export interface ModeOption {
  value: string;
  description: string;
}
/** One row of the Models panel: a model as "provider:model_id", or "" for Auto ranked by power. */
export interface ModelRow {
  model: string;
  power: string;
}
/** A kind of work, and its own row - null when it is "Same as default". */
export interface KindRow {
  kind: string;
  label: string;
  description: string;
  choice: ModelRow | null;
}
/** The model that turns text into vectors. Shown, not chosen: a new one means embedding all memory again. */
export interface EmbeddingsRow {
  model: string;
  provider: string;
  local: boolean;
  state: string;
  detail: string;
}
export interface ModelsData {
  default: ModelRow;
  kinds: KindRow[];
  embeddings?: EmbeddingsRow;
}
export interface SettingsData {
  power: string;
  autonomy: string;
  // The approval modes, served by the API so every surface lists the same ones.
  autonomy_options: ModeOption[];
  models: ModelsData;
  timezone: string;
  timezone_options: string[];
  local_time: string;
}
export type SettingsUpdate = Partial<Omit<SettingsData, "models">> & {
  models?: Record<string, ModelRow | null>;
};
export interface ProviderModels {
  provider: string;
  models: string[];
}

export const POWERS = ["eco", "cruise", "sport"];

/** A row's choice as one list value: "same", "auto:eco", or "model:provider:model_id". */
export const choiceValue = (choice: ModelRow | null): string =>
  !choice ? "same" : choice.model ? `model:${choice.model}` : `auto:${choice.power}`;

/** The choice a list value stands for. A chosen model keeps the row's power for a later Auto. */
export const valueChoice = (value: string, current: ModelRow | null): ModelRow | null => {
  if (value === "same") return null;
  if (value.startsWith("auto:")) return { model: "", power: value.slice(5) };
  return { model: value.slice(6), power: current?.power || "cruise" };
};

/** What a row runs on, in a few words: the model's own name, or Auto and its power. */
export const choiceText = (choice: ModelRow): string =>
  // Split once: a model id may itself contain a colon.
  choice.model ? choice.model.slice(choice.model.indexOf(":") + 1) : `Auto · ${choice.power}`;

/** One list for a row (#80): Same as default, Auto with each power, then each provider's models. */
export function ModelSelect({ label, choice, sameAs, catalog, busy, onChange }: {
  label: string;
  choice: ModelRow | null;
  // The Default row's choice, offered as "Same as default"; absent on the Default row itself.
  sameAs?: ModelRow;
  catalog: ProviderModels[];
  busy: boolean;
  onChange: (choice: ModelRow | null) => void;
}) {
  const value = choiceValue(choice);
  const listed = catalog.some((row) => row.models.some((id) => value === `model:${row.provider}:${id}`));
  return (
    <Field label={label} hideLabel>
      <select value={value} disabled={busy} onChange={(event) => onChange(valueChoice(event.target.value, choice))}>
        {sameAs && <option value="same">Same as default ({choiceText(sameAs)})</option>}
        <optgroup label="North chooses">
          {POWERS.map((power) => (
            <option key={power} value={`auto:${power}`}>Auto · {power}</option>
          ))}
        </optgroup>
        {/* A saved model the catalog no longer lists stays visible, rather than the list showing another. */}
        {choice?.model && !listed && (
          <optgroup label="Not reachable now">
            <option value={value}>{choice.model}</option>
          </optgroup>
        )}
        {catalog.map((row) => (
          <optgroup key={row.provider} label={row.provider}>
            {row.models.map((id) => (
              <option key={id} value={`model:${row.provider}:${id}`}>{id}</option>
            ))}
          </optgroup>
        ))}
      </select>
    </Field>
  );
}

/** The one place models and power are shown and set (#80): every row, each with one list. */
export function ModelsPanel({ models, catalog, busy, save }: {
  models: ModelsData;
  catalog: ProviderModels[];
  busy: boolean;
  /** Change rows by name: "default" or a kind; null makes a kind follow the default again. */
  save: (rows: Record<string, ModelRow | null>) => void;
}) {
  return (
    <div>
      <Note>
        Auto lets north pick, cheapest first (eco) to most capable (sport). A model you choose is the
        only one called: if it fails, the work stops.
      </Note>
      <ListRow title="Default" description="Used by every row set to Same as default."
        actions={<ModelSelect label="Default" choice={models.default} catalog={catalog} busy={busy}
          onChange={(choice) => choice && save({ default: choice })} />} />
      {models.kinds.map((row) => (
        <ListRow key={row.kind} title={row.label} description={row.description}
          actions={<ModelSelect label={row.label} choice={row.choice} sameAs={models.default} catalog={catalog}
            busy={busy} onChange={(choice) => save({ [row.kind]: choice })} />} />
      ))}
      {models.embeddings && <EmbeddingsListRow embeddings={models.embeddings} />}
    </div>
  );
}

/** Where the Embeddings row says the model runs. */
export function embeddingsWhere(embeddings: EmbeddingsRow): string {
  if (embeddings.local) return "On-device. No data leaves this Mac.";
  return embeddings.provider ? `From ${embeddings.provider}.` : "Not configured.";
}

/** The model north runs itself, for memory, skill and tool search. It is named because every stored vector carries it. */
function EmbeddingsListRow({ embeddings }: { embeddings: EmbeddingsRow }) {
  return (
    <ListRow title="Embeddings" description={`Memory, skill and tool search. ${embeddingsWhere(embeddings)}`}
      actions={<code>{embeddings.model || "–"}</code>}>
      {/* The model can be named and still fail to load. */}
      {embeddings.state === "unavailable" && (
        <Notice tone="error">
          Not working: {embeddings.detail}. Skills cannot be learned, and tool, code and memory search fall back to keywords.
        </Notice>
      )}
    </ListRow>
  );
}

export function SettingsPage() {
  const resource = useResource<SettingsData>("/orchestrator/settings");
  const catalog = useResource<ProviderModels[]>("/orchestrator/inference/catalog");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const update = async (body: SettingsUpdate) => {
    // A dial is one choice at a time: a second press while the first saves is dropped.
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const saved = await post<SettingsData>("/orchestrator/settings", body);
      configureDisplayTimezone(saved.timezone);
      await resource.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  const autonomy = resource.data?.autonomy;
  const autonomyOptions = resource.data?.autonomy_options || [];
  const currentMode = autonomyOptions.find(
    (option) => option.value === autonomy,
  );
  const models = resource.data?.models;
  return (
    <div className="page">
      <PageHeader
        title="Settings"
        subtitle="Which models north uses, how it asks, and what it connects to."
        actions={<Button to="/setup">Setup guide</Button>}
      />
      {error && <Notice tone="error">{error}</Notice>}
      <div className="settings-grid">
        <Panel title="Models" className="models-panel">
          {catalog.error && <Notice tone="error">Could not read the model catalog: {catalog.error}</Notice>}
          {models ? (
            <ModelsPanel models={models} catalog={catalog.data || []} busy={busy}
              save={(rows) => void update({ models: rows })} />
          ) : resource.loading ? <Loading /> : null}
        </Panel>
        <Panel title="Autonomy" className="autonomy-panel">
          <Tabs
            label="Approval mode"
            value={autonomy || ""}
            onChange={(value) => void update({ autonomy: value })}
            items={autonomyOptions.map((option) => ({ value: option.value, label: option.value }))}
          />
          <Note>
            {currentMode?.description}
            <YoloBadge mode={autonomy} />
          </Note>
          <ReadinessMeter />
        </Panel>
        <Panel title="Time zone">
          {resource.loading ? (
            <Loading />
          ) : (
            <Field label="North uses">
              <select
                value={resource.data?.timezone || "UTC"}
                disabled={busy}
                onChange={(event) => void update({ timezone: event.target.value })}
              >
                {(
                  resource.data?.timezone_options || [
                    resource.data?.timezone || "UTC",
                  ]
                ).map((timezone) => (
                  <option value={timezone} key={timezone}>
                    {timezone.replaceAll("_", " ")}
                  </option>
                ))}
              </select>
            </Field>
          )}
          <Note>
            Current North time: {resource.data?.local_time || "–"}. New
            schedules and times without an explicit zone use this setting.
          </Note>
        </Panel>
        <Connections />
      </div>
    </div>
  );
}

type Summary = { label: string; tone: Tone };
type ConnectionKey = "providers" | "agents" | "browsers" | "telegram" | "mcp" | "secrets";

/** Each thing North connects to: one row in Settings, and its panel in a modal. */
export const CONNECTIONS: { key: ConnectionKey; title: string; description: string }[] = [
  { key: "providers", title: "AI providers", description: "The models North thinks with. North needs one." },
  { key: "agents", title: "Coding agents", description: "The agents North hands coding to. North checks them when you open this." },
  { key: "browsers", title: "Browser profiles", description: "The browsers North can use for a task." },
  { key: "telegram", title: "Telegram", description: "Tasks and approvals from your phone." },
  { key: "mcp", title: "MCP servers", description: "More tools from servers you add, such as mail or a calendar. North ships none." },
  { key: "secrets", title: "Secrets", description: "Keys and passwords for the tools North makes for you." },
];

/** What North connects to, as a short list. A row opens the connection's own panel, the same one Setup shows. */
export function Connections() {
  // Read one time, and again when a modal closes: a row says where things stand, its panel keeps itself current.
  const system = useResource<{ providers: any[] }>("/web/api/system");
  const browsers = useResource<{ profiles: BrowserProfile[]; engine?: BrowserEngine }>("/web/api/browser/profiles");
  const telegram = useResource<TelegramStatus>("/web/api/telegram");
  // MCP servers start after North does, so this row is read again while the page is open.
  const mcp = useResource<{ servers: McpServerRow[] }>("/web/api/mcp", 10000);
  const secrets = useResource<SecretsList>("/web/api/secrets");
  const [open, setOpen] = useState<ConnectionKey | "">("");
  const summaries: Record<ConnectionKey, Summary | null> = {
    providers: system.data && providersSummary(system.data.providers || []),
    agents: null,
    browsers: browsers.data && browserProfilesSummary(browsers.data.profiles || [], browsers.data.engine),
    telegram: telegram.data && telegramSummary(telegram.data),
    mcp: mcp.data && serversSummary(mcp.data.servers || []),
    secrets: secrets.data && secretsSummary(secrets.data),
  };
  const close = () => {
    setOpen("");
    for (const resource of [system, browsers, telegram, mcp, secrets]) void resource.reload();
  };
  const current = CONNECTIONS.find((connection) => connection.key === open);
  return (
    <>
      <Panel title="Connections" className="connections-panel"
        about="What North connects to. Open a row to add, change or remove a connection. Setup walks through the same controls.">
        {CONNECTIONS.map((connection) => {
          const summary = summaries[connection.key];
          return <ListRow key={connection.key} title={connection.title} description={connection.description}
            status={summary && <Status label={summary.label} tone={summary.tone}/>}
            onOpen={() => setOpen(connection.key)}/>;
        })}
      </Panel>
      <Modal open={Boolean(current)} title={current?.title || ""} eyebrow="Connection" className="connection-modal" onClose={close}>
        {open === "providers" && <ProviderConnections />}
        {open === "agents" && <CodingAgents />}
        {open === "browsers" && <BrowserProfiles />}
        {open === "telegram" && <TelegramConnection />}
        {open === "mcp" && <McpServers />}
        {open === "secrets" && <Secrets />}
      </Modal>
    </>
  );
}
