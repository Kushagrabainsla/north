// The privacy cover: one click or one shortcut puts north's logo over the whole window, so nothing on
// the dashboard shows or moves while you work.

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { coverShortcutLabel, isCoverShortcut, PrivacyCover } from "./privacyCover";

const cover = vi.hoisted(() => ({ covered: false }));
vi.mock("./privacyCover", async (importOriginal) => ({
  ...await importOriginal<typeof import("./privacyCover")>(),
  usePrivacyCover: () => ({ covered: cover.covered, cover: () => undefined, uncover: () => undefined }),
}));
vi.mock("./hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("./hooks")>(),
  useResource: () => ({ data: null, loading: true, error: "", reload: async () => {} }),
}));

const { Layout } = await import("./components");
const layout = () => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(Layout)));

describe("the privacy cover", () => {
  it("is put on and taken off by ⌘⇧. (Ctrl+Shift+. off a Mac), and by no other key", () => {
    const key = (code: string, mods: Partial<KeyboardEvent> = {}) =>
      ({ code, key: "", shiftKey: false, metaKey: false, ctrlKey: false, ...mods }) as KeyboardEvent;
    expect(isCoverShortcut(key("Period", { shiftKey: true, metaKey: true }))).toBe(true);
    expect(isCoverShortcut(key("Period", { shiftKey: true, ctrlKey: true }))).toBe(true);
    // Named, not coded: with Shift held, layouts call the full stop "." or ">".
    expect(isCoverShortcut(key("", { key: ".", shiftKey: true, metaKey: true }))).toBe(true);
    expect(isCoverShortcut(key("", { key: ">", shiftKey: true, metaKey: true }))).toBe(true);
    expect(isCoverShortcut(key("Period", { metaKey: true }))).toBe(false);
    expect(isCoverShortcut(key("KeyK", { key: "k", shiftKey: true, metaKey: true }))).toBe(false);
    expect(coverShortcutLabel("MacIntel")).toBe("⌘⇧.");
    expect(coverShortcutLabel("Win32")).toBe("Ctrl+Shift+.");
  });

  it("shows only north's logo, and a click shows north again", () => {
    const markup = renderToStaticMarkup(createElement(PrivacyCover, { onShow: () => undefined }));
    expect(markup).toContain('<button type="button" class="privacy-cover" aria-label="Show north">');
    expect(markup).toContain("north<span aria-hidden=\"true\">.</span>");
  });

  it("replaces the whole window: no sidebar, no page, no palette", () => {
    cover.covered = true;
    const covered = layout();
    expect(covered).toContain('class="privacy-cover"');
    expect(covered).not.toContain("sidebar");
    expect(covered).not.toContain("workspace");

    cover.covered = false;
    const open = layout();
    expect(open).toContain('aria-label="Hide north"');
    expect(open).not.toContain('class="privacy-cover"');
  });
});

// The sidebar's foot held a health dot and two lines ("North is operational", "All core checks passed")
// beside two icon buttons. Health is on Home and System; the foot now holds the two actions, named.
describe("the sidebar's foot", () => {
  it("holds the two actions, each with its name, and no health text", () => {
    const foot = layout().split('class="sidebar-footer"')[1].split("</aside>")[0];
    // Kit buttons, not a look of the sidebar's own.
    expect(foot.match(/class="kit-button kit-button-quiet kit-button-md kit-button-block"/g)).toHaveLength(2);
    expect(foot).toContain("<span>Hide north</span>");
    expect(foot).toContain("<span>Collapse sidebar</span>");
    expect(foot).not.toMatch(/operational|core checks|health/i);
  });
});
