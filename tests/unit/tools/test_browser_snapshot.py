"""The page view after an action shows what the action brought up, in few lines.

The page view read the page from its top. On LinkedIn its 60 lines were skip links and the nav
bar, the same after every click, and never the dialog the click opened, so the model read the
dialog in a second call (2026-12-08). These run north's snapshot script in Node on a small fake
page: a skip link, a nav bar, the main content, and a dialog in an open shadow root.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tools.universal import browser_taskwindow as bridge

_FAKE_PAGE = """
const matchOne = (el, part) => {
  const m = part.trim().match(/^([a-z]*)(?:\\[([a-z-]+)(?:=([a-z]+))?\\])?$/);
  if (!m) return false;
  const [, tag, attr, value] = m;
  if (tag && el.tagName !== tag.toUpperCase()) return false;
  if (!attr) return !!tag;
  return value === undefined ? el.attrs[attr] !== undefined : el.attrs[attr] === value;
};
const matches = (el, selector) => selector === "*" || selector.split(",").some(part => matchOne(el, part));
const node = (tagName, props = {}, children = []) => {
  const el = {tagName, attrs: props.attrs || {}, dataset: {}, type: "", tabIndex: props.tab ?? -1,
    isContentEditable: false, labels: null, children, shadowRoot: null, assignedSlot: null, parentNode: null,
    host: null, style: {visibility: "visible", display: props.display || "block"},
    getClientRects: () => (props.hidden ? [] : [1])};
  for (const child of children) child.parentNode = el;
  el.getAttribute = name => el.attrs[name] ?? null;
  el.hasAttribute = name => el.attrs[name] !== undefined;
  el.querySelectorAll = selector => {
    const out = [];
    const visit = parent => { for (const child of parent.children) { if (matches(child, selector)) out.push(child);
      visit(child); } };
    visit(el);
    return out;
  };
  el.querySelector = selector => el.querySelectorAll(selector)[0] || null;
  Object.defineProperty(el, "innerText", {get: () => props.text
    ?? (el.shadowRoot || el).children.map(child => child.innerText).filter(Boolean).join(" ")});
  return el;
};
globalThis.getComputedStyle = el => el.style;
const text = words => node("SPAN", {text: words});
const page = ({dialog = false, hiddenDialog = false, main = true} = {}) => {
  const skip = node("A", {}, [text("Skip to main content")]);
  const nav = node("NAV", {}, [node("UL", {}, [node("LI", {}, [
    node("A", {attrs: {"aria-label": "Home, 1 new notification"}}, [text("Home")])])])]);
  const content = [node("H1", {}, [text("Ada Lovelace")]), node("P", {text: "Mathematician"}),
    node("BUTTON", {}, [text("Connect")])];
  const body = [skip, nav, main ? node("MAIN", {}, content) : node("DIV", {}, content)];
  if (dialog || hiddenDialog) {
    const box = node("DIV", {attrs: {role: "dialog", "aria-modal": "true", "aria-label": "Add a note"},
      hidden: hiddenDialog, display: hiddenDialog ? "none" : "block"},
      [node("TEXTAREA", {attrs: {"aria-label": "Your note"}}), node("BUTTON", {}, [text("Send invitation")])]);
    const host = node("DIV", {attrs: {id: "interop-outlet"}});
    host.shadowRoot = node("#shadow-root", {}, [box]);
    box.parentNode = host.shadowRoot;
    host.shadowRoot.host = host;
    body.push(host);
  }
  globalThis.document = node("#document", {}, [node("HTML", {}, [node("BODY", {}, body)])]);
  document.documentElement = document.children[0];
  document.body = document.documentElement.children[0];
  document.title = "Ada Lovelace";
  globalThis.location = {href: "https://example.com/in/ada"};
};
"""


def _snapshot(tmp_path: Path, setup: str, *, limit: int = 60, focus: bool = False) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to run the page script")
    code = bridge._SNAPSHOT_SCRIPT % {"limit": limit, "focus": "true" if focus else "false"}
    script = tmp_path / "snapshot.js"
    script.write_text(f"{_FAKE_PAGE}\n{setup};\nconsole.log(eval({json.dumps(code)}));\n", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=20, check=True)
    return json.loads(done.stdout)


def _lines(page: dict) -> list[str]:
    return [line.strip() for line in page["snapshot"].splitlines()]


def test_text_that_repeats_a_controls_name_is_left_out(tmp_path) -> None:
    page = _snapshot(tmp_path, "page()")
    lines = _lines(page)
    assert 'uid=n5 link "Home, 1 new notification"' in lines
    assert 'uid=- text "Home"' not in lines
    assert 'uid=- text "Connect"' not in lines
    assert 'uid=- text "Skip to main content"' not in lines


def test_a_landmark_shows_its_own_label_not_a_copy_of_its_text(tmp_path) -> None:
    """A landmark's text name is the start of all the text in it: listed once, under it, not twice."""
    lines = _lines(_snapshot(tmp_path, "page({dialog: true})"))
    assert 'uid=- text "Mathematician"' in lines
    assert 'uid=n6 main ""' in lines
    assert 'uid=n2 navigation ""' in lines
    assert 'uid=n9 dialog "Add a note"' in lines  # the page named it


def test_inspect_reads_the_page_from_its_top(tmp_path) -> None:
    page = _snapshot(tmp_path, "page({dialog: true})")
    lines = _lines(page)
    assert page["scope"] == "page"
    assert lines[0] == 'uid=n1 link "Skip to main content"'
    assert any("Send invitation" in line for line in lines)


def test_the_page_view_shows_the_main_content_first(tmp_path) -> None:
    page = _snapshot(tmp_path, "page()", focus=True)
    lines = _lines(page)
    assert page["scope"] == "main"
    assert lines[0] == 'uid=n1 main ""'
    assert lines.index('uid=n2 heading "Ada Lovelace"') < lines.index('uid=n4 link "Skip to main content"')
    assert sum("Ada Lovelace" in line for line in lines) == 1  # main is not walked twice


def test_the_page_view_fills_its_limit_with_the_main_content(tmp_path) -> None:
    lines = _lines(_snapshot(tmp_path, "page()", limit=3, focus=True))
    assert len(lines) == 3
    assert not any("Skip" in line or "Home" in line for line in lines)


def test_the_page_view_shows_only_an_open_dialog_even_in_a_shadow_root(tmp_path) -> None:
    page = _snapshot(tmp_path, "page({dialog: true})", focus=True)
    assert page["scope"] == "dialog"
    assert _lines(page) == [
        'uid=n1 dialog "Add a note"',
        'uid=n2 textbox "Your note"',
        'uid=n3 button "Send invitation"',
    ]


def test_a_hidden_dialog_is_not_the_page_view(tmp_path) -> None:
    page = _snapshot(tmp_path, "page({hiddenDialog: true})", focus=True)
    assert page["scope"] == "main"
    assert not any("Send invitation" in line for line in _lines(page))


def test_a_main_with_no_box_of_its_own_still_comes_first(tmp_path) -> None:
    """MDN's <main> has display: contents: no box, but its content is shown."""
    setup = "page(); const m = document.body.children[2]; m.style.display = 'contents'; m.getClientRects = () => []"
    page = _snapshot(tmp_path, setup, focus=True)
    assert page["scope"] == "main"
    assert _lines(page)[0] == 'uid=n1 heading "Ada Lovelace"'  # no box: main itself is not a line, its content is


def test_a_page_with_no_main_is_read_from_its_top(tmp_path) -> None:
    page = _snapshot(tmp_path, "page({main: false})", focus=True)
    assert page["scope"] == "page"
    assert _lines(page)[0] == 'uid=n1 link "Skip to main content"'


_HIDDEN_BOX = """
page();
const box = node("INPUT", {attrs: {"aria-label": "Filter by People"}});
box.type = "checkbox";
box.isConnected = true;
const label = node("LABEL", {text: "People"});
box.labels = [label];
document.body.children.push(box, label);
box.parentNode = label.parentNode = document.body;
for (const el of [box, label]) el.scrollIntoView = () => {};
box.getBoundingClientRect = () => ({left: 0, top: 0, width: 1, height: 1});
label.getBoundingClientRect = () => ({left: 100, top: 40, width: 60, height: 20});
document.querySelector = () => box;
document.elementFromPoint = (x, y) => (x === 130 ? label : globalThis.cover || label);
"""


def _locate(tmp_path: Path, setup: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to run the page script")
    code = bridge._LOCATE_SCRIPT % {"selector": json.dumps("input")}
    script = tmp_path / "locate.js"
    script.write_text(f"{_FAKE_PAGE}\n{setup};\nconsole.log(eval({json.dumps(code)}));\n", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=20, check=True)
    return json.loads(done.stdout)


def test_a_checkbox_under_its_own_label_can_be_clicked(tmp_path) -> None:
    """LinkedIn's "Filter by People": 20 clicks ended "another element covers this one" (2026-12-08)."""
    spot = _locate(tmp_path, _HIDDEN_BOX)
    assert spot["reachable"] is True
    assert (spot["x"], spot["y"]) == (1, 1)  # its label is on top of it there: a click goes to the box


def test_a_checkbox_that_cannot_be_hit_is_clicked_on_its_label(tmp_path) -> None:
    spot = _locate(tmp_path, _HIDDEN_BOX + "globalThis.cover = node('DIV', {text: 'banner'});")
    assert spot["reachable"] is True
    assert (spot["x"], spot["y"]) == (130, 50)  # the label's center


def test_an_element_covered_by_something_else_is_still_refused(tmp_path) -> None:
    setup = _HIDDEN_BOX + "globalThis.cover = node('DIV', {text: 'banner'}); label.getClientRects = () => [];"
    assert _locate(tmp_path, setup)["reachable"] is False
