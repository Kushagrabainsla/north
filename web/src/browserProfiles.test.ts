import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { BrowserProfiles, browserProfilesSummary, newBrowserProfile, profileTestLabel } from "./browserProfiles";
import { setupNeedsAttention } from "./pages/Setup";
import { SettingsPage } from "./pages/Settings";
import { DialogProvider } from "./dialog";

vi.mock("./hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("./hooks")>(),
  useResource: (path: string) => ({
    data: path === "/web/api/browser/profiles" ? { profiles: [], tests: {} } : path === "/orchestrator/inference/catalog" ? []
      : path !== "/orchestrator/settings" ? null : {
      power: "cruise", autonomy: "safe",
      models: {
        default: { model: "", power: "cruise" },
        kinds: [
          { kind: "tasks", label: "Your tasks", description: "The work you ask north to do.", choice: null },
          { kind: "background", label: "Background", description: "Small jobs.", choice: { model: "", power: "eco" } },
        ],
      },
      autonomy_options: [{ value: "safe", description: "Review actions" }],
      timezone: "UTC", timezone_options: ["UTC"],
    },
    loading: false, error: "", reload: async () => {},
  }),
}));

describe("browser setup evidence", () => {
  it("uses separate stable IDs and visible managed browsers by default", () => {
    const a = newBrowserProfile(), b = newBrowserProfile();
    expect(a.id).not.toBe(b.id);
    expect(a.context).toBe("isolated");
    expect(a.headed).toBe(true);
    expect("connect" in a).toBe(false);
  });
  it("never calls a connection check a verified login", () => {
    expect(profileTestLabel({ status: "completed", data: { profile_verified: true } })).toContain("login not checked");
    expect(profileTestLabel({ status: "completed" })).toBe("Connection not verified");
    expect(profileTestLabel({ status: "running" })).toContain("Inbox");
    expect(profileTestLabel({ status: "failed", error: "Wrong profile" })).toBe("Wrong profile");
  });
  it("keeps onboarding optional and resumable", () => {
    expect(setupNeedsAttention("not_started")).toBe(true);
    expect(setupNeedsAttention("in_progress")).toBe(true);
    expect(setupNeedsAttention("skipped")).toBe(false);
    expect(setupNeedsAttention("completed")).toBe(false);
  });
});

describe("browser profile presentation", () => {
  it("puts preferences first, then connections, in onboarding order", () => {
    const markup = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DialogProvider, null, createElement(SettingsPage))));
    const titles = [...markup.matchAll(/<h2>(.*?)<\/h2>/g)].map(match => match[1]);
    expect(titles).toEqual(["Models", "Autonomy", "Time zone", "Connections"]);
    // Each connection is one row of the Connections panel. Its panel opens in a modal.
    const rows = [...markup.matchAll(/class="kit-row-open">.*?<b>(.*?)<\/b>/g)].map(match => match[1]);
    expect(rows).toEqual(["AI providers", "Coding agents", "Browser profiles", "Telegram", "MCP servers", "Secrets"]);
    expect(markup).toContain(">None yet</span>");
  });

  it("says how many profiles are on, for the row in Settings", () => {
    expect(browserProfilesSummary([{ enabled: true }, { enabled: true }, { enabled: false }])).toEqual({ label: "2 on", tone: "good" });
    expect(browserProfilesSummary([{ enabled: false }])).toEqual({ label: "All off", tone: "neutral" });
    expect(browserProfilesSummary([])).toEqual({ label: "None yet", tone: "neutral" });
    // No profile works with no engine: the warning that sat on the System page is on this row now.
    expect(browserProfilesSummary([{ enabled: true }], { state: "unavailable", detail: "install chrome-agent" }))
      .toEqual({ label: "Engine missing", tone: "bad" });
    expect(browserProfilesSummary([{ enabled: true }], { state: "available", detail: "" })).toEqual({ label: "1 on", tone: "good" });
  });

  it("uses the kit's secondary button and a helpful empty state", () => {
    const markup = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(BrowserProfiles)));
    // The panel's About toggle is a link-style button; the actions are the kit's secondary buttons.
    const buttons = [...markup.matchAll(/<button\b[^>]*>/g)].map(match => match[0]).filter(button => !button.includes("kit-button-link"));
    expect(buttons).toHaveLength(2);
    expect(buttons.every(button => button.includes("kit-button-secondary"))).toBe(true);
    expect(markup).not.toContain("Discovery reads names");
    expect(markup).toContain("No browser profiles yet.");
  });
});
