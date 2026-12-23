import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { ReadinessMeter, type ReadinessData } from "./readiness";

let served: ReadinessData | null = null;
vi.mock("./hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("./hooks")>(),
  useResource: () => ({ data: served, loading: false, error: "", reload: async () => {}, setData: () => {} }),
}));

const empty: ReadinessData = {
  areas: [], checked_at: "", model_changed: false, questions: [], checking: false, done: 0, total: 0, error: "",
};
const area = {
  area: "outreach", handled: 40, compared: 35, noes: 7, noes_caught: 6, yeses: 28, yeses_known: 26,
  standing: "ready" as const, needs: "",
};
const show = (data: Partial<ReadinessData>) => {
  served = { ...empty, ...data };
  return renderToStaticMarkup(createElement(ReadinessMeter));
};

describe("how well north knows you", () => {
  it("shows each area with what was handled, what was caught, and where it stands", () => {
    const html = show({ areas: [area, { ...area, area: "north", standing: "too few", needs: "Needs 12 more decisions." }] });
    expect(html).toContain("outreach");
    expect(html).toContain("6 of 7");
    expect(html).toContain("26 of 28");
    expect(html).toContain('kit-tone-good">Ready</span>');
    expect(html).toContain("Needs 12 more decisions.");
  });

  it("says that it decides nothing, and what a check costs", () => {
    const html = show({});
    expect(html).toContain("It changes nothing by itself");
    expect(html).toContain("model calls");
    expect(html).toContain("Not checked yet");
  });

  it("shows no guess before you answer a practice question, and both answers after", () => {
    const question = { id: 1, area: "outreach", question: "Would you let north do this?" };
    expect(show({ questions: [{ ...question, answer: "" }] })).not.toContain("North guessed");
    const answered = show({ questions: [{ ...question, answer: "rejected", guess: "approved", why: "you like short ones" }] });
    expect(answered).toContain("You said no");
    expect(answered).toContain("North guessed yes");
    expect(answered).toContain("Missed");
    expect(answered).toContain("Take back");
  });

  it("shows how far a running check is, and that a new model starts the score again", () => {
    expect(show({ checking: true, done: 3, total: 40 })).toContain("Checking 3 of 40");
    expect(show({ model_changed: true })).toContain("Check again");
  });
});
