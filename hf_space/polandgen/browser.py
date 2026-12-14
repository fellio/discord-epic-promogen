#!/usr/bin/env python3
"""Browser-driven part of the proxypoland flow (Turnstile is browser-only).

Signup, e-mail verification and trial activation all sit behind Cloudflare
Turnstile, so they run in a real Chromium through the bundled browser package
(blowser). The HTTP API (api.py) is used for everything that has no captcha.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import config


def _browser_dir() -> Path:
    for env in ("BP_BROWSER_DIR", "BP_BLOWSER_DIR"):
        value = os.environ.get(env, "").strip()
        if value:
            return Path(value).expanduser()
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "browser", here.parent / "blowser",
                      here / "browser", here / "blowser"):
        if candidate.is_dir():
            return candidate
    return here.parent / "browser"


def load_open_browser():
    directory = _browser_dir()
    if directory.is_dir() and str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    try:
        from browser import open_browser
    except ImportError:
        from blowser import open_browser
    return open_browser


CODE_INPUT_JS = """() => !!document.querySelector(
  'input[autocomplete="one-time-code"][maxlength="4"], input[aria-label*="erification" i]')"""

TURNSTILE_TOKEN_JS = """() => {
  try {
    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
      return window.turnstile.getResponse() || '';
    }
  } catch (e) {}
  const el = document.querySelector('[name="cf-turnstile-response"]');
  return el ? (el.value || '') : '';
}"""


def wait_turnstile(b, timeout: float) -> str:
    """Wait until the page's Turnstile widget has produced a token."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            token = b.evaluate(TURNSTILE_TOKEN_JS, world="main") or ""
        except Exception:  # noqa: BLE001 - page still loading
            token = ""
        if token:
            return token
        b.wait(1.0)
    return ""


def signup(b, email: str, password: str, name: str,
           timeout: float | None = None) -> bool:
    """Fill the register form, solve Turnstile and submit.

    Returns True when the verification-code input shows up.
    """
    timeout = timeout or float(config.CFG.get("page_timeout", 60))
    turnstile_timeout = float(config.CFG.get("turnstile_timeout", 120))
    b.goto(config.REGISTER_URL, wait_until="domcontentloaded", timeout=timeout)
    b.wait_for("#email", timeout=timeout)
    b.fill("#name", name)
    b.fill("#email", email)
    b.fill("#password", password)
    try:
        b.fill("#confirmPassword", password)
    except Exception:  # noqa: BLE001 - older layout without the confirmation field
        pass
    print("register form filled; waiting for Turnstile...", flush=True)
    if not wait_turnstile(b, turnstile_timeout):
        print("warning: no Turnstile token appeared; submitting anyway", flush=True)
    b.click("button[type='submit']", timeout=20)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if b.evaluate(CODE_INPUT_JS):
                return True
            error = b.evaluate(
                "() => { const el = document.querySelector('#auth-error');"
                " return el ? el.innerText : ''; }") or ""
        except Exception:  # noqa: BLE001
            error = ""
        if error:
            print(f"register error: {str(error)[:200]}", flush=True)
            return False
        b.wait(1.5)
    return False


def submit_code(b, code: str, timeout: float | None = None) -> bool:
    """Type the 4-digit mail code; the page submits it automatically."""
    timeout = timeout or float(config.CFG.get("page_timeout", 60))
    selector = ('input[autocomplete="one-time-code"][maxlength="4"], '
                'input[aria-label*="erification" i]')
    b.fill(selector, code)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if b.evaluate("() => location.pathname.startsWith('/dashboard')"):
                return True
        except Exception:  # noqa: BLE001
            pass
        b.wait(1.5)
    return False


def activate_trial(b, timeout: float | None = None) -> bool:
    """Press the dashboard trial button once its Turnstile has a token."""
    timeout = timeout or float(config.CFG.get("page_timeout", 60))
    turnstile_timeout = float(config.CFG.get("turnstile_timeout", 120))
    b.goto(config.DASHBOARD_URL, wait_until="domcontentloaded", timeout=timeout)
    b.wait_for("#dashboard-trial", timeout=timeout)
    if not wait_turnstile(b, turnstile_timeout):
        print("warning: no Turnstile token for the trial", flush=True)
    # The button stays disabled until React has the token.
    deadline = time.monotonic() + turnstile_timeout
    while time.monotonic() < deadline:
        try:
            enabled = b.evaluate(
                "() => { const btn = document.querySelector('#dashboard-trial button');"
                " return !!btn && !btn.disabled; }") or False
        except Exception:  # noqa: BLE001
            enabled = False
        if enabled:
            break
        b.wait(2.0)
    else:
        print("warning: the trial button never became enabled", flush=True)
    b.click("#dashboard-trial button", timeout=20)
    deadline = time.monotonic() + timeout * 2
    while time.monotonic() < deadline:
        try:
            entries = b.evaluate(
                "async () => { const r = await fetch('/api/proxies');"
                " return r.ok ? await r.json() : []; }", world="main") or []
        except Exception:  # noqa: BLE001
            entries = []
        if entries:
            return True
        b.wait(3.0)
    return False


def read_proxies(b) -> list[dict]:
    """GET /api/proxies from inside the page (session cookies included)."""
    try:
        return b.evaluate(
            "async () => { const r = await fetch('/api/proxies');"
            " return r.ok ? await r.json() : []; }", world="main") or []
    except Exception:  # noqa: BLE001
        return []


def cookies(b) -> list[dict]:
    try:
        return b.cookies() or []
    except Exception:  # noqa: BLE001
        return []
