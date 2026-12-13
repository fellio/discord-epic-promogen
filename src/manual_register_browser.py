#!/usr/bin/env python3
"""Manual registration in a REAL browser window — no relay, no token replay.

browser opens the genuine Epic register page in the installed Chrome. We fill
DOB -> email -> details, trigger the hCaptcha challenge with one submit click,
and then a HUMAN solves whatever widget/popup appears in that window. After
the solve we click submit again and the page's own Talon SDK builds the
captcha wrapper and POSTs /id/api/account itself — same browser session, same
IP, no token ever leaves the browser. Finally we read the emailed verification
code from the temp mailbox, type it into the page, and record the account.

    python3 manual_register.py   (interactive: proxy / domain / wait prompts)
"""
from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import gen
from capture_captcha import FIT_CHALLENGE_JS, _HCAP_JS, _fill_display_name, _load_browser

LOGS = Path("logs")

CODE_PROBE_JS = """() => {
  const vis = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const inputs = [...document.querySelectorAll('input')].filter(vis);
  const single = inputs.find((i) =>
    (i.autocomplete || '').toLowerCase().includes('one-time-code') ||
    /code|verif/i.test(i.name || '') || i.maxLength === 6);
  const six = inputs.filter((i) => i.maxLength === 1);
  const text = document.body ? document.body.innerText : '';
  return {url: location.href, hasSingle: !!single, sixCount: six.length,
          inbox: /check your inbox|security code|verification code/i.test(text),
          err: /incorrect|invalid code|code.*expired|try again/i.test(text),
          head: text.slice(0, 200)};
}"""

FILL_CODE_JS = """(code) => {
  const vis = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const setVal = (el, v) => {
    const setter = (Object.getOwnPropertyDescriptor(
      Object.getPrototypeOf(el), 'value') || {}).set ||
      (Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value') || {}).set;
    if (setter) setter.call(el, v); else el.value = v;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const inputs = [...document.querySelectorAll('input')].filter(vis);
  const six = inputs.filter((i) => i.maxLength === 1);
  if (six.length >= code.length && six.length >= 4) {
    six.forEach((el, idx) => setVal(el, code[idx] || ''));
    return 'six';
  }
  const single = inputs.find((i) =>
    (i.autocomplete || '').toLowerCase().includes('one-time-code') ||
    /code|verif/i.test(i.name || '') || i.maxLength === 6);
  if (single) { setVal(single, code); return 'single'; }
  return 'none';
}"""


CHALLENGE_OPEN_JS = """() => {
  const frames = [...document.querySelectorAll('iframe')].filter(
    (f) => /(?:[#&?])frame=challenge(?:[&#]|$)/.test(f.src || ''));
  return frames.some((f) => { const r = f.getBoundingClientRect();
    return r.width >= 120 && r.height >= 100 && r.top >= -100 && r.left >= 0; });
}"""


def ask(prompt: str, default: str) -> str:
    value = input(f"{prompt} [{default}]: ").strip()
    return value or default


def shot(b, name: str) -> None:
    try:
        LOGS.mkdir(exist_ok=True)
        b.screenshot(str(LOGS / name))
    except Exception:
        pass


def click_submit(b) -> bool:
    try:
        b.evaluate("() => { const btn = document.querySelector('#btn-submit'); "
                   "if (btn) btn.disabled = false; }")
    except Exception:
        pass
    for sel in ("#btn-submit", "#continue", "button[type='submit']"):
        try:
            b.click(sel, timeout=6.0)
            return True
        except Exception:
            continue
    try:
        b.evaluate("() => { const btn = document.querySelector('#btn-submit') || "
                   "document.querySelector(\"button[type='submit']\"); "
                   "if (btn) btn.click(); }")
        return True
    except Exception:
        return False


def probe(b) -> dict:
    try:
        return b.evaluate(CODE_PROBE_JS) or {}
    except Exception:
        return {}


def wait_for_solve(b, timeout: int) -> str:
    """Wait for the human solve. Returns 'solved' | 'code-step' | 'timeout'."""
    entered = threading.Event()

    def _reader() -> None:
        try:
            input()
            entered.set()
        except (EOFError, KeyboardInterrupt):
            pass

    def arm() -> None:
        threading.Thread(target=_reader, daemon=True).start()

    arm()
    print("\n>>> MANUAL STEP: solve the hCaptcha in the Chrome window now.", flush=True)
    print(">>> When done, press Enter in this terminal (auto-detection also works).", flush=True)
    deadline = time.monotonic() + timeout
    zoomed = False
    saw_popup = False
    while time.monotonic() < deadline:
        p = probe(b)
        if p.get("hasSingle") or (p.get("sixCount") or 0) >= 4 or p.get("inbox"):
            return "code-step"
        try:
            still_open = bool(b.evaluate(CHALLENGE_OPEN_JS))
        except Exception:
            still_open = False
        if still_open and not saw_popup:
            saw_popup = True
            print("hCaptcha popup is open in the Chrome window — solve it there.", flush=True)
            shot(b, "manual_popup.png")
        token_now = ""
        try:
            result = b.evaluate(_HCAP_JS, world="main") or {}
            token_now = result.get("token") or ""
        except Exception:
            pass
        if token_now.startswith("P1_") and not still_open:
            return "solved"
        if entered.is_set():
            if still_open or (not saw_popup and not token_now):
                print("Widget not solved yet (popup open / still loading) — keep waiting.", flush=True)
                entered.clear()
                arm()
                b.wait(1.0)
                continue
            return "solved"
        try:
            fit = b.evaluate(FIT_CHALLENGE_JS) or ""
            if fit.startswith("zoom") and not zoomed:
                print("Challenge is taller than the window — scaled down so controls stay visible.", flush=True)
                zoomed = True
        except Exception:
            pass
        b.wait(1.5)
    return "timeout"


def finish_with_code(b, mail: gen.TempMail, mailbox: dict) -> bool:
    """Read the emailed code, type it into the page, submit. Up to 3 codes."""
    tried: set[str] = set()
    for attempt in range(3):
        code = mail.wait_code(mailbox["address"], mailbox["token"], timeout=240, tried=tried)
        tried.add(code)
        print(f"verification code received ({gen.mask_token(code)}), filling it in", flush=True)
        how = b.evaluate(FILL_CODE_JS, code) or "none"
        print(f"code filled via: {how}", flush=True)
        if how == "none":
            shot(b, "manual_code_notfound.png")
            print("ERROR: no code input found on the page; screenshot saved.", file=sys.stderr)
            return False
        b.wait(0.8)
        click_submit(b)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            p = probe(b)
            has_code = p.get("hasSingle") or (p.get("sixCount") or 0) >= 4
            if not has_code and not p.get("inbox"):
                return True  # code step gone, no error seen -> accepted
            if p.get("err"):
                print("code rejected by the page; waiting for a fresh code", flush=True)
                break
            b.wait(1.5)
        else:
            return False
    return False


def run_manual(proxy: str, domain_choice: str, wait_s: int) -> int:
    """Mode 4 body (also used by capture_captcha.py --manual / mode 4)."""

    cfg = gen.Config(proxy=proxy, country=os.environ.get("EPIC_COUNTRY", "US"))
    mail = gen.TempMail(cfg.mail_base, cfg.mail_api_key)
    domains = mail.health().get("addressDomains") or []
    if domain_choice.lower() != "auto":
        domain = domain_choice
    elif "gmo.cc.cd" in domains:
        domain = "gmo.cc.cd"
    else:
        domain = random.choice(domains) if domains else ""
    mailbox = mail.create(domain or None)
    first, last = gen.rand_name(), gen.rand_name()
    password = gen.rand_password()
    ident = {"email": mailbox["address"], "password": password,
             "first_name": first, "last_name": last}
    print(f"mailbox: {gen.mask_email(ident['email'])} (domain={domain or 'random'})", flush=True)

    try:
        open_browser = _load_browser()
    except ImportError as exc:
        print(f"ERROR: browser not importable: {exc}", file=sys.stderr)
        return 2

    client = gen.EpicClient(cfg)  # only for the register URL; no bootstrap/HTTP
    month = int(cfg.dob.split("-")[1])
    created = None
    # NOTE: never pass locale= to browser (blanks hCaptcha iframes; see capture_captcha).
    with open_browser(headless=False, proxy=proxy or None, profile="temp",
                      window=(1280, 900)) as b:
        b.goto(client.register_url, wait_until="domcontentloaded", timeout=90.0)
        b.wait_for(text="Enter your date of birth", timeout=60.0)
        b.click("#month", timeout=10.0)
        b.wait(0.4)
        b.click(f"#month-option-{month - 1}", timeout=10.0)
        b.fill("#day", cfg.dob.split("-")[2])
        b.fill("#year", cfg.dob.split("-")[0])
        b.click("#continue", timeout=10.0)
        b.wait_for("input[name='email']", timeout=45.0)
        b.fill("input[name='email']", ident["email"])
        b.click("#continue, button[type='submit']", timeout=10.0)
        b.wait_for("input[name='name']", timeout=45.0)
        b.fill("input[name='name']", first)
        b.fill("input[name='lastName']", last)
        b.fill("input[name='password']", password)
        display_name = _fill_display_name(b)
        ident["display_name"] = display_name
        if b.evaluate("() => !!document.querySelector(\"input[name='tos']\")"):
            try:
                b.click("input[name='tos']", timeout=8.0)
            except Exception:
                pass
        print(f"identity filled: {first} {last} / {display_name} <{ident['email']}>", flush=True)
        shot(b, "manual_details.png")

        # Auto-press Continue (submit) to bring up the hCaptcha widget/popup.
        print("Pressing Continue to bring up the hCaptcha widget...", flush=True)
        click_submit(b)
        b.wait(2.0)
        shot(b, "manual_challenge.png")

        state = ""
        for _attempt in range(3):
            state = wait_for_solve(b, wait_s)
            if state != "solved":
                break
            # Real submit: page Talon builds the wrapper from the solved widget.
            print("Solve detected — pressing Continue again (browser submits itself)...", flush=True)
            if not click_submit(b):
                print("ERROR: submit button not found after solve", file=sys.stderr)
                return 1
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                p = probe(b)
                if p.get("hasSingle") or (p.get("sixCount") or 0) >= 4 or p.get("inbox"):
                    state = "code-step"
                    break
                try:
                    if b.evaluate(CHALLENGE_OPEN_JS):
                        break  # popup reopened (solve rejected) -> wait again
                except Exception:
                    pass
                b.wait(1.5)
            shot(b, "manual_after_submit.png")
            if state == "code-step":
                break
            print("No verification step yet (popup reopened?) — waiting for the next solve...", flush=True)

        if state == "timeout":
            shot(b, "manual_timeout.png")
            print("ERROR: timed out waiting for the manual solve. Screenshot: logs/manual_timeout.png", file=sys.stderr)
            return 1

        if state == "code-step":
            created = finish_with_code(b, mail, mailbox)
            shot(b, "manual_final.png")
        else:
            shot(b, "manual_final.png")
            p = probe(b)
            print(f"no verification step appeared; page head: {str(p.get('head'))[:160]}", flush=True)
            created = False

    record = {**ident, "country": cfg.country, "source": "manual-browser",
              "created": created, "ts": datetime.now(timezone.utc).isoformat()}
    with open("accounts.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"\nrecorded to accounts.jsonl: created={created}")
    return 0 if created else 1


def main() -> int:
    gen.load_dotenv()
    print("=== Epic manual registration (real browser, no relay) ===\n")
    proxy = ask("Proxy URL (Enter = .env value; 'none' = direct)",
                os.environ.get("EPIC_PROXY", ""))
    if proxy.lower() == "none":
        proxy = ""
    domain_choice = ask("Mail domain (Enter = auto, gmo.cc.cd preferred)", "auto")
    try:
        wait_s = max(30, int(ask("Captcha wait seconds", "300")))
    except ValueError:
        print("ERROR: wait seconds must be a number")
        return 2
    return run_manual(proxy, domain_choice, wait_s)

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
