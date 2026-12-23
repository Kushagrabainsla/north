import { useEffect, useRef, useState } from "react";
import { del, post } from "./api";
import { timeAgo } from "./components";
import { useResource } from "./hooks";
import { ActionBar, Button, EntityTable, Field, ListRow, Loading, Note, Notice, SectionHeader, Status, type Tone } from "./kit";

/** One area of work in the meter: how often north's hidden guess matched your answer. */
export interface ReadinessArea {
  area: string;
  handled: number;
  compared: number;
  noes: number;
  noes_caught: number;
  yeses: number;
  yeses_known: number;
  standing: "ready" | "learning" | "too few" | "rules only";
  needs: string;
}
/** A practice question. North's guess comes only once you have answered. */
export interface PracticeQuestion {
  id: number;
  area: string;
  question: string;
  answer: "" | "approved" | "rejected";
  guess?: string;
  why?: string;
}
export interface ReadinessData {
  areas: ReadinessArea[];
  checked_at: string;
  model_changed: boolean;
  questions: PracticeQuestion[];
  checking: boolean;
  done: number;
  total: number;
  error: string;
}

const STANDING: Record<ReadinessArea["standing"], [string, Tone]> = {
  ready: ["Ready", "good"],
  learning: ["Learning", "warn"],
  "too few": ["Too few", "neutral"],
  "rules only": ["Rules only", "neutral"],
};
const COLUMNS = [
  { key: "area", label: "Area", width: "minmax(0, 2fr)" },
  { key: "handled", label: "Handled" },
  { key: "noes", label: "Caught your noes" },
  { key: "yeses", label: "Knew your yeses" },
  { key: "standing", label: "Status" },
];

/** "6 of 7 noes", or a dash when there was nothing to compare. On a phone the table has no headings, so it says what it counts. */
const share = (part: number, whole: number, what: string) => (whole ? `${part} of ${whole} ${what}` : "–");
const said = (decision?: string) => (decision === "approved" ? "yes" : "no");

function areaCell(area: ReadinessArea, key: string) {
  const [label, tone] = STANDING[area.standing];
  // What is missing is said in words, not only in a colour or on hover.
  if (key === "area") return <>{area.area}{area.needs && <><br /><small>{area.needs}</small></>}</>;
  if (key === "handled") return `${area.handled} decisions`;
  if (key === "noes") return share(area.noes_caught, area.noes, "noes");
  if (key === "yeses") return share(area.yeses_known, area.yeses, "yeses");
  return <Status label={label} tone={tone} />;
}

function Practice({ item, onChanged }: { item: PracticeQuestion; onChanged: () => Promise<void> }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const run = async (work: () => Promise<unknown>) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await work();
      await onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  const path = `/web/api/readiness/questions/${item.id}`;
  const answer = (yes: boolean) => void run(() => post(path, { yes, reason }));
  if (item.answer) {
    const matched = item.answer === item.guess;
    return (
      <ListRow
        title={item.question}
        meta={[item.area, `You said ${said(item.answer)}`, `North guessed ${said(item.guess)}`]}
        description={item.why}
        status={<Status label={matched ? "Matched" : "Missed"} tone={matched ? "good" : "warn"} />}
        actions={<Button size="sm" busy={busy} onClick={() => void run(() => del(path))}>Take back</Button>}
      >
        {error && <Notice tone="error">{error}</Notice>}
      </ListRow>
    );
  }
  return (
    <ListRow title={item.question} meta={[item.area]}>
      <Field label="Why (optional)" hint="The reason teaches north more than the yes or no.">
        <input value={reason} maxLength={500} onChange={(event) => setReason(event.target.value)} />
      </Field>
      <ActionBar align="start">
        <Button size="sm" busy={busy} onClick={() => answer(true)}>Yes</Button>
        <Button size="sm" busy={busy} onClick={() => answer(false)}>No</Button>
      </ActionBar>
      {error && <Notice tone="error">{error}</Notice>}
    </ListRow>
  );
}

/** How well north knows you, under the approval mode. It changes nothing north may do. */
export function ReadinessMeter() {
  const resource = useResource<ReadinessData | null>("/web/api/readiness");
  const [error, setError] = useState("");
  const data = resource.data;
  const checking = Boolean(data?.checking);
  // Asked again only while a check runs: the scores change with your answers, not by the second.
  const reload = useRef(resource.reload);
  reload.current = resource.reload;
  useEffect(() => {
    if (!checking) return;
    const timer = window.setInterval(() => void reload.current(), 2000);
    return () => window.clearInterval(timer);
  }, [checking]);
  const check = async () => {
    setError("");
    try {
      resource.setData(await post<ReadinessData>("/web/api/readiness/check", {}));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };
  if (resource.loading && !data) return <Loading />;
  if (resource.error) return <Notice tone="error">Could not read how well north knows you: {resource.error}</Notice>;
  if (!data) return null;
  const progress = data.total ? `Checking ${data.done} of ${data.total}…` : "Checking…";
  return (
    <section>
      <SectionHeader
        title="How well north knows you"
        level={3}
        label={data.checked_at ? `Last checked ${timeAgo(data.checked_at)}` : "Not checked yet"}
        description="In ask and safe mode, north guesses your answer before you give it, and compares the two. Use it to decide when to turn on autonomous mode. It changes nothing by itself, and autonomous mode still asks before a send you never spoke about."
        actions={<Button size="sm" busy={checking} busyLabel={progress} onClick={() => void check()}>Check now</Button>}
      />
      {(error || data.error) && <Notice tone="error">{error || data.error}</Notice>}
      {data.model_changed && !checking && (
        <Notice tone="warning">The model that answers approvals changed, so the old guesses do not count. Check again.</Notice>
      )}
      <EntityTable
        label="How well north knows you, by area of work"
        columns={COLUMNS}
        rows={data.areas}
        rowKey={(area) => area.area}
        cell={areaCell}
        empty="Nothing to compare yet. Answer a few approval cards first."
      />
      {data.questions.length > 0 && (
        <>
          <SectionHeader title="Practice questions" level={3} />
          <Note>
            North has already made its guess, and shows it after you answer. Your answers teach north what you
            like. They do not change the scores, and they approve nothing.
          </Note>
          {data.questions.map((item) => <Practice key={item.id} item={item} onChanged={resource.reload} />)}
        </>
      )}
      <Note>
        Check now compares up to 40 of your past decisions and writes 5 questions. It uses about 50 model
        calls the first time, and fewer after that. In ask and safe mode, each new card uses one.
      </Note>
    </section>
  );
}
