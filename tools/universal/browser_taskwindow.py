"""Existing Chrome profiles through the audited, pinned TaskWindow bridge.

One TaskWindow daemon per profile, each on its own port with its own key; the
extension is loaded unpacked from a per-profile folder, so it never auto-updates
and its ID names that folder. Policy stays in BrowserTool and the approval layer:
this adapter only maps North's browser actions onto TaskWindow tools, proves the
profile, and refuses to replay a page action whose outcome is unknown.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx

from tools.models import ToolOutput
from tools.universal.browser_accounts import chrome_identity
from tools.universal.browser_deep import DEEP_JS
from tools.universal.browser_query import query_script
from utils.desktop import activate, frontmost_app
from utils.runtime_resources import resource_path
from utils.spans import span

if TYPE_CHECKING:
    from config.browser_profiles import BrowserProfile

logger = logging.getLogger(__name__)

PINNED_VERSION = "0.2.13"
_INSTALL_TIMEOUT_SECONDS = 180
_CONNECT_GRACE_SECONDS = 35  # the extension's reconnect backoff tops out at 30s
_LAUNCH_WAIT_SECONDS = 30
# A click waits this long for its element to be drawn, uncovered and still, looking again each pause.
_CLICKABLE_SECONDS = 3
_CLICKABLE_PAUSE = 0.1
# After a check's click, how long the page may take to show the new state.
_CHECKED_SECONDS = 1
# Actions that act on the page, each reporting what it changed (`TaskWindowBrowser._effect`), and how long
# north looks for a change before it says there was none. A check reads its own box back instead.
_EFFECT_ACTIONS = frozenset({"click", "dblclick", "press", "type", "fill", "select"})
_EFFECT_SECONDS = 1
_NO_EFFECT = (
    "no visible change: the page looks the same as before this action. Do not repeat it: inspect the page "
    "or try another way."
)
# An extension reload restarts its worker, which reconnects to the daemon within a few seconds.
_RELOAD_WAIT_TENTHS = 150
_TASK_GROUP = "North"  # TaskWindow allows one or two words
_READ_ATTEMPTS = 3
# A page that is loading or switching sites detaches Chrome's debugger for a
# moment; TaskWindow reattaches on the next call.
_NAVIGATION_RACES = (
    "Debugger is not attached",
    "Detached while handling command",
    "Inspected target navigated or closed",
    "Execution context was destroyed",
    "Cannot find context with specified id",
)
# Upstream hands the daemon key to any request claiming the Web Store origin; a
# local program can forge that header. North pairs only with one-time codes.
_STORE_PAIRING = (
    "      if (req.headers.origin === STORE_ORIGIN) sendJson(res, 200, { token: config.token });\n"
    '      else sendJson(res, 403, { error: "a pairing code is required" });\n'
)
_CODE_ONLY_PAIRING = '      sendJson(res, 403, { error: "a pairing code is required" });\n'
# Public half of a key added to every profile's copy of the manifest, so all of
# North's copies share one extension ID. Chrome lets only one extension ID debug
# at a time; copies with different IDs would lock each other out. The private
# half was discarded: unpacked extensions are never signed.
_EXTENSION_KEY = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwDir6+3ZJNjM0wqJzix8F4zgllW0Kt44VnbQ+95QdiMBuMQdpGpl"
    "niRH1QZBW79Cyp8RzgjilKYcKUr8Dn+zzLVo1pSBikaptyyBg0Nyw3cZjgoZ5lDLl3OkvC6K76yK2go3i3TUoST0d/kW1lGZ"
    "0PWPHOPg0+HnfZekT3m6f3KpcZcEyl66qlhWByWS9ELRZPxYzQQGhsmShTOYxDDDTGcAiCoVRUos8fze2qYkRRBvDysX5nr3"
    "ErYNyoUbVYh71A7MWDPM6v9z7Y3Rs6kpAfC4o8c9SCwDKaVDQTc71z1ca4fnr1cASj3x+XgAMwzYSr3ewdK2mBg6n60kzBEM"
    "pwIDAQAB"
)
# Data directory suffix -> (app name, bundle ID) on macOS.
_BROWSER_APPS = {
    "Google/Chrome": ("Google Chrome", "com.google.Chrome"),
    "Chromium": ("Chromium", "org.chromium.Chromium"),
    "BraveSoftware/Brave-Browser": ("Brave Browser", "com.brave.Browser"),
}
_FRONT_GRACE_SECONDS = 1.0
# A batch read: pages read at the same time, and the text each page may give. Three tabs at once is
# fast and still looks like a person to a site such as LinkedIn; the text shares one tool result.
PARALLEL_READS = 3
_BATCH_TEXT_CHARS = 36_000
_MIN_PAGE_CHARS = 2_000


def page_chars(pages: int) -> int:
    """The text each page of a batch read of *pages* may give, so all of them fit one tool result."""
    return max(_MIN_PAGE_CHARS, _BATCH_TEXT_CHARS // max(pages, 1))


_ENTER_KEYS = frozenset({"enter", "return"})
# The extension's marker for a script that may only read (resources/taskwindow/extension/tools/evaluate.js),
# and what V8 says when it stops such a script before a side effect.
READ_ONLY_MARKER = "#north:read-only\n"
_SIDE_EFFECT = "Possible side-effect in debug-evaluate"
# What V8 says when it stops a read-only script that ran past the extension's time limit (10 s).
_TERMINATED = "Execution was terminated"

# The page view's own inspect param: show what an action brought up (the open dialog, else the main
# content first), not the page from its top. The model never sends it.
FOCUS_PARAM = "_focus"

_PAGE_CHANGING = frozenset(
    {"goto", "navigate", "click", "dblclick", "fill", "type", "press", "select", "check", "uncheck", "eval", "upload"}
)

# Role and accessible name, read the same way by inspect and by a click's check
# that the element is still the one inspect showed.
_ELEMENT_JS = (
    DEEP_JS
    + """
const ROLES = {A: "link", BUTTON: "button", SELECT: "combobox", TEXTAREA: "textbox", FORM: "form",
  IMG: "img", NAV: "navigation", MAIN: "main", TABLE: "table", UL: "list", OL: "list", LI: "listitem",
  LABEL: "label", DIALOG: "dialog", H1: "heading", H2: "heading", H3: "heading", H4: "heading"};
const INPUTS = {checkbox: "checkbox", radio: "radio", submit: "button", button: "button", image: "button",
  file: "button", search: "searchbox", range: "slider"};
const roleOf = el => el.getAttribute("role")
  || (el.tagName === "INPUT" ? INPUTS[el.type] || "textbox" : ROLES[el.tagName]);
const nameOf = el => (el.getAttribute("aria-label") || (el.labels && el.labels[0] && el.labels[0].innerText)
  || (["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) ? el.placeholder || el.name || "" : el.innerText)
  || el.getAttribute("title") || el.getAttribute("alt") || "").trim().replace(/\\s+/g, " ").slice(0, 200);
// Roles whose text name is the start of all the text they hold, not a label. Such a name is shown only
// when the page gave one (aria-label): inspect lists the text under them, so the copy was 200 wasted chars.
const SUMMARIES = new Set(["main", "navigation", "banner", "contentinfo", "complementary", "region", "search",
  "form", "dialog", "alertdialog", "list", "table", "grid", "group", "toolbar", "menu", "menubar", "tablist",
  "listbox", "tree"]);
const labelOf = el => {
  const role = roleOf(el);
  return SUMMARIES.has(role) ? (el.getAttribute("aria-label") || "").trim().slice(0, 200) : nameOf(el);
};
"""
)

# Reads the page into North's snapshot lines (uid=... role "name"), tagging each
# element so later calls can find it. Existing tags are kept, so a uid an agent
# or approval card saw keeps naming the same element. Plain text is uid=-. It walks the page as it is
# shown: into open shadow roots and through slots, so a dialog in a shadow root is listed too.
# Text that only repeats the name of the control it is in is left out: the name already holds it.
#
# With focus (the page view after an action), the open dialog is all there is to see; else the main
# content comes first and the rest of the page fills what the limit leaves. The page view read the page
# from the top: on LinkedIn its 60 lines were skip links and the nav bar, the same after every click,
# and never the dialog the click opened, so the model read the dialog in a second call (2026-12-08).
_SNAPSHOT_SCRIPT = (
    _ELEMENT_JS
    + """
const limit = %(limit)d, focus = %(focus)s;
const shown = el => getComputedStyle(el).visibility !== "hidden" && el.getClientRects().length > 0;
let next = Number(document.documentElement.dataset.northNext || 0);
const lines = [];
const walk = (el, depth, owner, skip) => {
  if (lines.length >= limit || el === skip || ["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"].includes(el.tagName)) return;
  // A hidden element is not listed, but its children still are: wrappers with
  // display: contents or visibility: hidden can hold visible content.
  if (el.type === "hidden" || getComputedStyle(el).display === "none") return;
  const role = shown(el) && roleOf(el);
  const interactive = shown(el) && (role || el.isContentEditable || el.hasAttribute("onclick") || el.tabIndex >= 0);
  if (interactive) {
    if (!el.dataset.northUid) el.dataset.northUid = "n" + (++next);
    const name = labelOf(el);
    owner = SUMMARIES.has(role) ? "" : name;
    lines.push("  ".repeat(depth) + "uid=" + el.dataset.northUid + " " + (role || el.tagName.toLowerCase())
      + " " + JSON.stringify(name));
  } else if (!flatChildren(el).length && shown(el) && el.innerText && el.innerText.trim()) {
    const words = el.innerText.trim().replace(/\\s+/g, " ").slice(0, 200);
    if (!owner.includes(words)) lines.push("  ".repeat(depth) + "uid=- text " + JSON.stringify(words));
  }
  for (const child of flatChildren(el)) walk(child, depth + (interactive ? 1 : 0), owner, skip);
};
const page = document.body || document.documentElement;
// A region with display: contents has no box of its own, but its content is shown (MDN's <main>).
const drawn = el => getComputedStyle(el).display === "contents"
  ? getComputedStyle(el).visibility !== "hidden" : shown(el);
const DIALOGS = "dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]";
const dialogs = focus ? deepAll(DIALOGS).filter(drawn) : [];
const main = focus ? deepAll("main, [role=main]").find(drawn) : null;
let scope = "page";
if (dialogs.length) {
  scope = "dialog";
  walk(dialogs[dialogs.length - 1], 0, "", null);  // the last one opened is on top
} else if (main) {
  scope = "main";
  walk(main, 0, "", null);
  walk(page, 0, "", main);
} else walk(page, 0, "", null);
document.documentElement.dataset.northNext = String(next);
JSON.stringify({snapshot: lines.join("\\n"), url: location.href, title: document.title, scope})
"""
)

# Where an element is on screen, after scrolling it into view, and what it is,
# so a click lands on the element the approval described or not at all.
# A control's own label counts as the control, as a browser and Playwright count it: a click on the label
# goes to the control. Sites hide a checkbox under its styled label (LinkedIn's "Filter by People"), and
# 20 clicks on it ended "another element covers this one" in one run (2026-12-08). When the control itself
# cannot be hit at all, north clicks its label.
_LOCATE_SCRIPT = (
    _ELEMENT_JS
    + """
const el = deepQuery(%(selector)s);
let out = {found: false};
if (el && el.isConnected) {
  const labels = [...(el.labels || [])].filter(label => label.getClientRects().length);
  const spotOf = target => {
    target.scrollIntoView({block: "center", inline: "center"});
    const r = target.getBoundingClientRect();
    const x = Math.round(r.left + r.width / 2), y = Math.round(r.top + r.height / 2);
    const hit = deepFromPoint(x, y);
    const reachable = !!hit && (hit === el || flatContains(el, hit) || flatContains(hit, el)
      || labels.some(label => flatContains(label, hit)));
    return {x, y, reachable};
  };
  let spot = spotOf(el);
  if (!spot.reachable && labels.length) spot = spotOf(labels[0]);
  out = {found: true, ...spot, role: roleOf(el) || el.tagName.toLowerCase(), name: JSON.stringify(labelOf(el))};
}
JSON.stringify(out)
"""
)

# What an action can change on the page, read before and after it: where the page is, its open dialog, what has
# focus, and the size of the shown tree and text, open shadow roots included. Cheap, and changes nothing.
_STATE_SCRIPT = (
    DEEP_JS
    + """
const shown = el => getComputedStyle(el).visibility !== "hidden" && el.getClientRects().length > 0;
const dialogs = deepAll("dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]").filter(shown);
const last = dialogs[dialogs.length - 1];
const active = deepActive();
JSON.stringify({url: location.href, title: document.title,
  dialog: last ? (last.getAttribute("aria-label") || (last.innerText || "").trim().slice(0, 80)) : "",
  focus: active && active !== document.body ? active.tagName + ":" + (active.getAttribute("aria-label") || "") : "",
  nodes: deepAll().length, text: deepText().length})
"""
)


def _effect_of(before: dict, after: dict) -> str:
    """What changed between two page states, in words; "" when nothing did (or *after* could not be read)."""
    if not after:
        return ""
    if after.get("url") != before.get("url"):
        return f"the page moved to {after.get('url')}"
    if after.get("dialog") != before.get("dialog"):
        return f"a dialog opened: {after['dialog']}" if after.get("dialog") else "the dialog closed"
    if (after.get("nodes"), after.get("text"), after.get("title")) != (
        before.get("nodes"),
        before.get("text"),
        before.get("title"),
    ):
        return "the page changed"
    if after.get("focus") != before.get("focus"):
        return "only the focus moved"
    return ""


# The value a field holds now, after a fill or select; null when no element matches.
_VALUE_SCRIPT = (
    DEEP_JS
    + """
const el = deepQuery(%(selector)s);
JSON.stringify(el ? String(el.value ?? el.innerText ?? "") : null)
"""
)

# Whether a checkbox, radio or switch is checked now: true, false, or null when nothing matches.
_CHECKED_SCRIPT = (
    DEEP_JS
    + """
const el = deepQuery(%(selector)s);
JSON.stringify(!el ? null : typeof el.checked === "boolean" && el.tagName === "INPUT" ? el.checked
  : el.getAttribute("aria-checked") === "true")
"""
)

# Finds the element a vanished uid named, by the role and name inspect showed for it, and gives it that
# uid again: only when exactly one shown element has both. A page that redrew drops north's tags, so a uid
# from the last page view named nothing, and the click failed "not found" (4 times in 3 runs, 2026-11-22).
_RELOCATE_SCRIPT = (
    _ELEMENT_JS
    + """
const uid = %(uid)s, role = %(role)s, name = %(name)s;
let out = "present";
if (!deepQuery('[data-north-uid="' + uid + '"]')) {
  const shown = el => getComputedStyle(el).visibility !== "hidden" && el.getClientRects().length > 0;
  const hits = [];
  for (const el of deepAll()) {
    if ((roleOf(el) || el.tagName.toLowerCase()) !== role || !shown(el)) continue;
    if (JSON.stringify(labelOf(el)) === name) hits.push(el);
    if (hits.length > 1) break;
  }
  if (hits.length === 1) { hits[0].dataset.northUid = uid; out = "found"; }
  else out = hits.length ? "several" : "none";
}
JSON.stringify(out)
"""
)

_TABLES_SCRIPT = (
    DEEP_JS
    + """
const limit = %(limit)d, query = %(query)s.toLowerCase(), records = [];
for (const table of deepAll("table")) {
  const headers = [...table.querySelectorAll("tr th")].map(c => c.innerText.trim().slice(0, 200));
  for (const row of table.querySelectorAll("tr")) {
    const cells = [...row.querySelectorAll("td")];
    if (!cells.length || (query && !row.innerText.toLowerCase().includes(query))) continue;
    records.push(Object.fromEntries(cells.map((c, i) =>
      [headers[i] || "column_" + (i + 1), c.innerText.trim().slice(0, 200)])));
    if (records.length >= limit) break;
  }
  if (records.length >= limit) break;
}
JSON.stringify(records)
"""
)

_ASSERT_SCRIPT = (
    DEEP_JS
    + """
const kind = %(kind)s, condition = %(condition)s, expected = %(expected)s, selector = %(selector)s;
const el = selector ? deepQuery(selector) : null;
let actual;
if (kind === "url") actual = location.href;
else if (kind === "exists") actual = el !== null;
else if (kind === "state") actual = !!el && ({checked: el.checked === true, unchecked: el.checked === false,
  selected: el.selected === true, enabled: !el.disabled, disabled: !!el.disabled,
  visible: el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden"})[condition] === true;
else if (el) actual = kind === "value" ? el.value : el.innerText;
else actual = deepText();
const held = ["state", "exists"].includes(kind) ? actual === true
  : condition === "equals" ? String(actual) === expected
  : condition === "matches" ? new RegExp(expected).test(String(actual)) : String(actual).includes(expected);
JSON.stringify(held)
"""
)

_WAIT_SCRIPT = (
    DEEP_JS
    + """
const condition = %(condition)s, pattern = %(pattern)s;
JSON.stringify(condition === "selector" ? !!deepQuery(pattern)
  : condition === "url" ? location.href.includes(pattern)
  : condition === "text" ? deepText().includes(pattern)
  : condition === "loaded" ? location.href !== "about:blank" && document.readyState === "complete"
  : document.readyState === "complete")
"""
)


_LOADED_SCRIPT = 'JSON.stringify(location.href !== "about:blank" && document.readyState === "complete")'

# What a page says about signing in, read after each page opens: whether it asks to sign in (a password
# field, or a sign-in path), and which of the profile's own names (its Google account) it shows.
_PAGE_STATE_SCRIPT = (
    DEEP_JS
    + """
const names = %(names)s;
const text = (document.body && document.body.innerText) || "";
const asks = !!deepQuery('input[type="password"]')
  || /(^|\\/)(login|log-in|signin|sign-in|sign_in|auth|session)(\\/|$)/i.test(location.pathname);
JSON.stringify({url: location.href, title: document.title, signin_page: asks,
  account: names.find(name => name && text.includes(name)) || ""})
"""
)


class BridgeInputError(ValueError):
    """The call was refused before anything reached the page."""


class _ToolError(RuntimeError):
    """TaskWindow reported that a tool failed. ``uncertain`` when it may still have acted."""

    def __init__(self, message: str, *, uncertain: bool) -> None:
        super().__init__(message)
        self.uncertain = uncertain


def extension_id_for_key(key: str) -> str:
    """Chrome's extension ID for a manifest key: SHA-256 of the key, as letters a-p."""
    digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(char, 16)) for char in digest)


NORTH_EXTENSION_ID = extension_id_for_key(_EXTENSION_KEY)


def profiles_loading(data_directory: Path, extension_id: str) -> dict[str, str]:
    """Profile directory -> folder, for each profile whose Chrome records *extension_id*."""
    found = {}
    for preferences in data_directory.glob("*/Secure Preferences"):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            settings = json.loads(preferences.read_text(encoding="utf-8")).get("extensions", {}).get("settings", {})
            entry = settings.get(extension_id) if isinstance(settings, dict) else None
            if isinstance(entry, dict) and entry.get("location") and entry.get("path"):
                found[preferences.parent.name] = str(Path(entry["path"]).resolve())
    return found


def _tab_ids(listing: str) -> set[int]:
    """The tab ids in a `tabs_list` text: each tab is a line that starts with its id and a dot."""
    return {int(head) for row in listing.splitlines() if (head := row.split(".", 1)[0].strip()).isdigit()}


def _selector(params: dict[str, Any]) -> str:
    if params.get("uid"):
        uid = str(params["uid"])
        if not uid.removeprefix("n").isdigit():
            raise BridgeInputError("Unknown uid. Inspect the page again and use a uid it lists.")
        return f'[data-north-uid="{uid}"]'
    if params.get("selector"):
        return str(params["selector"])
    raise BridgeInputError(f"Action '{params.get('action')}' requires 'uid' or 'selector'.")


class TaskWindowBrowser:
    """Existing-profile adapter: same interface BrowserTool used for the old CDP bridge."""

    def __init__(self, north_home: Path) -> None:
        self._north_home = north_home
        self._daemons: dict[str, subprocess.Popen] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # One tab created at a time per profile: the first one can create North's window, and two at once
        # could each create one.
        self._creating: dict[str, asyncio.Lock] = {}
        self._install_lock = asyncio.Lock()
        # uid -> (role, name) last shown per task, to refuse clicks on a changed element.
        self._seen: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}
        # Profiles whose loaded extension north has seen match the audited copy since it started.
        self._extension_current: set[str] = set()

    # Pinned runtime ------------------------------------------------------

    async def _runtime(self) -> Path:
        bundle = resource_path("taskwindow")
        lock = await asyncio.to_thread((bundle / "package-lock.json").read_bytes)
        root = self._north_home / "runtime" / "taskwindow" / hashlib.sha256(lock).hexdigest()[:16]
        entry = root / "node_modules" / "taskwindow" / "src" / "index.js"
        async with self._install_lock:
            if not (root / "installed").is_file():
                npm = shutil.which("npm")
                if not npm:
                    raise RuntimeError("Existing browser profiles need Node 20+ and npm.")
                await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
                for name in ("package.json", "package-lock.json"):
                    await asyncio.to_thread(shutil.copyfile, bundle / name, root / name)
                await self._npm_ci(root, npm)
                await asyncio.to_thread(_apply_code_only_pairing, entry)
                await asyncio.to_thread((root / "installed").write_text, PINNED_VERSION, encoding="utf-8")
        source = await asyncio.to_thread(entry.read_text, encoding="utf-8")
        if _STORE_PAIRING in source or _CODE_ONLY_PAIRING not in source:
            raise RuntimeError("The TaskWindow daemon differs from the audited copy. Refusing to start it.")
        return entry

    @staticmethod
    async def _npm_ci(root: Path, npm: str) -> None:
        process = await asyncio.create_subprocess_exec(
            npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund", cwd=root,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        try:
            await asyncio.wait_for(process.wait(), _INSTALL_TIMEOUT_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise RuntimeError("Could not install the pinned TaskWindow daemon. Check npm/network and retry.")

    # Per-profile daemon --------------------------------------------------

    def state_dir(self, profile: BrowserProfile) -> Path:
        return self._north_home / "browser" / "taskwindow" / profile.id

    def extension_dir(self, profile: BrowserProfile) -> Path:
        return (self.state_dir(profile) / "extension").resolve()

    def _port(self, profile: BrowserProfile) -> int:
        path = self.state_dir(profile) / "port"
        with contextlib.suppress(OSError, ValueError):
            return int(path.read_text(encoding="utf-8"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(port), encoding="utf-8")
        return port

    def _token(self, profile: BrowserProfile) -> str:
        return (self.state_dir(profile) / "daemon" / "token").read_text(encoding="utf-8").strip()

    async def connected(self, profile: BrowserProfile) -> bool:
        """Whether *profile*'s bridge runs and its Chrome extension is connected now. Starts nothing."""
        try:
            port = int((self.state_dir(profile) / "port").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (await self._health(port)).get("extensionConnected") is True

    async def _health(self, port: int) -> dict:
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                response = await client.get(f"http://127.0.0.1:{port}/health")
                return response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return {}

    async def _ensure_daemon(self, profile: BrowserProfile) -> tuple[int, dict]:
        """Start this profile's daemon if it is not already answering with our key."""
        lock = self._locks.setdefault(profile.id, asyncio.Lock())
        async with lock:
            port = await asyncio.to_thread(self._port, profile)
            health = await self._health(port)
            if health.get("ok"):
                if health.get("version") != PINNED_VERSION or not await self._owns(profile, port):
                    raise RuntimeError(f"Port {port} answers, but not with {profile.name}'s pinned bridge.")
                return port, health
            entry = await self._runtime()
            node = shutil.which("node")
            if not node:
                raise RuntimeError("Existing browser profiles need Node 20+.")
            daemon_dir = self.state_dir(profile) / "daemon"
            await asyncio.to_thread(daemon_dir.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread((daemon_dir / "no-update-check").touch)
            log = await asyncio.to_thread((self.state_dir(profile) / "daemon.log").open, "ab")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "TASKWINDOW_PORT": str(port),
                "TASKWINDOW_DIR": str(daemon_dir),
                "TASKWINDOW_NO_UPDATE_CHECK": "1",
            }
            self._daemons[profile.id] = subprocess.Popen(  # noqa: S603 - pinned, audited entry point
                [node, str(entry), "serve"], env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL
            )
            log.close()
            for _ in range(50):
                health = await self._health(port)
                if health.get("ok"):
                    return port, health
                await asyncio.sleep(0.1)
            raise RuntimeError(f"{profile.name}'s browser bridge did not start. See {daemon_dir.parent}/daemon.log.")

    async def _owns(self, profile: BrowserProfile, port: int) -> bool:
        """Whether the daemon on *port* accepts this profile's key (an orphan from an earlier run).

        Asks for the tool list, never a pairing code: issuing a code would void
        the one waiting in the extension folder.
        """
        daemon = self._daemons.get(profile.id)
        if daemon is not None and daemon.poll() is None:
            return True
        with contextlib.suppress(OSError, httpx.HTTPError):
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                response = await client.post(
                    f"http://127.0.0.1:{port}/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={
                        "Authorization": f"Bearer {self._token(profile)}",
                        "Accept": "application/json, text/event-stream",
                    },
                )
                return response.status_code == 200
        return False

    # Setup and verification ---------------------------------------------

    async def setup(self, profile: BrowserProfile) -> dict:
        """Prepare this profile's extension folder with a fresh one-time pairing code."""
        port, _ = await self._ensure_daemon(profile)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/pair/request", headers={"Authorization": f"Bearer {self._token(profile)}"}
            )
            response.raise_for_status()
            code = response.json()["code"]
        folder = self.extension_dir(profile)
        await asyncio.to_thread(_write_extension, folder, {"code": code, "port": port})
        return {
            "folder": str(folder),
            "extension_id": NORTH_EXTENSION_ID,
            "steps": [
                f"Open Chrome with the {profile.name} profile and go to chrome://extensions.",
                "Turn on Developer mode, top right.",
                "If TaskWindow from the Chrome Web Store is installed in this profile, remove it.",
                "Click Load unpacked and choose the folder below. It pairs by itself within 10 minutes.",
            ],
        }

    async def verify(self, profile: BrowserProfile, *, wait: bool = True) -> dict:
        """Prove the extension answering this profile's daemon lives in this profile."""
        with span("bridge.verify"):
            return await self._verify(profile, wait=wait)

    async def _verify(self, profile: BrowserProfile, *, wait: bool) -> dict:
        port, health = await self._ensure_daemon(profile)
        if wait and not health.get("extensionConnected"):
            health = await self._await_connection(profile, port)
        if not health.get("extensionConnected"):
            raise BridgeInputError(
                f"{profile.name} is not connected. Open Browser profiles in North's dashboard and connect it."
            )
        if health.get("extensionId") != NORTH_EXTENSION_ID:
            raise BridgeInputError(f"{profile.name}'s bridge is paired with a different extension. Connect it again.")
        # The folder holds this daemon's one-time pairing code, so the profile
        # that loaded this folder, and only it, is the one this daemon drives.
        folder = str(self.extension_dir(profile))
        with span("bridge.profiles_loading"):
            loading = await asyncio.to_thread(profiles_loading, Path(profile.data_directory), NORTH_EXTENSION_ID)
        holders = sorted(directory for directory, path in loading.items() if path == folder)
        if holders != [profile.profile_directory]:
            raise BridgeInputError(
                f"North's folder for {profile.name} is loaded in {holders or 'no profile'}, "
                f"not only in {profile.profile_directory}. Load it in that profile only and connect again."
            )
        if profile.id not in self._extension_current:
            health = await self._bring_extension_up_to_date(profile, port, health)
        return {
            "profile_verified": True,
            "login_verified": False,
            "connection_id": hashlib.sha256(f"{port}:{folder}".encode()).hexdigest(),
            "extension_version": health.get("extensionVersion"),
        }

    async def _bring_extension_up_to_date(self, profile: BrowserProfile, port: int, health: dict) -> dict:
        """Make the extension Chrome runs for *profile* the audited copy north ships, then reload it.

        The copy was written once, when the profile was connected, so a fix to the extension never reached
        Chrome: on 2026-11-22 both profiles still ran without evaluate.js (84a8432, 2026-11-17), and a script
        with a top-level `return` failed 14 times. The daemon reloads the extension through its own
        /extension/reload route; the pairing lives in the extension's storage, so it stays paired. Checked
        once per profile per north start; a reload that fails is logged and the old copy keeps working.
        """
        folder = self.extension_dir(profile)
        with span("bridge.extension_check"):
            changed = await asyncio.to_thread(_refresh_extension_files, folder)
        if not changed:
            self._extension_current.add(profile.id)
            return health
        logger.info("Updated %s's browser extension files; reloading the extension", profile.name)
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                response = await client.post(
                    f"http://127.0.0.1:{port}/extension/reload",
                    headers={"Authorization": f"Bearer {self._token(profile)}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            logger.warning("Could not reload %s's browser extension; it runs its old code", profile.name)
            return health
        await asyncio.sleep(1)  # the old worker's connection still answers for a moment
        for _ in range(_RELOAD_WAIT_TENTHS):
            await asyncio.sleep(0.1)
            fresh = await self._health(port)
            if fresh.get("extensionConnected") and fresh.get("extensionId") == NORTH_EXTENSION_ID:
                self._extension_current.add(profile.id)
                return fresh
        raise BridgeInputError(f"{profile.name}'s browser extension did not come back after an update. Retry.")

    async def _await_connection(self, profile: BrowserProfile, port: int) -> dict:
        """Give a running profile time to reconnect, then open it in the background."""
        for _ in range(_CONNECT_GRACE_SECONDS):
            await asyncio.sleep(1)
            health = await self._health(port)
            if health.get("extensionConnected"):
                return health
        async with _front_kept(profile):
            await asyncio.to_thread(_open_profile_in_background, profile)
        for _ in range(_LAUNCH_WAIT_SECONDS):
            await asyncio.sleep(1)
            health = await self._health(port)
            if health.get("extensionConnected"):
                return health
        return health

    # Tool calls -----------------------------------------------------------

    async def _tool(self, profile: BrowserProfile, name: str, arguments: dict, timeout: float = 60) -> dict:
        with span(f"bridge.{name}"):
            return await self._tool_call(profile, name, arguments, timeout)

    async def _tool_call(self, profile: BrowserProfile, name: str, arguments: dict, timeout: float) -> dict:
        port = await asyncio.to_thread(self._port, profile)
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        try:
            async with httpx.AsyncClient(timeout=timeout + 10, trust_env=False) as client:
                response = await client.post(
                    f"http://127.0.0.1:{port}/mcp",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {self._token(profile)}",
                        "Accept": "application/json, text/event-stream",
                    },
                )
                response.raise_for_status()
                result = response.json()["result"]
        except (httpx.HTTPError, KeyError, ValueError, OSError) as exc:
            raise _ToolError(f"The browser bridge did not answer ({type(exc).__name__}).", uncertain=True) from exc
        if result.get("isError"):
            text = " ".join(block.get("text", "") for block in result.get("content", []))[:500]
            uncertain = any(word in text.lower() for word in ("timed out", "timeout", "disconnected"))
            raise _ToolError(text or f"{name} failed.", uncertain=uncertain)
        return result

    @staticmethod
    def _text(result: dict) -> str:
        return next((block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"), "")

    def _session(self, profile: BrowserProfile, task_id: str) -> str:
        """A secret per task, derived from the daemon key: a restarted North resumes the same tabs."""
        return hashlib.sha256(f"{self._token(profile)}:{task_id}".encode()).hexdigest()[:40]

    async def _script(self, profile: BrowserProfile, session: str, code: str) -> Any:
        """Run one of North's own page reads. Only these are retried: they change nothing."""
        for attempt in range(_READ_ATTEMPTS):
            try:
                result = await self._tool(profile, "javascript_execute", {"code": code, "sessionToken": session})
                return json.loads(self._text(result))
            except _ToolError as exc:
                if attempt == _READ_ATTEMPTS - 1 or not any(sign in str(exc) for sign in _NAVIGATION_RACES):
                    raise
                await asyncio.sleep(0.5)
        raise AssertionError("unreachable")

    async def read_only(self, profile: BrowserProfile, task_id: str, js: str) -> ToolOutput | None:
        """Run *js* so that it can only read the page: its result, or None when it is not proved a read.

        The extension runs it in V8's side-effect-free mode (`evaluateReadOnly`): a script that would
        click, write to the page, set a timer, wait on a promise or send a request is stopped before that
        step. So a script that ran only read, and one that was stopped changed nothing; north then asks
        about it as about any script. Only for a profile whose extension north has brought up to date
        this run: an older copy does not know the marker, and fails to compile the marked script.
        """
        if profile.id not in self._extension_current:
            return None
        session = self._session(profile, task_id)
        arguments = {"code": READ_ONLY_MARKER + js, "sessionToken": session}
        for attempt in range(_READ_ATTEMPTS):
            try:
                result = await self._tool(profile, "javascript_execute", arguments)
                break
            except _ToolError as exc:
                message = str(exc)
                if any(sign in message for sign in _NAVIGATION_RACES) and attempt < _READ_ATTEMPTS - 1:
                    # The page was still loading: a script that can only read is safe to run again.
                    await asyncio.sleep(0.5)
                    continue
                stopped = _SIDE_EFFECT in message or _TERMINATED in message
                if stopped or exc.uncertain or any(sign in message for sign in _NAVIGATION_RACES):
                    return None
                # It failed while reading (an element it looked for is not there); it changed nothing.
                return ToolOutput(success=False, data={"action": "eval", "read_only": True}, error=message)
        text = self._text(result)
        with contextlib.suppress(ValueError):
            return ToolOutput(success=True, data={"action": "eval", "read_only": True, "result": json.loads(text)})
        return ToolOutput(success=True, data={"action": "eval", "read_only": True, "result": text})

    async def call(self, profile: BrowserProfile, params: dict) -> ToolOutput:
        """Run one approved action. BrowserTool has already applied policy and the profile check."""
        task_id = str(params.get("task_id") or "")
        if not task_id:
            return ToolOutput(success=False, error="An existing-browser call requires a task_id.")
        action = str(params.get("action") or "")
        try:
            identity = await self.verify(profile)
            if action in {"preflight", "status"}:
                return ToolOutput(
                    success=True,
                    data={"action": action, **identity, "uncertain_action": self._in_flight(profile, task_id)},
                )
            if action == "close":
                await self._close(profile, task_id)
                return ToolOutput(success=True, data={"action": "close", "closed": True, **identity})
            changes_page = action in _PAGE_CHANGING or (action == "read" and bool(params.get("url")))
            if changes_page and self._in_flight(profile, task_id):
                raise BridgeInputError(
                    "An earlier browser action has an unknown outcome. "
                    "Inspect and ask the user to review; do not replay it."
                )
            if changes_page:
                self._mark(profile, task_id, action)
            try:
                data = await self._act(profile, task_id, action, params)
            except (BridgeInputError, _ToolError) as exc:
                if changes_page and not getattr(exc, "uncertain", False):
                    self._mark(profile, task_id, None)
                raise
            if changes_page:
                self._mark(profile, task_id, None)
            if data.get("held") is False:
                return ToolOutput(
                    success=False, data={"action": action, **identity, **data}, error="Browser assertion was not met."
                )
            return ToolOutput(success=True, data={"action": action, **identity, **data})
        except (BridgeInputError, _ToolError, RuntimeError, OSError, httpx.HTTPError) as exc:
            return ToolOutput(success=False, error=str(exc))

    async def relocate(self, profile: BrowserProfile, task_id: str, uid: str) -> str:
        """Give *uid* back to the element it named, when the page redrew and dropped it.

        "present" (nothing to do), "found" (one element had its role and name, and has the uid again),
        "several", "none", or "unknown" (north never showed this uid). Only "present" and "found" leave a
        uid that names an element; any other answer leaves the call to fail as before. The approval card
        looks at the page after this, so it describes the element the action then lands on.
        """
        seen = self._seen.get((profile.id, task_id), {}).get(uid)
        if seen is None or not uid.removeprefix("n").isdigit():
            return "unknown"
        code = _RELOCATE_SCRIPT % {"uid": json.dumps(uid), "role": json.dumps(seen[0]), "name": json.dumps(seen[1])}
        with span("bridge.relocate"):
            return str(await self._script(profile, self._session(profile, task_id), code))

    async def _act(self, profile: BrowserProfile, task_id: str, action: str, params: dict) -> dict:
        """Run *action*; one that acts on the page also reports what it changed there (`effect`)."""
        if action not in _EFFECT_ACTIONS:
            return await self._act_once(profile, task_id, action, params)
        session = self._session(profile, task_id)
        before = await self._page_state(profile, session)
        data = await self._act_once(profile, task_id, action, params)
        data["effect"] = await self._effect(profile, session, before)
        if action in {"fill", "select"}:
            data["value_now"] = await self._value_now(profile, session, params)
        return data

    async def _page_state(self, profile: BrowserProfile, session: str) -> dict:
        """What an action can change on the page, cheaply: url, title, open dialog, focus, size of tree and text."""
        try:
            state = await self._script(profile, session, _STATE_SCRIPT)
        except (_ToolError, BridgeInputError, RuntimeError, OSError, httpx.HTTPError):
            return {}
        return state if isinstance(state, dict) else {}

    async def _effect(self, profile: BrowserProfile, session: str, before: dict) -> str:
        """What the action changed, looked at again for up to `_EFFECT_SECONDS` until something did.

        Every action reported only that it ran. A click LinkedIn ignored and a check whose box stayed off both
        came back as success, and the model made each one again and again (2026-12-08). agent-browser and
        Playwright report or check an action's effect; this says what changed, or that nothing did.
        """
        if not before:
            return "unknown: north could not read the page before the action"
        deadline = asyncio.get_running_loop().time() + _EFFECT_SECONDS
        while True:
            after = await self._page_state(profile, session)
            if verdict := _effect_of(before, after):
                return verdict
            if asyncio.get_running_loop().time() >= deadline:
                return _NO_EFFECT
            await asyncio.sleep(_CLICKABLE_PAUSE)

    async def _value_now(self, profile: BrowserProfile, session: str, params: dict) -> str:
        """The value the field holds after a fill or select: what the page kept, which can differ from what was sent."""
        code = _VALUE_SCRIPT % {"selector": json.dumps(_selector(params))}
        try:
            value = await self._script(profile, session, code)
        except (_ToolError, BridgeInputError, RuntimeError, OSError, httpx.HTTPError):
            return "unknown"
        return "the field is gone" if value is None else str(value)[:200]

    async def _act_once(self, profile: BrowserProfile, task_id: str, action: str, params: dict) -> dict:
        session = self._session(profile, task_id)
        if params.get("uid") and action not in {"goto", "navigate", "read", "inspect", "extract", "query", "wait"}:
            await self.relocate(profile, task_id, str(params["uid"]))
        if action in {"goto", "navigate"}:
            return await self._open(profile, session, params)
        if action == "read" and params.get("urls"):
            return {"pages": await self._read_many(profile, task_id, list(params["urls"]))}
        if action == "read":
            opened = await self._open(profile, session, params) if params.get("url") else {}
            text = await self._page_text(profile, session)
            page = await self._script(profile, session, "JSON.stringify({title: document.title, url: location.href})")
            state = {key: opened[key] for key in ("signin_page", "account") if key in opened}
            return {"article": {"title": page["title"], "content": text}, "url": page["url"], **state}
        if action == "inspect":
            return await self._inspect(profile, task_id, session, params)
        if action == "extract":
            limit = min(max(int(params.get("limit") or 25), 1), 100)
            code = _TABLES_SCRIPT % {"limit": limit, "query": json.dumps(str(params.get("query") or ""))}
            items = await self._script(profile, session, code)
            return {
                "items": items,
                "count": len(items),
                "source": "html_tables",
                "note": "For other listings, use read or inspect.",
            }
        if action in {"click", "dblclick"}:
            return await self._click(profile, task_id, session, params, double=action == "dblclick")
        if action in {"check", "uncheck"}:
            return await self._check(profile, task_id, session, params, wanted=action == "check")
        if action in {"fill", "select"}:
            value = str(params.get("value", ""))
            await self._tool(
                profile, "form_input", {"selector": _selector(params), "value": value, "sessionToken": session}
            )
            return {}
        if action in {"type", "press"} and (params.get("uid") or params.get("selector")):
            # The keys go to the element the call names. A press ignored it, so "fill the search box, press
            # Enter" sent Enter to whatever had focus, the search never ran, and each wait after it ran out (#83).
            await self._script(
                profile, session, f"{DEEP_JS}deepQuery({json.dumps(_selector(params))})?.focus(); 'null'"
            )
        if action == "type":
            await self._tool(
                profile, "computer", {"action": "type", "text": str(params.get("value", "")), "sessionToken": session}
            )
            return {}
        if action == "press":
            key = str(params.get("value") or "Enter")
            if key.strip().lower() in _ENTER_KEYS:
                # TaskWindow's "key" sends a named key with no character (rawKeyDown), and a form submits
                # only on an Enter that carries "\r": Enter in Wikipedia's search box never searched. Its
                # typing sends each character as real key events, a line break as Enter with "\r".
                await self._tool(profile, "computer", {"action": "type", "text": "\n", "sessionToken": session})
                return {}
            await self._tool(profile, "computer", {"action": "key", "key": key, "sessionToken": session})
            return {}
        if action == "upload":
            return await self._upload(profile, session, params)
        if action == "query":
            # North's own fixed read, so it is retried like the others and changes nothing.
            found = await self._script(profile, session, query_script(params))
            if not isinstance(found, dict) or found.get("error"):
                raise BridgeInputError(str((found or {}).get("error") or "The page did not return the query's result."))
            return found
        if action == "eval":
            js = str(params.get("js") or "").strip()
            if not js:
                raise BridgeInputError("Parameter 'js' is required for action='eval'.")
            result = await self._tool(profile, "javascript_execute", {"code": js, "sessionToken": session})
            text = self._text(result)
            with contextlib.suppress(ValueError):
                return {"result": json.loads(text)}
            return {"result": text}
        if action == "assert":
            code = _ASSERT_SCRIPT % {
                "kind": json.dumps(str(params.get("assert_type") or "text")),
                "condition": json.dumps(str(params.get("assert_condition") or "contains")),
                "expected": json.dumps(str(params.get("value") or "")),
                "selector": json.dumps(_selector(params) if params.get("uid") or params.get("selector") else ""),
            }
            return {
                "held": await self._script(profile, session, code),
                "assert_type": params.get("assert_type") or "text",
            }
        if action == "wait":
            return await self._wait(profile, session, params)
        if action == "screenshot":
            return await self._screenshot(profile, session, params)
        raise BridgeInputError(f"Action '{action}' is not available for existing browser profiles.")

    async def _open(self, profile: BrowserProfile, session: str, params: dict) -> dict:
        url = str(params.get("url") or "").strip()
        if not url:
            raise BridgeInputError("A URL is required.")
        # Each page opens in a new background tab, and the task's old tab closes once it has loaded. Pages of
        # one site opened in one tab share its renderer, and the code of every page it showed stays there
        # until the renderer collects it, which an extension cannot ask for (chrome.debugger has no
        # HeapProfiler). A read-only check walks all that code: 0.4 s on a tab's first page, 7.9 s on its 12th.
        # With a new tab for each page it stayed at 0.25-0.5 s (2026-11-24).
        old = _tab_ids(self._text(await self._tool(profile, "tabs_list", {"sessionToken": session})))
        arguments = {"url": url, "task": _TASK_GROUP, "longRunning": True, "sessionToken": session}
        # Only the first tab may create North's window, which is when Chrome has come forward.
        async with self._creating.setdefault(profile.id, asyncio.Lock()), _front_kept(profile, linger=not old):
            await self._tool(profile, "tabs_create", arguments)
        new = _tab_ids(self._text(await self._tool(profile, "tabs_list", {"sessionToken": session}))) - old
        if old and not new:
            # The extension gave back the tab it opened for this address a moment ago: open it again there.
            await self._tool(profile, "navigate", {"url": url, "sessionToken": session})
        else:
            await self._loaded(profile, session, min(new) if new else None)
            for tab_id in sorted(old):
                await self._tool(profile, "tabs_close", {"tabId": tab_id, "sessionToken": session})
        names = json.dumps(chrome_identity(profile))
        return await self._script(profile, session, _PAGE_STATE_SCRIPT % {"names": names})

    async def _loaded(self, profile: BrowserProfile, session: str, tab_id: int | None) -> None:
        """Wait up to 15 s for the page in *tab_id* to load. A slow page is still open, as with navigate.

        It looks every 0.1 s, without the page reads' retries: while the page loads, a look can fail.
        """
        arguments: dict[str, Any] = {"code": _LOADED_SCRIPT, "sessionToken": session}
        if tab_id is not None:
            arguments["tabId"] = tab_id
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            with contextlib.suppress(_ToolError):
                if self._text(await self._tool(profile, "javascript_execute", arguments)) == "true":
                    return
            await asyncio.sleep(0.1)

    async def _read_many(self, profile: BrowserProfile, task_id: str, urls: list[str]) -> list[dict]:
        """Read *urls*, PARALLEL_READS at a time, each in a tab of its own that is closed after; in order.

        One page that fails says why and does not stop the others. The task's own tab is not touched.
        """
        limit = asyncio.Semaphore(PARALLEL_READS)
        chars = page_chars(len(urls))

        async def read(number: int, url: str) -> dict:
            slot = f"{task_id}#read{number}"
            session = self._session(profile, slot)
            async with limit:
                try:
                    page = await self._open(profile, session, {"url": url})
                    text = await self._page_text(profile, session, chars)
                    state = {key: page[key] for key in ("signin_page", "account") if key in page}
                    return {
                        "url": page["url"],
                        "title": page["title"],
                        "content": text,
                        "cut": len(text) >= chars,
                        **state,
                    }
                except (BridgeInputError, _ToolError, KeyError, ValueError) as exc:
                    return {"url": url, "error": str(exc)}
                finally:
                    with contextlib.suppress(BridgeInputError, _ToolError, OSError, RuntimeError, httpx.HTTPError):
                        await self._close(profile, slot)

        return list(await asyncio.gather(*(read(number, url) for number, url in enumerate(urls))))

    async def _page_text(self, profile: BrowserProfile, session: str, chars: int | None = None) -> str:
        """The page's text, with the text of its open shadow roots, which TaskWindow's page text leaves out."""
        arguments: dict[str, Any] = {"sessionToken": session}
        if chars is not None:
            arguments["maxLength"] = chars
        text = self._text(await self._tool(profile, "get_page_text", arguments))
        shadow = str(await self._script(profile, session, f"{DEEP_JS}JSON.stringify(shadowText())"))
        if shadow:
            text = f"{text}\n\n{shadow}"
        return text if chars is None else text[:chars]

    async def _inspect(self, profile: BrowserProfile, task_id: str, session: str, params: dict) -> dict:
        limit = min(max(int(params.get("limit") or 100), 1), 1000)
        focus = "true" if params.get(FOCUS_PARAM) else "false"
        page = await self._script(profile, session, _SNAPSHOT_SCRIPT % {"limit": limit, "focus": focus})
        seen = self._seen.setdefault((profile.id, task_id), {})
        for line in page["snapshot"].splitlines():
            uid, _, rest = line.strip().removeprefix("uid=").partition(" ")
            role, _, name = rest.partition(" ")
            seen[uid] = (role, name)
        return {"snapshot": page["snapshot"], "url": page["url"], "title": page["title"], "scope": page["scope"]}

    async def _click(self, profile: BrowserProfile, task_id: str, session: str, params: dict, *, double: bool) -> dict:
        if params.get("xy") and not (params.get("uid") or params.get("selector")):
            try:
                x, y = (int(float(part)) for part in str(params["xy"]).split(","))
            except ValueError:
                raise BridgeInputError("Invalid coordinates.") from None
        else:
            spot = await self._clickable(profile, session, _selector(params))
            if not spot.get("found"):
                raise BridgeInputError("Element was not found or was removed; inspect again.")
            if not spot.get("reachable"):
                raise BridgeInputError("Another element covers this one; inspect again before clicking.")
            uid = str(params.get("uid") or "")
            if uid and self._seen.get((profile.id, task_id), {}).get(uid) != (spot["role"], spot["name"]):
                raise BridgeInputError("This element changed since it was inspected. Inspect again before clicking.")
            x, y = spot["x"], spot["y"]
        kind = "double_click" if double else "left_click"
        # One pointer move to the element, then the press, as Playwright and Puppeteer click. The bridge's
        # default walks a curved path first: 350-1,400 ms a click, against 17 ms (2026-11-24). Curves made in
        # code are detected 97-100% of the time, and LinkedIn's documented checks are volume, sequence and
        # replies, so the walk bought nothing. Typing keeps its real key presses: type-ahead boxes need them.
        arguments = {"action": kind, "x": x, "y": y, "human": False, "sessionToken": session}
        await self._tool(profile, "computer", arguments)
        return {"x": x, "y": y}

    async def _check(self, profile: BrowserProfile, task_id: str, session: str, params: dict, *, wanted: bool) -> dict:
        """Make a checkbox checked (*wanted*) or not, as Playwright's check does: click it, then read it back.

        It set the checked property instead. A page's own code does not see that: LinkedIn's "Filter by
        People" stayed off, each call still reported success, and the model checked it 60 times (2026-12-08).
        """
        code = _CHECKED_SCRIPT % {"selector": json.dumps(_selector(params))}
        state = await self._script(profile, session, code)
        if state is None:
            raise BridgeInputError("Element was not found or was removed; inspect again.")
        if state == wanted:
            return {"checked": wanted, "changed": False}
        await self._click(profile, task_id, session, params, double=False)
        deadline = asyncio.get_running_loop().time() + _CHECKED_SECONDS
        while (state := await self._script(profile, session, code)) != wanted:
            if asyncio.get_running_loop().time() >= deadline:
                now = "checked" if state else "not checked"
                raise BridgeInputError(f"Clicking did not change its state: it is still {now}. Inspect the page.")
            await asyncio.sleep(_CLICKABLE_PAUSE)
        return {"checked": wanted, "changed": True}

    async def _clickable(self, profile: BrowserProfile, session: str, selector: str) -> dict:
        """Where to click *selector*, once it is on the page, not covered and has stopped moving.

        One look failed when the element had not been drawn yet, or a banner or an animation still lay
        over it: 23 clicks from 2026-11-10 to 11-22 ended "not found" or "covered". As Playwright does,
        north looks again until it can click, for a short time; what is still wrong then is reported.
        """
        code = _LOCATE_SCRIPT % {"selector": json.dumps(selector)}
        deadline = asyncio.get_running_loop().time() + _CLICKABLE_SECONDS
        spot = await self._script(profile, session, code)
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(_CLICKABLE_PAUSE)
            again = await self._script(profile, session, code)
            # Two looks that agree: there, not covered, and at the same point, so a click lands on it.
            if spot.get("reachable") and again.get("reachable") and (spot["x"], spot["y"]) == (again["x"], again["y"]):
                return again
            spot = again
        return spot

    async def _upload(self, profile: BrowserProfile, session: str, params: dict) -> dict:
        path = Path(str(params.get("filename") or "")).expanduser()
        if not path.is_file():
            raise BridgeInputError("Upload needs 'filename': an existing local file.")
        data = await asyncio.to_thread(path.read_bytes)
        file = {
            "name": path.name,
            "mimeType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "data": base64.b64encode(data).decode(),
        }
        await self._tool(
            profile, "file_upload", {"files": [file], "selector": _selector(params), "sessionToken": session}
        )
        return {"uploaded": path.name, "bytes": len(data)}

    async def _wait(self, profile: BrowserProfile, session: str, params: dict) -> dict:
        condition = str(params.get("condition") or "network-idle")
        pattern = str(params.get("pattern") or "")
        if condition in {"text", "url", "selector"} and not pattern:
            raise BridgeInputError("Text, URL and selector waits require pattern.")
        code = _WAIT_SCRIPT % {"condition": json.dumps(condition), "pattern": json.dumps(pattern)}
        deadline = asyncio.get_running_loop().time() + min(max(int(params.get("timeout_seconds") or 30), 1), 120)
        while asyncio.get_running_loop().time() < deadline:
            if await self._script(profile, session, code):
                return {"condition_met": True}
            await asyncio.sleep(0.5)
        raise BridgeInputError(f"Timed out waiting for {condition}.")

    async def _screenshot(self, profile: BrowserProfile, session: str, params: dict) -> dict:
        filename = str(params.get("filename") or "")
        if not filename:
            raise BridgeInputError("A workspace filename is required.")
        result = await self._tool(profile, "computer", {"action": "screenshot", "sessionToken": session})
        image = next((block for block in result.get("content", []) if block.get("type") == "image"), None)
        if image is None:
            raise BridgeInputError("The browser returned no image.")
        await asyncio.to_thread(Path(filename).write_bytes, base64.b64decode(image["data"]))
        return {"filename": filename}

    async def finish(self, profile: BrowserProfile, task_id: str, screenshot: Path) -> bool:
        """Save what the task's tab shows to *screenshot*, then close the tab. True when the file was saved.

        Neither step may raise: this runs after the task has ended, and one failure must not stop the other.
        """
        session = self._session(profile, task_id)
        saved = False
        try:
            await asyncio.to_thread(screenshot.parent.mkdir, parents=True, exist_ok=True)
            await self._screenshot(profile, session, {"filename": str(screenshot)})
            saved = True
        except (BridgeInputError, _ToolError, OSError, RuntimeError, httpx.HTTPError):
            logger.warning("could not save the last page of task %s in %s", task_id, profile.name, exc_info=True)
        try:
            await self._close(profile, task_id)
        except (_ToolError, OSError, RuntimeError, httpx.HTTPError):
            logger.warning("could not close task %s's tab in %s", task_id, profile.name, exc_info=True)
        return saved

    async def _close(self, profile: BrowserProfile, task_id: str) -> None:
        session = self._session(profile, task_id)
        listing = (await self._tool(profile, "tabs_list", {"sessionToken": session})).get("content", [])
        for line in (block.get("text", "") for block in listing):
            for row in line.splitlines():
                tab_id = row.split(".", 1)[0]
                if tab_id.isdigit():
                    await self._tool(profile, "tabs_close", {"tabId": int(tab_id), "sessionToken": session})
        self._mark(profile, task_id, None)
        self._seen.pop((profile.id, task_id), None)

    # Unknown-outcome markers ---------------------------------------------

    def _marker(self, profile: BrowserProfile, task_id: str) -> Path:
        return self.state_dir(profile) / "tasks" / f"{hashlib.sha256(task_id.encode()).hexdigest()[:24]}.json"

    def _in_flight(self, profile: BrowserProfile, task_id: str) -> bool:
        return self._marker(profile, task_id).is_file()

    def outcome_unknown(self, profile: BrowserProfile, task_id: str) -> bool:
        """Whether a page action in *task_id*'s tab ended with its outcome unknown; a close clears it."""
        return self._in_flight(profile, task_id)

    def _mark(self, profile: BrowserProfile, task_id: str, action: str | None) -> None:
        """Record a page action before it runs; it stays if North cannot tell whether it happened."""
        path = self._marker(profile, task_id)
        if action is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"action": action}), encoding="utf-8")

    # Approval cards and shutdown -----------------------------------------

    def description_runner(self, profile: BrowserProfile, params: dict):
        """Serve the approval card's two page reads: its fixed script and an inspect."""
        session = self._session(profile, str(params.get("task_id") or "default"))

        async def read_page(command: list[str], timeout: int):
            action, *arguments = command
            if action == "eval":
                result = await self._tool(
                    profile, "javascript_execute", {"code": arguments[0], "sessionToken": session}, timeout
                )
                return SimpleNamespace(stdout=json.dumps({"result": self._text(result)}))
            if action == "inspect":
                page = await self._script(profile, session, _SNAPSHOT_SCRIPT % {"limit": 1000, "focus": "false"})
                return SimpleNamespace(stdout=json.dumps({"snapshot": page["snapshot"]}))
            raise RuntimeError("Unsupported page read.")

        return read_page

    async def aclose(self) -> None:
        """Stop North's daemons. Chrome, its windows and task drafts stay open."""
        for daemon in self._daemons.values():
            with contextlib.suppress(OSError):
                daemon.terminate()
        self._daemons.clear()


def _apply_code_only_pairing(entry: Path) -> None:
    source = entry.read_text(encoding="utf-8")
    if source.count(_STORE_PAIRING) != 1:
        raise RuntimeError("The TaskWindow daemon differs from the audited copy. Refusing to patch it.")
    entry.write_text(source.replace(_STORE_PAIRING, _CODE_ONLY_PAIRING), encoding="utf-8")


def _write_extension(folder: Path, bootstrap: dict) -> None:
    """A per-profile copy of the audited extension: its path fixes the extension ID.

    A copy that still matches is kept, so Chrome's loaded extension is never
    pulled out from under it; only the pairing code is refreshed.
    """
    audited = resource_path("taskwindow/extension")
    if folder.exists() and not _same_files(audited, folder):
        shutil.rmtree(folder)
    if not folder.exists():
        shutil.copytree(audited, folder)
        manifest = json.loads((audited / "manifest.json").read_text(encoding="utf-8"))
        (folder / "manifest.json").write_text(
            json.dumps({**manifest, "key": _EXTENSION_KEY}, indent=2), encoding="utf-8"
        )
    (folder / "taskwindow-bootstrap.json").write_text(json.dumps(bootstrap), encoding="utf-8")
    (folder / "taskwindow-bootstrap.json").chmod(0o600)


def _refresh_extension_files(folder: Path) -> bool:
    """Copy the audited extension over *folder* in place; True when a file changed.

    In place, so Chrome's loaded folder never disappears: each audited file that differs is written,
    the manifest with North's key; a file the audited copy no longer has is removed. The pairing file,
    which is North's own, is kept.
    """
    audited = resource_path("taskwindow/extension")
    if not folder.is_dir() or _same_files(audited, folder):
        return False
    for source in audited.rglob("*"):
        copy = folder / source.relative_to(audited)
        if source.is_dir():
            copy.mkdir(parents=True, exist_ok=True)
        elif source.name == "manifest.json" and source.parent == audited:
            manifest = json.loads(source.read_text(encoding="utf-8"))
            copy.write_text(json.dumps({**manifest, "key": _EXTENSION_KEY}, indent=2), encoding="utf-8")
        elif not copy.is_file() or copy.read_bytes() != source.read_bytes():
            shutil.copy2(source, copy)
    for extra in sorted(folder.rglob("*"), reverse=True):
        if extra.name == "taskwindow-bootstrap.json" and extra.parent == folder:
            continue
        if not (audited / extra.relative_to(folder)).exists():
            shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
    return True


def _same_files(audited: Path, folder: Path) -> bool:
    """Whether *folder* is the audited extension plus North's manifest key, nothing changed."""
    for source in audited.rglob("*"):
        copy = folder / source.relative_to(audited)
        if source.name == "manifest.json" and source.parent == audited:
            with contextlib.suppress(OSError, ValueError):
                if json.loads(copy.read_text(encoding="utf-8")) == {
                    **json.loads(source.read_text(encoding="utf-8")),
                    "key": _EXTENSION_KEY,
                }:
                    continue
            return False
        if source.is_file() and (not copy.is_file() or copy.read_bytes() != source.read_bytes()):
            return False
    return True


def _browser_app(profile: BrowserProfile) -> tuple[str, str] | None:
    return next((app for part, app in _BROWSER_APPS.items() if profile.data_directory.endswith(part)), None)


@contextlib.asynccontextmanager
async def _front_kept(profile: BrowserProfile, *, linger: bool = True):
    """Hand the front back if Chrome comes forward while North opens its window or a tab.

    Chrome creates North's window unfocused, yet on macOS can still raise itself;
    TaskWindow hands focus back between Chrome windows but cannot hand it back to
    another app. Only a jump to this browser, during the call or just after, is
    undone, and only once, so a person who switches to Chrome is not fought.
    With *linger* the call waits out the time just after; without it the watch
    goes on in the background for that time, so a new page is not held up by it.
    """
    before = await asyncio.to_thread(frontmost_app)
    app = _browser_app(profile)
    if before is None or app is None or before == app[1]:
        yield
        return

    async def watch() -> None:
        while await asyncio.to_thread(frontmost_app) != app[1]:
            await asyncio.sleep(0.1)
        logger.info("%s came forward while opening North's window; handing the front back to %s", app[0], before)
        await asyncio.to_thread(activate, before)

    watcher = asyncio.create_task(watch())
    try:
        yield
        if not linger:
            asyncio.get_running_loop().call_later(_FRONT_GRACE_SECONDS, watcher.cancel)
            return
        await asyncio.wait({watcher}, timeout=_FRONT_GRACE_SECONDS)
    except BaseException:
        linger = True  # a failed call stops the watch now
        raise
    finally:
        if linger:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher


def _open_profile_in_background(profile: BrowserProfile) -> None:
    """Open the profile without bringing Chrome forward, so its extension can connect."""
    if sys.platform != "darwin":
        return
    app = (_browser_app(profile) or (None,))[0]
    if app:
        subprocess.run(  # noqa: S603 - fixed app name and profile directory from settings
            ["/usr/bin/open", "-g", "-a", app, "--args", f"--profile-directory={profile.profile_directory}"],
            check=False, capture_output=True, timeout=15,
        )  # fmt: skip
