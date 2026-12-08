import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { choiceText, choiceValue, CONNECTIONS, embeddingsWhere, ModelSelect, SettingsPage, valueChoice } from "./Settings";
import { DialogProvider } from "../dialog";

const settings = {
  power: "cruise",
  autonomy: "ask",
  autonomy_options: [{ value: "ask", description: "Ask first" }],
  models: {
    default: { model: "anthropic:claude-sonnet-5-5", power: "cruise" },
    kinds: [
      { kind: "tasks", label: "Your tasks", description: "The work you ask north to do.", choice: null },
      { kind: "background", label: "Background", description: "Small jobs.", choice: { model: "", power: "eco" } },
    ],
    embeddings: { model: "BAAI/bge-small-en-v1.5", provider: "local", local: true, state: "unavailable", detail: "403 Forbidden" },
  },
  timezone: "UTC",
  timezone_options: ["UTC"],
};
const catalog = [{ provider: "anthropic", models: ["claude-sonnet-5-5", "claude-haiku-5-5"] }];

const resources: Record<string, unknown> = {
  "/orchestrator/inference/catalog": catalog,
  "/orchestrator/settings": settings,
  "/web/api/system": { providers: [{ id: "anthropic", configured: true, state: "ready", env_key: "NORTH_ANTHROPIC_API_KEY" }] },
  "/web/api/browser/profiles": { profiles: [{ enabled: true }, { enabled: false }] },
  "/web/api/telegram": { configured: false, problem: "" },
  "/web/api/mcp": { servers: [{ name: "gmail", state: "running", tools: [] }] },
  "/web/api/secrets": { secrets: [], missing: [{ name: "openweather", used_by: ["get_forecast"] }] },
};

vi.mock("../hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../hooks")>(),
  useResource: (path: string) => ({ data: resources[path] ?? null, loading: false, error: "", reload: async () => {} }),
}));

const render = () =>
  renderToStaticMarkup(createElement(MemoryRouter, null, createElement(DialogProvider, null, createElement(SettingsPage))));

describe("a row's one list (#80)", () => {
  it("names Same as default, Auto with its power, and a provider's model as one value each", () => {
    expect(choiceValue(null)).toBe("same");
    expect(choiceValue({ model: "", power: "eco" })).toBe("auto:eco");
    expect(choiceValue({ model: "anthropic:claude-sonnet-5-5", power: "eco" })).toBe("model:anthropic:claude-sonnet-5-5");
  });

  it("reads a value back, keeping the row's power under a chosen model", () => {
    const row = { model: "", power: "sport" };
    expect(valueChoice("same", row)).toBeNull();
    expect(valueChoice("auto:eco", row)).toEqual({ model: "", power: "eco" });
    expect(valueChoice("model:openrouter:qwen/qwen3:free", row)).toEqual({ model: "openrouter:qwen/qwen3:free", power: "sport" });
  });

  it("names a chosen model without its provider, and Auto with its power", () => {
    expect(choiceText({ model: "anthropic:claude-sonnet-5-5", power: "cruise" })).toBe("claude-sonnet-5-5");
    expect(choiceText({ model: "openrouter:qwen/qwen3:free", power: "cruise" })).toBe("qwen/qwen3:free");
    expect(choiceText({ model: "", power: "eco" })).toBe("Auto · eco");
  });

  it("keeps a saved model the catalog no longer lists, rather than showing another", () => {
    const markup = renderToStaticMarkup(createElement(ModelSelect, {
      label: "Checks", choice: { model: "groq:gone-model", power: "cruise" }, catalog, busy: false, onChange: () => {},
    }));
    expect(markup).toContain('<optgroup label="Not reachable now"><option value="model:groq:gone-model" selected="">');
  });
});

// The embedding model sat on the System page, in a panel that repeated Settings.
describe("the Embeddings row in Models", () => {
  it("names the model, where it runs, and why it does not work", () => {
    const markup = render();
    expect(markup).toContain("<b>Embeddings</b>");
    expect(markup).toContain("BAAI/bge-small-en-v1.5");
    expect(markup).toContain("On-device. No data leaves this Mac.");
    expect(markup).toContain("Not working: 403 Forbidden.");
  });

  it("says where a model from a provider runs", () => {
    const row = { model: "text-embedding-3-small", provider: "openai", local: false, state: "ready", detail: "" };
    expect(embeddingsWhere(row)).toBe("From openai.");
    expect(embeddingsWhere({ ...row, provider: "" })).toBe("Not configured.");
  });
});

// Five panels stood one under the other, each with its forms open. Settings was long before you added one thing.
describe("the Connections list", () => {
  it("has one row for each thing North connects to, MCP servers too, and each row opens", () => {
    const markup = render();
    for (const connection of CONNECTIONS) {
      expect(markup).toMatch(new RegExp(`<button type="button" class="kit-row-open">.*?<b>${connection.title}</b>`));
    }
    expect(CONNECTIONS.map((connection) => connection.key)).toEqual(["providers", "agents", "browsers", "telegram", "mcp", "secrets"]);
  });

  it("says where each connection stands on its row", () => {
    const markup = render();
    for (const status of ["1 ready", "1 on", "Optional", "1 running", "1 missing"]) expect(markup).toContain(`>${status}</span>`);
  });

  it("keeps each connection's forms in its modal, closed until you open the row", () => {
    const markup = render();
    for (const inside of ["Add a secret", "Bot token", "Add a server", "Check again", "capability-modal"]) expect(markup).not.toContain(inside);
  });
});

describe("the Models panel", () => {
  it("shows the Default row and each kind, each with one list", () => {
    const markup = render();
    for (const title of ["Default", "Your tasks", "Background"]) expect(markup).toContain(`<b>${title}</b>`);
    expect(markup.split('class="kit-row-side"><div class="kit-field"').length - 1).toBe(3);
  });

  it("offers Same as default on a kind's list only, naming what the default is", () => {
    const markup = render();
    expect(markup.match(/Same as default \(claude-sonnet-5-5\)/g)).toHaveLength(2);
    expect(markup).toContain('<option value="auto:eco" selected="">Auto · eco</option>');
    expect(markup).toContain('<optgroup label="anthropic">');
  });
});
