import { useEffect, useRef, useState } from "react";
import { del, post } from "./api";
import { useNavigate } from "react-router-dom";
import { PageHeader, Panel, timeAgo } from "./components";
import { useResource } from "./hooks";
import { ActionBar, Button, Field, ListRow, Loading, Note, Notice, Status, type Tone } from "./kit";

export const READINESS_PATH = "/settings/readiness";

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
  learning: ["Still learning", "warn"],
  "too few": ["Needs more answers", "neutral"],
  "rules only": ["No score", "neutral"],
};

const said = (decision?: string) => (decision === "approved" ? "yes" : "no");
const times = (count: number) => (count === 1 ? "once" : `${count} times`);

/** One area's result in plain sentences: what was tested, how your noes and yeses went, and what is missing. */
export function areaInWords(area: ReadinessArea): string[] {
  const decided = `You decided ${times(area.handled)}.`;
  if (area.standing === "rules only") {
    return [decided, "North never guesses here. A payment runs only when your rule or your own words allow it."];
  }
  if (!area.compared) return [decided, "North has not been tested on these yet. Press Check now."];
  const wrong = area.noes - area.noes_caught;
  const lines = [
    `${decided} North was tested on ${area.compared < area.handled ? `${area.compared} so far. Check again to test more` : "all of them"}.`,
  ];
  if (area.noes) {
    lines.push(`You said no ${times(area.noes)}. North ${wrong ? `would have wrongly said yes ${times(wrong)}` : "never wrongly said yes"}.`);
  }
  if (area.yeses) lines.push(`You said yes ${times(area.yeses)}. North guessed ${area.yeses_known === area.yeses ? "all" : area.yeses_known} of them.`);
  if (area.needs) lines.push(`Before this can be ready: ${area.needs}.`);
  return lines;
}

/** The whole result in one sentence. Payments never have a score, so they are not counted. */
export function verdict(data: ReadinessData): string {
  const scored = data.areas.filter((area) => area.standing !== "rules only");
  const ready = scored.filter((area) => area.standing === "ready").length;
  if (!scored.length) return "Nothing to test yet. Answer a few approval cards first.";
  if (!data.checked_at && !scored.some((area) => area.compared)) return "Not checked yet.";
  if (!ready) return "North does not know you well enough yet in any area.";
  return ready === scored.length ? "North knows you well in every area." : `North knows you well in ${ready} of ${scored.length} areas.`;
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
    const unsure = item.guess !== "approved" && item.guess !== "rejected";
    const matched = item.answer === item.guess;
    return (
      <ListRow
        title={item.question}
        meta={[item.area, `You said ${said(item.answer)}`, unsure ? "North was not sure" : `North guessed ${said(item.guess)}`]}
        description={item.why}
        status={<Status label={matched ? "Right" : unsure ? "Not sure" : "Wrong"} tone={matched ? "good" : unsure ? "neutral" : "warn"} />}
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

const startCheck = () => post<ReadinessData>("/web/api/readiness/check", {});

/** The meter's row in Settings, under the approval mode: one sentence, and the way to its page. */
export function ReadinessRow() {
  const { data } = useResource<ReadinessData | null>("/web/api/readiness");
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!data) return null;
  const check = async () => {
    setBusy(true);
    setError("");
    try {
      await startCheck();
      navigate(READINESS_PATH);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  };
  return (
    <ListRow
      title="How well north knows you"
      description={verdict(data)}
      meta={data.checked_at ? [`Last checked ${timeAgo(data.checked_at)}`] : undefined}
      actions={<>
        {data.checked_at && <Button size="sm" to={READINESS_PATH}>See results</Button>}
        <Button size="sm" busy={busy} onClick={() => void check()}>Check now</Button>
      </>}
    >
      {error && <Notice tone="error">{error}</Notice>}
    </ListRow>
  );
}

/** How well north knows you: the result of a check, in plain words. It changes nothing north may do. */
export function ReadinessPage() {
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
      resource.setData(await startCheck());
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };
  const progress = data?.total ? `Checking ${data.done} of ${data.total}…` : "Checking…";
  const header = (
    <PageHeader
      title="How well north knows you"
      subtitle="North guesses your answer to an approval card, then compares it with what you said."
      actions={<>
        <Button to="/settings">Back to settings</Button>
        <Button variant="primary" busy={checking} busyLabel={progress} disabled={!data} onClick={() => void check()}>Check now</Button>
      </>}
    />
  );
  if (!data) {
    return (
      <div className="page">
        {header}
        {resource.loading ? <Loading /> : <Notice tone="error">Could not read the results. {resource.error}</Notice>}
      </div>
    );
  }
  return (
    <div className="page">
      {header}
      {(error || data.error) && <Notice tone="error">{error || data.error}</Notice>}
      {data.model_changed && !checking && (
        <Notice tone="warning">You changed the model that answers approvals, so the old results do not count. Check again.</Notice>
      )}
      <Panel title={checking ? progress : verdict(data)} label={data.checked_at ? `Last checked ${timeAgo(data.checked_at)}` : undefined}>
        <Note>
          Stay in ask or safe mode until the areas you care about say Ready. This page changes nothing by itself. Even
          when an area is ready, autonomous mode still asks you before it sends something you never spoke about.
        </Note>
      </Panel>
      {data.areas.length > 0 && (
        <Panel title="Areas of your work">
          {data.areas.map((area) => {
            const [label, tone] = STANDING[area.standing];
            return (
              <ListRow
                key={area.area}
                title={area.area}
                status={<Status label={label} tone={tone} />}
              >
                {/* Under the row, not in it: a row cuts its text after two lines. */}
                {areaInWords(area).map((line) => <Note key={line}>{line}</Note>)}
              </ListRow>
            );
          })}
        </Panel>
      )}
      {data.questions.length > 0 && (
        <Panel title="Practice questions">
          <Note>
            Nothing here is real, and nothing will run. North has already made its guess and shows it after you answer.
            Your answers teach north what you like. They do not change the results above.
          </Note>
          {data.questions.map((item) => <Practice key={item.id} item={item} onChanged={resource.reload} />)}
        </Panel>
      )}
      <Panel title="What the words mean">
        <Note>
          Ready: tested on at least 30 decisions, with 5 or more yeses and 5 or more noes. North wrongly said yes at
          most once, and guessed at least 8 in 10 of your yeses.
        </Note>
        <Note>Still learning: tested on enough decisions, but it got too many wrong.</Note>
        <Note>Needs more answers: too few decisions to say.</Note>
        <Note>
          A check tests north on up to 40 of your past decisions and writes 5 questions. It uses about 6 model calls.
          Opening this page uses none.
        </Note>
      </Panel>
    </div>
  );
}
