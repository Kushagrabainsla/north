import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { areaInWords, ReadinessPage, ReadinessRow, verdict, type ReadinessData } from "./readiness";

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
const show = (data: Partial<ReadinessData>, what: ComponentType = ReadinessPage) => {
  served = { ...empty, ...data };
  return renderToStaticMarkup(createElement(MemoryRouter, null, createElement(what)));
};

describe("the row in Settings", () => {
  it("is one sentence and the way to the page, with no scores", () => {
    const html = show({ areas: [area], checked_at: "2026-12-23T10:00:00+00:00" }, ReadinessRow);
    expect(html).toContain("North knows you well in every area.");
    expect(html).toContain("See results");
    expect(html).toContain("Check now");
    expect(html).not.toContain("outreach");
  });

  it("offers no results before the first check", () => {
    const html = show({ areas: [{ ...area, compared: 0, standing: "too few" }] }, ReadinessRow);
    expect(html).toContain("Not checked yet.");
    expect(html).not.toContain("See results");
  });
});

describe("how well north knows you", () => {
  it("says each area's result in plain sentences", () => {
    expect(areaInWords(area)).toEqual([
      "You decided 40 times. North was tested on 35 so far. Check again to test more.",
      "You said no 7 times. North would have wrongly said yes once.",
      "You said yes 28 times. North guessed 26 of them.",
    ]);
    expect(areaInWords({ ...area, noes_caught: 7, standing: "too few", needs: "2 more noes" }).slice(1)).toEqual([
      "You said no 7 times. North never wrongly said yes.",
      "You said yes 28 times. North guessed 26 of them.",
      "Before this can be ready: 2 more noes.",
    ]);
    expect(areaInWords({ ...area, standing: "rules only" })[1]).toContain("never guesses here");
  });

  it("sums up the areas in one sentence, payments left out", () => {
    const other = { ...area, area: "north", standing: "learning" as const };
    const pay = { ...area, area: "Payments", standing: "rules only" as const };
    expect(verdict({ ...empty, areas: [area, other, pay] })).toBe("North knows you well in 1 of 2 areas.");
    expect(verdict({ ...empty, areas: [other, pay] })).toBe("North does not know you well enough yet in any area.");
    expect(verdict({ ...empty, areas: [pay] })).toContain("Nothing to test yet");
  });

  it("shows each area, says that it changes nothing, and what a check costs", () => {
    const html = show({ areas: [area] });
    expect(html).toContain("outreach");
    expect(html).toContain('kit-tone-good">Ready</span>');
    expect(html).toContain("This page changes nothing by itself.");
    expect(html).toContain("about 6 model calls");
  });

  it("shows no guess before you answer a practice question, and both answers after", () => {
    const question = { id: 1, area: "outreach", question: "Would you let north do this?" };
    expect(show({ questions: [{ ...question, answer: "" }] })).not.toContain("North guessed yes");
    const answered = show({ questions: [{ ...question, answer: "rejected", guess: "approved", why: "you like short ones" }] });
    expect(answered).toContain("You said no");
    expect(answered).toContain("North guessed yes");
    expect(answered).toContain("Wrong");
    expect(answered).toContain("Take back");
    expect(show({ questions: [{ ...question, answer: "rejected", guess: "unsure", why: "" }] })).toContain("North was not sure");
  });

  it("shows how far a running check is, and that a new model starts the score again", () => {
    expect(show({ checking: true, done: 10, total: 40 })).toContain("Checking 10 of 40");
    expect(show({ model_changed: true })).toContain("Check again");
  });
});
