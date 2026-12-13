"""Engine-agnostic page API for AI agents.

Every engine implements a handful of primitives (evaluate in an isolated
world, trusted mouse/keyboard events, navigation, screenshots); everything
an agent calls is built on top of them here, so Chromium and Firefox behave
the same.

* All DOM reading runs in an **isolated world / sandbox**: page scripts can
  neither see nor tamper with browser's helpers, and nothing is written to
  the DOM (no ``data-*`` markers).
* All input is **trusted** (``isTrusted === true``): real mouse moves along
  curved paths, key events per character.  No ``element.click()``.  The one
  exception is :meth:`select`, which falls back to setting ``<select>``
  state and dispatching ``change`` when the platform's keyboard path does
  not apply; that event is ``isTrusted === false`` and is reported in the
  return value.
* :meth:`AsyncPage.snapshot` returns stable refs (``e12``) that
  :meth:`click`/:meth:`fill`/... accept directly.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import re
import time
from pathlib import Path
from typing import Any, Optional, Union

from .errors import BrowserError, ElementError, NavigationError, WaitTimeout

__all__ = [
    "AsyncPage",
    "BrowserError",
    "ElementError",
    "NavigationError",
    "WaitTimeout",
    "format_snapshot",
    "human_path",
    "key_definition",
    "parse_target",
]

Target = Union[str, dict, tuple]

WAIT_STATES = ("commit", "domcontentloaded", "load", "networkidle", "networkalmostidle", "auto")

_FUNCTION_RE = re.compile(r"^(async\s+)?(function\b|\([^()]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)")

_STATE = "const B = globalThis.__browser || (globalThis.__browser = {seq: 0, refs: new Map(), ids: new WeakMap()});"

_JS_FIND = (
    r"""
const __find = (spec) => {
  """
    + _STATE
    + r"""
  const deepAll = (root, sel, acc) => {
    try { acc.push(...root.querySelectorAll(sel)); } catch (e) { throw new Error('bad selector: ' + sel); }
    const walker = (root.ownerDocument || root).createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (n.shadowRoot) deepAll(n.shadowRoot, sel, acc);
      if (n.tagName === 'IFRAME' || n.tagName === 'FRAME') {
        try { if (n.contentDocument) deepAll(n.contentDocument, sel, acc); } catch (e) {}
      }
    }
    return acc;
  };
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    return el.checkVisibility ? el.checkVisibility({opacityProperty: true, visibilityProperty: true}) : true;
  };
  if (spec.ref) {
    const ref = B.refs.get(spec.ref);
    const el = ref && ref.deref();
    return el && el.isConnected ? el : null;
  }
  if (spec.xpath) {
    return document.evaluate(spec.xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
  }
  if (spec.text !== undefined) {
    const needle = String(spec.text).trim().toLowerCase();
    const probe = (sel) => {
      let best = null, bestLen = Infinity;
      let nodes;
      try { nodes = document.querySelectorAll(sel); } catch (e) { return null; }
      for (const el of nodes) {
        const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
        if (!t) continue;
        const hit = spec.exact ? t === needle : t.includes(needle);
        if (hit && shown(el) && t.length < bestLen) { best = el; bestLen = t.length; }
      }
      return best;
    };
    // Fast path: interactive elements in the light DOM; only fall back to a deep walk.
    const quick = probe('a,button,input,select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],label');
    if (quick) return quick;
    const cands = deepAll(document, 'a,button,input,select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],label,h1,h2,h3,h4,li,td,span,div,p', []);
    let best = null, bestLen = Infinity;
    for (const el of cands) {
      const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
      if (!t) continue;
      const hit = spec.exact ? t === needle : t.includes(needle);
      if (hit && shown(el) && t.length < bestLen) { best = el; bestLen = t.length; }
    }
    return best;
  }
  let all;
  try { all = Array.from(document.querySelectorAll(spec.css)); } catch (e) { throw new Error('bad selector: ' + spec.css); }
  const visible = all.filter(shown);
  const picked = (visible.length ? visible : all)[spec.index || 0];
  if (picked) return picked;
  all = deepAll(document, spec.css, []);  // shadow roots / same-origin frames
  const vis2 = all.filter(shown);
  return (vis2.length ? vis2 : all)[spec.index || 0] || null;
};
"""
)

JS_LOCATE = (
    "(spec) => {"
    + _JS_FIND
    + r"""
  const el = __find(spec);
  if (!el) return null;
  if (spec.scroll !== false) {
    const v = el.ownerDocument.defaultView, r0 = el.getBoundingClientRect();
    if (r0.top < 0 || r0.left < 0 || r0.bottom > v.innerHeight || r0.right > v.innerWidth) el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  }
  const r = el.getBoundingClientRect();
  let ox = 0, oy = 0, win = el.ownerDocument.defaultView;
  while (win && win !== window && win.frameElement) {
    const fr = win.frameElement.getBoundingClientRect();
    ox += fr.left + win.frameElement.clientLeft; oy += fr.top + win.frameElement.clientTop;
    win = win.parent;
  }
  const px = r.left + r.width * (spec.rx === undefined ? 0.5 : spec.rx);
  const py = r.top + r.height * (spec.ry === undefined ? 0.5 : spec.ry);
  const doc = el.getRootNode && el.getRootNode() instanceof ShadowRoot ? el.getRootNode() : el.ownerDocument;
  const hit = doc.elementFromPoint ? doc.elementFromPoint(px, py) : null;
  const inside = !!hit && (hit === el || el.contains(hit) || (el.tagName === 'LABEL' && el.control === hit));
  const style = getComputedStyle(el);
  const tag = el.tagName.toLowerCase();
  return {
    x: px + ox, y: py + oy, box: [r.left + ox, r.top + oy, r.width, r.height], vw: innerWidth, vh: innerHeight,
    visible: r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none',
    hit: inside, blocker: inside || !hit ? null : (hit.tagName.toLowerCase() + (hit.id ? '#' + hit.id : '') + (hit.className && typeof hit.className === 'string' ? '.' + hit.className.trim().split(/\s+/).slice(0, 2).join('.') : '')),
    disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
    tag, type: el.type || null,
    editable: el.isContentEditable || tag === 'textarea' || (tag === 'input' && !['button','submit','reset','checkbox','radio','file','image','range','color'].includes(el.type)),
  };
}"""
)

JS_FOCUS_SELECT = (
    "(spec) => {"
    + _JS_FIND
    + r"""
  const el = __find(spec);
  if (!el) return false;
  el.focus({preventScroll: true});
  if (typeof el.select === 'function' && el.value !== undefined) { el.select(); return true; }
  if (el.isContentEditable) {
    const range = document.createRange(); range.selectNodeContents(el);
    const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range); return true;
  }
  return true;
}"""
)

JS_SELECT_APPLY = (
    "(spec) => {"
    + _JS_FIND
    + r"""
  const el = __find(spec);
  if (!el || el.tagName !== 'SELECT') return null;
  const picked = [];
  for (const opt of el.options) {
    const on = spec.values.includes(opt.value) || spec.values.includes(opt.label) || spec.values.includes(opt.textContent.trim());
    if (on && (el.multiple || !picked.length)) { opt.selected = true; picked.push(opt.value); }
    else if (el.multiple) { opt.selected = false; }
  }
  if (!picked.length) return [];
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return picked;
}"""
)

JS_SNAPSHOT = (
    r"""(opts) => {
  """
    + _STATE
    + r"""
  const maxEls = opts.max || 400, maxText = opts.maxText === undefined ? 6000 : opts.maxText;
  const SEL = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=option],[role=combobox],[role=textbox],[role=searchbox],[role=slider],[role=spinbutton],[role=treeitem],[contenteditable=""],[contenteditable=true],[tabindex]:not([tabindex="-1"]),[onclick]';
  const vw = innerWidth, vh = innerHeight;
  const clip = (s, n) => { s = (s || '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
  const inputRole = (t) => ({checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button', reset: 'button', image: 'button', range: 'slider', number: 'spinbutton', search: 'searchbox', file: 'file', hidden: null}[t] ?? 'textbox');
  const roleOf = (el, tag) => el.getAttribute('role') || ({a: 'link', button: 'button', select: 'combobox', textarea: 'textbox', summary: 'button'}[tag]) || (tag === 'input' ? inputRole((el.type || 'text').toLowerCase()) : (el.isContentEditable ? 'textbox' : 'generic'));
  const textOf = (id) => { const n = id && document.getElementById(id); return n ? n.innerText || n.textContent : ''; };
  const nameOf = (el, tag) => {
    const label = el.getAttribute('aria-label');
    if (label) return label;
    const by = el.getAttribute('aria-labelledby');
    if (by) { const t = by.split(/\s+/).map(textOf).join(' '); if (t.trim()) return t; }
    if (el.labels && el.labels.length) { const t = Array.from(el.labels).map((l) => l.innerText).join(' '); if (t.trim()) return t; }
    if (tag === 'input' && ['submit', 'button', 'reset'].includes(el.type)) return el.value;
    if (tag === 'img' || el.getAttribute('alt')) return el.getAttribute('alt');
    const inner = tag === 'select' ? '' : (el.innerText || '');
    if (inner.trim()) return inner;
    const img = el.querySelector && el.querySelector('img[alt],svg[aria-label]');
    if (img) return img.getAttribute('alt') || img.getAttribute('aria-label');
    return el.getAttribute('title') || el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  const out = [];
  const seen = new Set();
  const visit = (root, ox, oy) => {
    const walker = (root.ownerDocument || root).createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
    for (let el = walker.nextNode(); el && out.length < maxEls; el = walker.nextNode()) {
      if (el.shadowRoot) visit(el.shadowRoot, ox, oy);
      const tag = el.tagName.toLowerCase();
      if (tag === 'iframe' || tag === 'frame') {
        try { const d = el.contentDocument; if (d && d.documentElement) { const r = el.getBoundingClientRect(); visit(d.documentElement, ox + r.left, oy + r.top); } } catch (e) {}
        continue;
      }
      if (!el.matches(SEL) || seen.has(el)) continue;
      if (tag === 'input' && el.type === 'hidden') continue;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      if (el.checkVisibility && !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
      seen.add(el);
      let ref = B.ids.get(el);
      if (!ref) { ref = 'e' + (++B.seq); B.ids.set(el, ref); }
      B.refs.set(ref, new WeakRef(el));
      const role = roleOf(el, tag);
      const item = {ref, role, name: clip(nameOf(el, tag), 100), tag};
      if (tag === 'a') { const h = el.getAttribute('href') || ''; if (h && !h.startsWith('javascript:')) item.href = clip(h, 120); }
      if (tag === 'input' || tag === 'textarea' || tag === 'select') {
        if (el.type) item.type = el.type;
        if (el.type === 'checkbox' || el.type === 'radio') item.checked = el.checked;
        else if (el.type === 'password') item.value = el.value ? '••••' : '';
        else if (tag === 'select') item.value = clip(Array.from(el.selectedOptions).map((o) => o.label).join(', '), 60);
        else item.value = clip(el.value, 80);
        if (el.placeholder) item.placeholder = clip(el.placeholder, 60);
      }
      const checked = el.getAttribute('aria-checked'); if (checked) item.checked = checked === 'true';
      const expanded = el.getAttribute('aria-expanded'); if (expanded) item.expanded = expanded === 'true';
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') item.disabled = true;
      const x = r.left + ox, y = r.top + oy;
      item.inViewport = x < vw && y < vh && x + r.width > 0 && y + r.height > 0;
      item.box = [Math.round(x), Math.round(y), Math.round(r.width), Math.round(r.height)];
      out.push(item);
    }
  };
  if (document.documentElement) visit(document.documentElement, 0, 0);
  // Drop refs whose element is gone so long sessions do not grow without bound.
  if (B.refs.size > out.length * 2 + 32) {
    for (const [key, weak] of B.refs) if (!weak.deref()) B.refs.delete(key);
  }
  let text = '';
  if (maxText > 0 && document.body) { text = document.body.innerText || ''; text = text.replace(/\n{3,}/g, '\n\n'); if (text.length > maxText) text = text.slice(0, maxText) + '\n…'; }
  return {url: location.href, title: document.title, elements: out, text,
          scroll: {x: Math.round(scrollX), y: Math.round(scrollY), height: Math.round(document.documentElement.scrollHeight), viewport: [vw, vh]}};
}"""
)

JS_WAIT_CHECK = (
    "(spec) => {"
    + _JS_FIND
    + r"""
  const el = __find(spec);
  if (!el) return spec.state === 'detached' || spec.state === 'hidden';
  if (spec.state === 'attached') return true;
  if (spec.state === 'detached') return false;
  const r = el.getBoundingClientRect();
  const vis = r.width > 0 && r.height > 0 && (el.checkVisibility ? el.checkVisibility({opacityProperty: true, visibilityProperty: true}) : true);
  return spec.state === 'hidden' ? !vis : vis;
}"""
)

JS_PAGE_INFO = r"""() => {
  const nav = performance.getEntriesByType && performance.getEntriesByType('navigation')[0];
  return {url: location.href, title: document.title, readyState: document.readyState,
          status: nav && nav.responseStatus ? nav.responseStatus : null};
}"""


def check_wait_state(wait_until: str) -> str:
    value = (wait_until or "auto").lower()
    if value not in WAIT_STATES:
        raise ValueError(f"unknown wait_until {wait_until!r}; use one of {', '.join(WAIT_STATES)}")
    return value


def parse_target(target: Target) -> dict[str, Any]:
    """``"e12"`` -> ref, ``"text=Login"``, ``"xpath=//a"``, ``"css=..."`` or a bare CSS selector."""

    if isinstance(target, dict):
        return dict(target)
    if isinstance(target, tuple):
        raise TypeError("pass coordinates as click(x=..., y=...)")
    value = str(target).strip()
    if value[:1] == "e" and value[1:].isdigit():
        return {"ref": value}
    if value.startswith("@e") and value[2:].isdigit():
        return {"ref": value[1:]}
    for prefix, key in (("text=", "text"), ("xpath=", "xpath"), ("css=", "css")):
        if value.startswith(prefix):
            return {key: value[len(prefix):]}
    if value.startswith("//") or value.startswith("(//"):
        return {"xpath": value}
    return {"css": value}


# name -> (key, code, keyCode, text)
_SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Insert": ("Insert", "Insert", 45, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
    "Shift": ("Shift", "ShiftLeft", 16, ""),
    "Control": ("Control", "ControlLeft", 17, ""),
    "Alt": ("Alt", "AltLeft", 18, ""),
    "Meta": ("Meta", "MetaLeft", 91, ""),
    "CapsLock": ("CapsLock", "CapsLock", 20, ""),
    "NumLock": ("NumLock", "NumLock", 144, ""),
    "ScrollLock": ("ScrollLock", "ScrollLock", 145, ""),
    "Pause": ("Pause", "Pause", 19, ""),
    "PrintScreen": ("PrintScreen", "PrintScreen", 44, ""),
    "ContextMenu": ("ContextMenu", "ContextMenu", 93, ""),
}
for _index in range(1, 13):
    _SPECIAL_KEYS[f"F{_index}"] = (f"F{_index}", f"F{_index}", 111 + _index, "")

_ALIASES = {
    "Esc": "Escape", "Return": "Enter", "Del": "Delete", "Up": "ArrowUp", "Down": "ArrowDown",
    "Left": "ArrowLeft", "Right": "ArrowRight", "Ctrl": "Control", "Cmd": "Meta", "Command": "Meta",
    "Option": "Alt", "AltGraph": "Alt", " ": "Space", "Plus": "+",
}
_PUNCT = {
    "`": ("Backquote", 192, "~"), "-": ("Minus", 189, "_"), "=": ("Equal", 187, "+"), "[": ("BracketLeft", 219, "{"),
    "]": ("BracketRight", 221, "}"), "\\": ("Backslash", 220, "|"), ";": ("Semicolon", 186, ":"),
    "'": ("Quote", 222, '"'), ",": ("Comma", 188, "<"), ".": ("Period", 190, ">"), "/": ("Slash", 191, "?"),
}
_SHIFTED_DIGITS = ")!@#$%^&*("
MODIFIER_BITS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_MODIFIER_CODES = {"Alt": "AltLeft", "Control": "ControlLeft", "Meta": "MetaLeft", "Shift": "ShiftLeft"}


def key_definition(name: str) -> dict[str, Any]:
    """Return ``{key, code, keyCode, text, shift}`` for a key name or one character."""

    name = _ALIASES.get(name, name)
    if name in _SPECIAL_KEYS:
        key, code, key_code, text = _SPECIAL_KEYS[name]
        return {"key": key, "code": code, "keyCode": key_code, "text": text, "shift": False}
    if len(name) != 1:
        raise ValueError(f"unknown key {name!r}")
    char = name
    if char.isascii() and char.isalpha():
        return {"key": char, "code": f"Key{char.upper()}", "keyCode": ord(char.upper()), "text": char, "shift": char.isupper()}
    if char.isdigit() and char.isascii():
        return {"key": char, "code": f"Digit{char}", "keyCode": ord(char), "text": char, "shift": False}
    if char in _SHIFTED_DIGITS:
        digit = str(_SHIFTED_DIGITS.index(char))
        return {"key": char, "code": f"Digit{digit}", "keyCode": ord(digit), "text": char, "shift": True}
    for base, (code, key_code, shifted) in _PUNCT.items():
        if char in (base, shifted):
            return {"key": char, "code": code, "keyCode": key_code, "text": char, "shift": char == shifted}
    if char == "\n":
        return key_definition("Enter")
    return {"key": char, "code": "", "keyCode": 0, "text": char, "shift": False, "unicode": True}


def _split_chord(key: str) -> tuple[list[str], str]:
    """``"Control+Shift+k"`` -> ``(["Control", "Shift"], "k")``; ``"Control++"`` -> ``(["Control"], "+")``."""

    if key in ("+", "Plus"):
        return [], "+"
    parts = key.split("+")
    if len(parts) > 1 and parts[-1] == "":  # trailing '+' was escaped as '++'
        main, mods = "+", parts[:-1]
    else:
        main, mods = parts[-1], parts[:-1]
    return [_ALIASES.get(p, p) for p in mods if p], _ALIASES.get(main, main)


def _bezier(p0: float, p1: float, p2: float, p3: float, t: float) -> float:
    u = 1.0 - t
    return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3


def human_path(
    start: tuple[float, float],
    end: tuple[float, float],
    rng: random.Random,
    bounds: Optional[tuple[float, float]] = None,
) -> list[tuple[float, float, float]]:
    """Curved, eased cursor path as ``(x, y, delay_s)`` steps, clamped to ``bounds``.

    Firefox rejects out-of-viewport pointer moves, so every point (including
    jitter) stays inside ``(width, height)``.
    """

    (sx, sy), (ex, ey) = start, end
    dx, dy = ex - sx, ey - sy
    distance = math.hypot(dx, dy)
    if distance < 2:
        return [(_clamp_x(ex, bounds), _clamp_y(ey, bounds), 0.0)]
    duration = min(0.75, 0.12 + distance / 2200.0) * rng.uniform(0.8, 1.25)
    normal = math.atan2(dy, dx) + math.pi / 2
    bend1, bend2 = (rng.uniform(-0.18, 0.18) * distance for _ in range(2))
    c1 = (sx + dx * 0.3 + math.cos(normal) * bend1, sy + dy * 0.3 + math.sin(normal) * bend1)
    c2 = (sx + dx * 0.7 + math.cos(normal) * bend2, sy + dy * 0.7 + math.sin(normal) * bend2)
    steps = max(8, min(45, int(distance / 12)))
    points = []
    for index in range(1, steps + 1):
        t = index / steps
        eased = t * t * (3.0 - 2.0 * t)
        x = _bezier(sx, c1[0], c2[0], ex, eased)
        y = _bezier(sy, c1[1], c2[1], ey, eased)
        if index < steps:
            x += rng.uniform(-0.5, 0.5)
            y += rng.uniform(-0.5, 0.5)
        points.append((_clamp_x(x, bounds), _clamp_y(y, bounds), duration / steps * rng.uniform(0.7, 1.3)))
    return points


def _clamp_x(value: float, bounds: Optional[tuple[float, float]]) -> float:
    return max(0.0, min(bounds[0] - 1.0, value)) if bounds else value


def _clamp_y(value: float, bounds: Optional[tuple[float, float]]) -> float:
    return max(0.0, min(bounds[1] - 1.0, value)) if bounds else value


class AsyncPage:
    """High-level, engine-agnostic page.  Engines implement the ``_p_*`` primitives."""

    engine = "base"

    def __init__(self, browser: Any) -> None:
        self.browser = browser
        self._mouse = (0.0, 0.0)
        self._viewport: tuple[float, float] = (1440.0, 900.0)
        self._rng = random.Random()
        self._closed = False
        self.dialogs: list[dict[str, Any]] = []

    # ---- primitives (engine specific) -----------------------------------
    async def _p_eval(self, function: str, args: list[Any], *, world: str) -> Any:
        raise NotImplementedError

    async def _p_mouse(self, kind: str, x: float, y: float, *, button: str = "left", clicks: int = 1) -> None:
        raise NotImplementedError

    async def _p_wheel(self, x: float, y: float, dx: float, dy: float) -> None:
        raise NotImplementedError

    async def _p_key(self, kind: str, key: dict[str, Any], modifiers: int) -> None:
        raise NotImplementedError

    async def _p_insert_text(self, text: str) -> None:
        raise NotImplementedError

    async def _p_navigate(self, url: str, wait_until: str, timeout: float) -> None:
        raise NotImplementedError

    async def _p_history(self, delta: int, wait_until: str, timeout: float) -> None:
        raise NotImplementedError

    async def _p_reload(self, wait_until: str, timeout: float) -> None:
        raise NotImplementedError

    async def _p_screenshot(self, full_page: bool, fmt: str, quality: Optional[int]) -> bytes:
        raise NotImplementedError

    async def _p_close(self) -> None:
        raise NotImplementedError

    async def _p_bring_to_front(self) -> None:
        return None

    async def _p_resize_window(self, width: int, height: int) -> None:
        raise NotImplementedError

    async def _p_wait_load(self, state: str, timeout: float) -> None:
        raise NotImplementedError

    @property
    def url(self) -> str:
        raise NotImplementedError

    @property
    def humanize(self) -> bool:
        return bool(getattr(self.browser, "humanize", True))

    # ---- navigation -------------------------------------------------------
    async def goto(self, url: str, *, wait_until: str = "auto", timeout: float = 30.0) -> dict[str, Any]:
        """Navigate; returns ``{url, title, status, elapsed_ms}``.

        ``wait_until``: ``commit`` | ``domcontentloaded`` | ``load`` |
        ``networkidle`` | ``auto`` (DOMContentLoaded, then up to 2s more for
        ``load`` — fast on ad-heavy sites, still catches JS-rendered pages).
        """

        wait_until = check_wait_state(wait_until)
        if "://" not in url and not url.startswith(("about:", "data:", "file:", "chrome:", "javascript:")):
            url = "https://" + url
        started = time.perf_counter()
        await self._p_navigate(url, wait_until, timeout)
        info = await self.info()
        info["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
        return info

    async def reload(self, *, wait_until: str = "auto", timeout: float = 30.0) -> dict[str, Any]:
        await self._p_reload(check_wait_state(wait_until), timeout)
        return await self.info()

    async def back(self, *, wait_until: str = "auto", timeout: float = 30.0) -> dict[str, Any]:
        await self._p_history(-1, check_wait_state(wait_until), timeout)
        return await self.info()

    async def forward(self, *, wait_until: str = "auto", timeout: float = 30.0) -> dict[str, Any]:
        await self._p_history(1, check_wait_state(wait_until), timeout)
        return await self.info()

    async def info(self) -> dict[str, Any]:
        try:
            return dict(await self._p_eval(JS_PAGE_INFO, [], world="isolated") or {})
        except Exception:
            return {"url": self.url, "title": "", "readyState": None, "status": None}

    async def title(self) -> str:
        return str((await self.info()).get("title") or "")

    # ---- reading ----------------------------------------------------------
    async def evaluate(self, script: str, *args: Any, world: str = "isolated") -> Any:
        """Run JS and return a JSON-able value.

        ``script`` is a function (``"(a, b) => a + b"``) or an expression.
        ``world="isolated"`` (default) shares the DOM but not the page's JS
        globals; use ``world="main"`` to read page variables.
        """

        text = script.strip()
        function = text if _FUNCTION_RE.match(text) else f"() => ({text})"
        return await self._p_eval(function, list(args), world=world)

    async def text(self, *, max_chars: int = 50000) -> str:
        return str(await self._p_eval("(n) => (document.body ? document.body.innerText : '').slice(0, n)", [max_chars], world="isolated") or "")

    async def content(self) -> str:
        return str(await self._p_eval("() => document.documentElement ? document.documentElement.outerHTML : ''", [], world="isolated") or "")

    async def snapshot(self, *, max_elements: int = 400, max_text: int = 6000) -> dict[str, Any]:
        """``{url, title, elements:[{ref, role, name, ...}], text, scroll}``.

        Refs stay stable for the same element until the next navigation.
        """

        return dict(await self._p_eval(JS_SNAPSHOT, [{"max": max_elements, "maxText": max_text}], world="isolated") or {})

    async def snapshot_text(self, *, max_elements: int = 400, max_text: int = 6000, viewport_only: bool = False) -> str:
        """Compact LLM-ready rendering of :meth:`snapshot`."""

        snap = await self.snapshot(max_elements=max_elements, max_text=max_text)
        return format_snapshot(snap, viewport_only=viewport_only)

    async def wait_for(
        self,
        target: Optional[Target] = None,
        *,
        text: Optional[str] = None,
        state: str = "visible",
        timeout: float = 10.0,
        interval: float = 0.1,
    ) -> bool:
        """Wait until ``target`` (selector/ref) or ``text`` reaches ``state``."""

        if target is None and text is None:
            raise ValueError("wait_for() needs a target or text=")
        if state not in ("attached", "detached", "visible", "hidden"):
            raise ValueError(f"unknown state {state!r}; use attached, detached, visible or hidden")
        spec = parse_target(target) if target is not None else {"text": text}
        spec["state"] = state
        deadline = time.monotonic() + timeout
        while True:
            try:
                if await self._p_eval(JS_WAIT_CHECK, [spec], world="isolated"):
                    return True
            except Exception:
                pass  # navigating: context is being replaced
            if time.monotonic() >= deadline:
                raise WaitTimeout(f"timed out after {timeout}s waiting for {spec}")
            await asyncio.sleep(interval)

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def wait_for_load(self, state: str = "load", *, timeout: float = 30.0) -> dict[str, Any]:
        """Wait for the current document (e.g. after a click that navigated) to reach ``state``."""

        await self._p_wait_load(check_wait_state(state), timeout)
        return await self.info()

    # ---- input ------------------------------------------------------------
    async def _wheel_into_view(self, spec: dict[str, Any]) -> None:
        """Bring an off-screen element into view with real wheel events, like a person would."""

        probe = dict(spec, scroll=False)
        for _ in range(15):
            try:
                info = await self._p_eval(JS_LOCATE, [probe], world="isolated")
            except Exception:
                return
            if not info or not info.get("visible"):
                return
            vh = float(info.get("vh") or 800)
            top, height = info["box"][1], info["box"][3]
            if top >= 0 and top + height <= vh:
                return
            delta = max(-vh * 0.8, min(vh * 0.8, top + height / 2 - vh / 2))
            x = float(info.get("vw") or 1000) * self._rng.uniform(0.4, 0.6)
            y = vh * self._rng.uniform(0.4, 0.6)
            await self._move_to(x, y)
            before = top
            for _step in range(max(1, int(abs(delta) // 120))):
                await self._p_wheel(x, y, 0, math.copysign(min(abs(delta), 120), delta))
                await asyncio.sleep(self._rng.uniform(0.02, 0.06))
            await asyncio.sleep(0.12)
            after = await self._p_eval(JS_LOCATE, [probe], world="isolated")
            if not after or abs(after["box"][1] - before) < 2:
                return  # inner scroller or scroll-locked page: fall back to scrollIntoView

    async def _locate(self, target: Target, *, scroll: bool = True, timeout: float = 5.0) -> dict[str, Any]:
        spec = parse_target(target)
        spec.update(scroll=scroll, rx=self._rng.uniform(0.38, 0.62), ry=self._rng.uniform(0.38, 0.62))
        if scroll and self.humanize:
            await self._wheel_into_view(spec)
        deadline = time.monotonic() + timeout
        last: Optional[dict[str, Any]] = None
        while True:
            try:
                last = await self._p_eval(JS_LOCATE, [spec], world="isolated")
            except Exception as exc:
                if "bad selector" in str(exc):
                    raise ElementError(str(exc)) from None
                last = None
            if last and last.get("vw"):
                self._viewport = (float(last["vw"]), float(last["vh"]))
            if last and last.get("visible") and last.get("hit") and not last.get("disabled"):
                return last
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        if not last:
            raise ElementError(f"element not found: {target!r} (take a new snapshot; refs reset on navigation)")
        if not last.get("visible"):
            raise ElementError(f"element not visible: {target!r}")
        if last.get("disabled"):
            raise ElementError(f"element is disabled: {target!r}")
        raise ElementError(f"element {target!r} is covered by <{last.get('blocker')}> (close the overlay or pass force=True)")

    async def _move_to(self, x: float, y: float) -> None:
        if self.humanize:
            for px, py, delay in human_path(self._mouse, (x, y), self._rng, self._viewport):
                await self._p_mouse("move", px, py)
                if delay:
                    await asyncio.sleep(delay)
            x, y = _clamp_x(x, self._viewport), _clamp_y(y, self._viewport)
        else:
            x, y = _clamp_x(x, self._viewport), _clamp_y(y, self._viewport)
            await self._p_mouse("move", x, y)
        self._mouse = (x, y)

    async def click(
        self,
        target: Optional[Target] = None,
        *,
        x: Optional[float] = None,
        y: Optional[float] = None,
        button: str = "left",
        clicks: int = 1,
        force: bool = False,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Trusted click on a ref / selector / ``text=...`` or at ``x``/``y``."""

        if target is None:
            if x is None or y is None:
                raise ValueError("click() needs a target or x/y")
            point = {"x": float(x), "y": float(y)}
            size = await self._p_eval("() => [innerWidth, innerHeight]", [], world="isolated")
            if size:
                self._viewport = (float(size[0]), float(size[1]))
        elif force:
            spec = parse_target(target)
            spec.update(scroll=True)
            point = await self._p_eval(JS_LOCATE, [spec], world="isolated")
            if not point:
                raise ElementError(f"element not found: {target!r}")
        else:
            point = await self._locate(target, timeout=timeout)
        if button not in ("left", "right", "middle"):
            raise ValueError(f"unknown button {button!r}")
        await self._move_to(point["x"], point["y"])
        if self.humanize:
            await asyncio.sleep(self._rng.uniform(0.04, 0.14))
        for index in range(1, clicks + 1):
            await self._p_mouse("down", point["x"], point["y"], button=button, clicks=index)
            if self.humanize:
                await asyncio.sleep(self._rng.uniform(0.03, 0.09))
            await self._p_mouse("up", point["x"], point["y"], button=button, clicks=index)
            if index < clicks:
                await asyncio.sleep(self._rng.uniform(0.05, 0.11))
        return point

    async def hover(self, target: Target, *, timeout: float = 5.0) -> dict[str, Any]:
        point = await self._locate(target, timeout=timeout)
        await self._move_to(point["x"], point["y"])
        return point

    async def press(self, key: str, *, count: int = 1) -> None:
        """Press a key or chord: ``"Enter"``, ``"F5"``, ``"Control+a"``, ``"Meta+Shift+K"``, ``"Control++"``."""

        mods, main = _split_chord(key)
        for mod in mods:
            if mod not in MODIFIER_BITS:
                raise ValueError(f"unknown modifier {mod!r} in {key!r}")
        for _ in range(count):
            bits = 0
            for mod in mods:
                bits |= MODIFIER_BITS[mod]
                await self._p_key("down", key_definition(mod), bits)
            definition = key_definition(main)
            await self._p_key("down", definition, bits)
            await self._p_key("up", definition, bits)
            for mod in reversed(mods):
                bits &= ~MODIFIER_BITS[mod]
                await self._p_key("up", key_definition(mod), bits)
            if self.humanize and count > 1:
                await asyncio.sleep(self._rng.uniform(0.04, 0.1))

    async def type(self, text: str, *, delay: Optional[float] = None) -> None:
        """Type into the focused element, one trusted key event per character.

        Characters outside the US keyboard (e.g. Japanese) go through the
        engine's IME path so they arrive as real text input.
        """

        base = 0.045 if delay is None else delay
        shift = key_definition("Shift")
        for char in text:
            definition = key_definition(char)
            if definition.get("unicode"):
                await self._p_insert_text(char)
            elif definition["shift"]:
                await self._p_key("down", shift, MODIFIER_BITS["Shift"])
                await self._p_key("down", definition, MODIFIER_BITS["Shift"])
                await self._p_key("up", definition, MODIFIER_BITS["Shift"])
                await self._p_key("up", shift, 0)
            else:
                await self._p_key("down", definition, 0)
                await self._p_key("up", definition, 0)
            if base > 0 and (self.humanize or delay is not None):
                pause = self._rng.lognormvariate(math.log(base), 0.35) if self.humanize else base
                if char in " .,!?;:、。":
                    pause += self._rng.uniform(0.01, 0.06)
                await asyncio.sleep(min(pause, 0.4))

    async def fill(self, target: Target, text: str, *, delay: Optional[float] = None, submit: bool = False, timeout: float = 5.0) -> None:
        """Click the field, select its contents, replace them by typing."""

        await self.click(target, timeout=timeout)
        await self._p_eval(JS_FOCUS_SELECT, [parse_target(target)], world="isolated")
        await self.press("Backspace")
        if text:
            await self.type(text, delay=delay)
        if submit:
            await self.press("Enter")

    async def select(self, target: Target, *values: str) -> list[str]:
        """Choose ``<select>`` option(s) by value or label; returns the picked values.

        The field is focused with a real click first, then the selection is
        set through the DOM and an ``input``/``change`` pair is dispatched.

        **Known limitation:** ``<select>`` popups are native widgets on every
        platform browser supports (macOS especially), and neither CDP nor BiDi
        can drive them with trusted key events — so the ``change`` event a
        page sees from this method has ``isTrusted === false``.  It is the
        only input path in browser that is not fully trusted; React/Vue
        controlled selects still update, but a page that inspects
        ``event.isTrusted`` can tell.
        """

        if not values:
            raise ValueError("select() needs at least one value")
        spec = parse_target(target)
        spec["values"] = [str(v) for v in values]
        await self.click(target)
        await self.press("Escape")  # close the native popup the click opened, if any
        picked = await self._p_eval(JS_SELECT_APPLY, [spec], world="isolated")
        if picked is None:
            raise ElementError(f"not a <select>: {target!r}")
        if not picked:
            raise ElementError(f"no option matching {values!r} in {target!r}")
        return list(picked)

    async def scroll(self, dy: float = 600, dx: float = 0, *, target: Optional[Target] = None) -> dict[str, Any]:
        """Mouse-wheel scroll (over ``target`` or the viewport center)."""

        if target is not None:
            point = await self._locate(target, scroll=False)
            x, y = point["x"], point["y"]
        else:
            size = await self._p_eval("() => [innerWidth, innerHeight]", [], world="isolated") or [800, 600]
            self._viewport = (float(size[0]), float(size[1]))
            x, y = size[0] * self._rng.uniform(0.4, 0.6), size[1] * self._rng.uniform(0.4, 0.6)
        await self._move_to(x, y)
        remaining_y, remaining_x = float(dy), float(dx)
        while abs(remaining_y) >= 1 or abs(remaining_x) >= 1:
            step_y = math.copysign(min(abs(remaining_y), self._rng.uniform(90, 160) if self.humanize else 400), remaining_y) if abs(remaining_y) >= 1 else 0.0
            step_x = math.copysign(min(abs(remaining_x), 120), remaining_x) if abs(remaining_x) >= 1 else 0.0
            await self._p_wheel(x, y, step_x, step_y)
            remaining_y -= step_y
            remaining_x -= step_x
            await asyncio.sleep(self._rng.uniform(0.02, 0.07) if self.humanize else 0.01)
        await asyncio.sleep(0.05)
        return dict(await self._p_eval("() => ({x: scrollX, y: scrollY, height: document.documentElement.scrollHeight})", [], world="isolated") or {})

    # ---- output -----------------------------------------------------------
    async def screenshot(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        full_page: bool = False,
        format: Optional[str] = None,
        quality: Optional[int] = None,
    ) -> bytes:
        """PNG/JPEG bytes (also written to ``path`` when given)."""

        fmt = (format or (Path(path).suffix.lstrip(".") if path else "png") or "png").lower().replace("jpg", "jpeg")
        data = await self._p_screenshot(full_page, fmt, quality)
        if path:
            target = Path(path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return data

    async def screenshot_base64(self, **kwargs: Any) -> str:
        return base64.b64encode(await self.screenshot(**kwargs)).decode()

    async def bring_to_front(self) -> None:
        await self._p_bring_to_front()
        self.browser._set_active(self)

    async def set_viewport_size(self, width: int, height: int, *, timeout: float = 2.0) -> dict[str, int]:
        """Resize the browser window so the viewport is ``width`` x ``height`` CSS pixels.

        The window itself is resized, as if the user dragged its corner, so
        ``outerWidth``/``outerHeight`` keep their usual distance from the
        viewport and the screen does not change.
        """

        width, height = int(width), int(height)
        if width < 200 or height < 150:
            raise ValueError(f"viewport must be at least 200x150, got {width}x{height}")
        chrome = await self._p_eval("() => [outerWidth - innerWidth, outerHeight - innerHeight]", [], world="isolated") or [0, 0]
        await self._p_resize_window(width + int(chrome[0]), height + int(chrome[1]))
        deadline = time.monotonic() + timeout
        while True:
            size = await self._p_eval("() => [innerWidth, innerHeight]", [], world="isolated") or [width, height]
            if (int(size[0]), int(size[1])) == (width, height) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)
        self._viewport = (float(size[0]), float(size[1]))
        return {"width": int(size[0]), "height": int(size[1])}

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._p_close()

    @property
    def closed(self) -> bool:
        return self._closed


def format_snapshot(snap: dict[str, Any], *, viewport_only: bool = False) -> str:
    lines = [f"URL: {snap.get('url', '')}", f"Title: {snap.get('title', '')}"]
    scroll = snap.get("scroll") or {}
    if scroll:
        lines.append(f"Scroll: y={scroll.get('y')} of {scroll.get('height')} (viewport {scroll.get('viewport')})")
    lines.append("Elements:")
    for item in snap.get("elements") or []:
        if viewport_only and not item.get("inViewport"):
            continue
        extra = []
        for key in ("type", "value", "placeholder", "href"):
            if item.get(key) not in (None, ""):
                if key == "type" and item.get("role") in ("textbox", "button", "checkbox", "radio") and item[key] in ("text", "submit", "checkbox", "radio"):
                    continue
                extra.append(f"{key}={json.dumps(item[key], ensure_ascii=False)}")
        for key in ("checked", "expanded", "disabled"):
            if key in item:
                extra.append(f"{key}={str(item[key]).lower()}")
        if not item.get("inViewport"):
            extra.append("offscreen")
        name = json.dumps(item.get("name") or "", ensure_ascii=False)
        lines.append(f"  [{item['ref']}] {item.get('role')} {name}" + (f" ({', '.join(extra)})" if extra else ""))
    text = snap.get("text")
    if text:
        lines.append("Text:")
        lines.append(text)
    return "\n".join(lines)
