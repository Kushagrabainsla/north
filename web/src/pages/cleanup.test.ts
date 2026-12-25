import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { ArtifactLibrary } from "./Artifacts";
import { Setup, SETUP_STEPS, YourFiles } from "./Setup";
import { DialogProvider } from "../dialog";

const DATA: Record<string, unknown> = {
  "/web/api/artifacts": [
    { id: "b", name: "2026-10-12.md", kind: "news", task: "t1", updated_at: 10, media_type: "text/markdown",
      owner: { kind: "flow", name: "daily-news-briefing", link: "/flows" } },
    { id: "c", name: "plan.md", kind: "notes", task: "t2", updated_at: 20, media_type: "text/markdown",
      owner: { kind: "session", name: "Trip planning", link: "/sessions/c1" } },
  ],
  "/web/api/bootstrap": { status: "not_started", candidates: ["/Users/me/Documents/resume.pdf"], completed: [], candidate_count: 1 },
};

vi.mock("../hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../hooks")>(),
  useResource: (path: string) => ({ data: DATA[path], loading: false, error: "", reload: async () => {} }),
}));

const render = (element: ReturnType<typeof createElement>) =>
  renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DialogProvider, null, element)));

describe("onboarding", () => {
  it("walks the connections and your files, with no separate permissions step", () => {
    expect(SETUP_STEPS).toEqual(["AI connection", "Coding agents", "Browser profiles", "Your files", "Finish"]);
  });

  it("keeps the page header when setup cannot be read, and says why in an error", () => {
    const markup = render(createElement(Setup));
    expect(markup).toContain("<h1>Set up North</h1>");
    expect(markup).toMatch(/kit-notice-error[^>]*><div>Setup unavailable<\/div>/);
  });

  it("explains what reading your files does and never starts on its own", () => {
    const markup = render(createElement(YourFiles));
    expect(markup).toContain("Nothing starts until you press the button.");
    expect(markup).toContain("goes to your AI provider");
    expect(markup).toContain("Read my files");
    expect(markup).toContain("resume.pdf");
  });
});

describe("artifacts", () => {
  it("lists every file with the flow, session or task that made it, each row opening the file's page", () => {
    const markup = render(createElement(ArtifactLibrary));
    expect(markup).toContain("<h1>Artifacts</h1><p>Everything North has made.</p>");
    expect(markup).toContain("Session · Trip planning");
    expect(markup).toContain("Flow · daily-news-briefing");
    expect(markup).toMatch(/<a class="kit-table-open" href="\/artifacts\/b"/);
    expect(markup).not.toContain(">t1<");
    // Show in Finder, ask North, and a red Delete, in each row's ⋯ menu.
    const menu = markup.slice(markup.indexOf('aria-label="Actions for 2026-10-12.md"'));
    expect(menu).toContain("Ask North to change this");
    expect(menu).toContain('class="kit-menu-item kit-menu-item-danger">Delete<');
  });
});
