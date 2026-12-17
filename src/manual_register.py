#!/usr/bin/env python3
"""Mode 4: manual solve in a real browser, then pure-HTTP continuation.

Flow:
  1. browser opens the genuine Epic register page (installed Chrome). We fill
     DOB -> email -> details and auto-press Continue to bring up the hCaptcha
     widget/popup. A HUMAN solves the popup in that window.
  2. The browser submits itself (its own Talon wrapper) until Epic shows the
     email verification-code step (= first POST accepted, code emailed).
  3. The browser is CLOSED. Everything after that is pure HTTP via gen.py's
     EpicClient: bootstrap -> email verify (code from temp mail) -> final
     account POST -> store login -> Discord quick-purchase -> promo add-to-
     cart -> wait for the promo-code email -> webhook.

The previous all-browser variant is preserved in manual_register_browser.py
(capture_captcha mode 5). No relay, no token replay anywhere.

    python3 manual_register.py        (standalone, interactive)
    python3 capture_captcha.py        (Mode: 4)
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
import nonecap_status
import proxy_pool
from capture_captcha import (FIT_CHALLENGE_JS, _HCAP_JS, _fill_display_name, _load_browser,
                             _nonecap_args, _nonecap_executable, advance_nonecap_key,
                             nonecap_ext_dir, nonecap_rotate_serial)

# Every Epic 429 rotates the proxy (mobile-IP rotation when available).
gen.ON_429 = proxy_pool.rotate_ip_or_fail

LOGS = Path("logs")
DATA = Path("data")  # runtime results; gitignored
# Record/output files are appended from worker threads in batch mode.
RECORD_LOCK = threading.Lock()

def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)

def _append_record(record: dict) -> None:
    """Append accounts.jsonl, promo.txt and accounts.txt under one lock.

    promo.txt:       one promo redeem link per line.
    accounts.txt:    mail:password:mail_token per line.
    """
    line = json.dumps(record, ensure_ascii=False) + "\n"
    promo_email = record.get("promo_email") or {}
    promo = (promo_email.get("code") or "").strip()
    email = (record.get("email") or "").strip()
    password = (record.get("password") or "").strip()
    token = (record.get("mail_token") or "").strip()
    with RECORD_LOCK:
        _append_line(DATA / "accounts.jsonl", line)
        if promo:
            _append_line(DATA / "promo.txt", promo + "\n")
        if email and password and token:
            _append_line(DATA / "accounts.txt", f"{email}:{password}:{token}\n")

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
    _prune_logs()


def _prune_logs(keep: int = 300) -> None:
    """Keep logs/ bounded: a 24/7 run writes ~7 screenshots per account."""
    try:
        shots = sorted(LOGS.glob("*.png"), key=lambda p: p.stat().st_mtime)
        for old in shots[:-keep]:
            old.unlink(missing_ok=True)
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


def click_when_enabled(b, selector: str, timeout: float = 20.0) -> bool:
    """Wait until the button is enabled, then click it (Epic gates steps)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            enabled = b.evaluate(
                f"() => {{ const el = document.querySelector({selector!r}); "
                "return !!el && !el.disabled; }}")
        except Exception:
            enabled = False
        if enabled:
            try:
                b.click(selector, timeout=8.0)
                return True
            except Exception:
                pass
        b.wait(0.7)
    return click_submit(b)


RESET_HCAPTCHA_JS = """() => {
  try {
    const h = window.hcaptcha;
    if (h && typeof h.reset === 'function') { h.reset(); return 'reset'; }
  } catch (e) {}
  return 'no';
}"""

def reset_hcaptcha(b) -> bool:
    """Force a fresh hCaptcha challenge after Epic rejects the last response."""
    try:
        return b.evaluate(RESET_HCAPTCHA_JS, world="main") == "reset"
    except Exception:
        return False

# Seconds to wait for the hCaptcha widget before moving on: it normally never
# appears, so waiting is only a backup for when it does.
NO_WIDGET_GRACE = 20.0

# Chromium network errors that mean the proxy itself is unusable (no tunnel),
# not the target site: retrying the same browser/proxy can only waste time.
PROXY_DEAD_HINTS = ("err_proxy_connection_failed", "err_tunnel_connection_failed",
                    "err_proxy_auth_required", "err_proxy_auth_unavailable",
                    "err_mandatory_proxy_redirect")

RETRYABLE_HINTS = ("invalid response", "incorrect response", "captcha_invalid",
                   "captcha", " 401", " 403", " 408", " 429", " 500", " 502", " 503",
                   " 504", "timed out", "timeout", "connection", "cloudflare", "sso")

def retryable(exc: BaseException) -> bool:
    low = str(exc).lower()
    return any(hint in low for hint in RETRYABLE_HINTS)

def with_retries(label: str, fn, attempts: int = 3, delay: float = 3.0,
                 before_retry=None):
    """Run fn(); retry transient failures (invalid response, CF, timeouts)."""
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - retried only when transient
            last = exc
            if attempt == attempts or not retryable(exc):
                raise
            gen.log(f"{label} failed ({str(exc)[:140]}); retrying "
                    f"({attempt}/{attempts - 1})")
            time.sleep(delay)
            if before_retry is not None:
                try:
                    before_retry()
                except Exception as prep_exc:  # noqa: BLE001
                    gen.log(f"retry preparation failed: {str(prep_exc)[:140]}")
    raise last  # pragma: no cover - loop always returns or raises

def probe(b) -> dict:
    try:
        return b.evaluate(CODE_PROBE_JS) or {}
    except Exception:
        return {}


CAPTCHA_INIT_FAILED_JS = """() => 
  /Failed to initialize CAPTCHA/i.test(document.body ? document.body.innerText : '')"""


HCAPTCHA_DIAG_JS = """() => {
  const frames = [...document.querySelectorAll('iframe')].slice(0, 10).map((f) => {
    const r = f.getBoundingClientRect();
    return {src: (f.src || '').slice(0, 120), w: Math.round(r.width), h: Math.round(r.height)};
  });
  return {title: document.title || '', ncPage: !!window.__ncPage,
          ncDom: !!document.querySelector('[class*="nc-pill"],[class*="nc-cursor"]'),
          ncPill: (document.querySelector('.nc-pill')?.textContent || '').slice(0, 140),
          frames};
}"""


CHECKBOX_POINT_JS = """() => {
  const f = [...document.querySelectorAll('iframe')].find(
    (el) => /frame=checkbox/.test(el.src || ''));
  if (!f) return null;
  const r = f.getBoundingClientRect();
  if (r.width < 100 || r.height < 30) return null;
  return {x: r.left + 24, y: r.top + r.height / 2};
}"""


def click_hcaptcha_checkbox(b) -> bool:
    """Trusted-mouse click on the hCaptcha checkbox (extension-dead fallback)."""
    try:
        point = b.evaluate(CHECKBOX_POINT_JS) or {}
        if not point.get("x"):
            return False
        b.click(x=float(point["x"]), y=float(point["y"]))
        return True
    except Exception:
        return False


def hcaptcha_diag(b) -> dict:
    """Best-effort diagnostics for unattended (HF Space) hCaptcha failures.

    Reports whether NoneCap's page hook (window.__ncPage) and cursor DOM are
    present, plus the iframe inventory — enough to tell 'extension never
    ran' apart from 'extension ran but could not solve the challenge'.
    """
    diag: dict = {}
    try:
        diag.update(b.evaluate(HCAPTCHA_DIAG_JS) or {})
    except Exception:
        pass
    try:
        result = b.evaluate(_HCAP_JS, world="main") or {}
        diag["token_len"] = len(result.get("token") or "")
    except Exception:
        diag["token_len"] = -1
    return diag


def wait_for_solve(b, timeout: int, auto: bool = False,
                   nonecap_dir: Path | None = None,
                   cred_serial: int | None = None) -> str:
    """Wait for the solve. Returns 'solved' | 'code-step' | 'next-step' | 'timeout'.

    The hCaptcha widget usually never appears (the register POST goes straight
    to the code step); this is only a backup for when it does. With `auto`
    (NoneCap extension loaded) the widget solves itself, so no human input is
    needed; the human can still solve it by hand.
    """
    entered = threading.Event()

    def _reader() -> None:
        try:
            input()
            entered.set()
        except (EOFError, KeyboardInterrupt):
            pass

    def arm() -> None:
        if not sys.stdin.isatty():
            return  # headless (HF Space): no keyboard, don't leak reader threads
        threading.Thread(target=_reader, daemon=True).start()

    arm()
    if auto:
        print("\n>>> NoneCap extension is loaded: leaving the hCaptcha to solve itself "
              "(you can also solve it by hand).", flush=True)
    else:
        print("\n>>> MANUAL STEP: solve the hCaptcha in the Chrome window now.", flush=True)
        print(">>> When done, press Enter in this terminal (auto-detection also works).", flush=True)
    start = time.monotonic()
    deadline = start + timeout
    zoomed = False
    saw_popup = False
    init_resets = 0
    # Backup only: normally the widget never appears (the register POST goes
    # straight to the verification-code step). If it DOES appear, keep waiting
    # for it to settle, then return 'next-step' so the caller can submit again.
    appeared_at: float | None = None
    last_heartbeat = start
    last_reset_at = start
    last_init_reset_at = start
    last_probe_at = start
    next_probe = 12.0
    proxy_reported = False
    no_cred_probes = 0
    while time.monotonic() < deadline:
        p = probe(b)
        if p.get("hasSingle") or (p.get("sixCount") or 0) >= 4 or p.get("inbox"):
            return "code-step"
        try:
            still_open = bool(b.evaluate(CHALLENGE_OPEN_JS))
        except Exception:
            still_open = False
        token_now = ""
        try:
            result = b.evaluate(_HCAP_JS, world="main") or {}
            token_now = result.get("token") or ""
        except Exception:
            pass
        widget_present = still_open or bool(token_now)
        if widget_present and appeared_at is None:
            appeared_at = time.monotonic()
        if still_open and not saw_popup:
            saw_popup = True
            print("hCaptcha popup appeared (backup path) — solve it in the Chrome window "
                  "if it stays open.", flush=True)
            shot(b, "manual_popup.png")
        if appeared_at is not None and not still_open and not token_now:
            # Widget came and went without a token: let the caller submit again.
            print("hCaptcha widget closed without a token; re-submitting.", flush=True)
            return "next-step"
        # A non-empty response token means hCaptcha has solved the widget.
        # The challenge iframe can linger open after the token is issued;
        # waiting for it to close used to burn ~2 minutes until the token
        # expired, then reset the widget and start the cycle over.
        if token_now:
            return "solved"
        # Unattended diagnostics + recovery: log state every 30s, and if the
        # popup stays open with no token for 45s (extension idle or
        # stuck on an unsolvable challenge), reset the widget and resubmit
        # so a fresh challenge gets a chance instead of burning the timeout.
        now = time.monotonic()
        # Epic shows "Failed to initialize CAPTCHA" when the widget never
        # comes up (bad exit IP / captcha assets unreachable). Waiting the
        # full grace period wastes minutes; reset + resubmit promptly.
        try:
            init_failed = bool(b.evaluate(CAPTCHA_INIT_FAILED_JS))
        except Exception:
            init_failed = False
        if init_failed and init_resets < 3 and now - last_init_reset_at >= 15.0:
            init_resets += 1
            last_init_reset_at = now
            print("[hcaptcha] 'Failed to initialize CAPTCHA' on page; "
                  "resetting widget and resubmitting", flush=True)
            shot(b, "manual_captcha_init_failed.png")
            if reset_hcaptcha(b):
                b.wait(1.5)
            click_submit(b)
            b.wait(2.0)
            continue
        if now - last_heartbeat >= 30.0 and appeared_at is not None:
            last_heartbeat = now
            diag = hcaptcha_diag(b)
            print(f"[hcaptcha] t={now - start:.0f}s open={still_open} "
                  f"token_len={diag.get('token_len')} ncPage={diag.get('ncPage')} "
                  f"ncDom={diag.get('ncDom')} title={str(diag.get('title'))[:60]!r} "
                  f"frames={[(f.get('w'), f.get('h')) for f in diag.get('frames', [])]}", flush=True)
        # Ask the extension for its own state early (and independently of the
        # widget): with no free quota/registration on this exit IP the account
        # can never solve, so abort in ~12s instead of 4 x CAPTCHA_WAIT.
        if nonecap_dir is not None and now - last_probe_at >= next_probe:
            last_probe_at = now
            next_probe = 30.0
            nc = nonecap_status.probe(b, nonecap_dir)
            adv = nonecap_status.advice(nc)
            if adv["fatal"]:
                print(f"[hcaptcha] NoneCap cannot solve: {adv['reason']}", flush=True)
                if adv["advance_key"]:
                    advance_nonecap_key(adv["reason"], expected_serial=cred_serial)
                if adv["rotate_proxy"]:
                    proxy_pool.rotate_ip_or_fail(adv["reason"])
                return "nocredits"
            if adv["rotate_proxy"] and not proxy_reported:
                # Near-quota, not fatal: the account may still solve, but the
                # next account must start on a different exit. Report once.
                proxy_reported = True
                proxy_pool.rotate_ip_or_fail(adv["reason"])
            if nc.get("ok") and not nc.get("registered") and nc.get("freeRemaining") is None:
                # The extension has neither a key nor a free registration on
                # this exit, so it cannot solve - two probes in a row is
                # enough evidence, don't burn the whole captcha timeout.
                no_cred_probes += 1
                if no_cred_probes >= 2:
                    print("[hcaptcha] NoneCap has no key and no free registration "
                          "on this exit - aborting account", flush=True)
                    proxy_pool.rotate_ip_or_fail("NoneCap has no credential on this exit")
                    return "nocredits"
            else:
                no_cred_probes = 0
        # First reset after 45s, later ones every 60s (some image/drag
        # challenges legitimately need longer; don't interrupt mid-solve).
        reset_gap = 45.0 if last_reset_at == start else 60.0
        if (auto and still_open and not token_now and appeared_at is not None
                and now - appeared_at >= 45.0 and now - last_reset_at >= reset_gap):
            last_reset_at = now
            diag = hcaptcha_diag(b)
            print(f"[hcaptcha] no token after {now - appeared_at:.0f}s "
                  f"(ncPage={diag.get('ncPage')}); resetting widget and resubmitting", flush=True)
            if click_hcaptcha_checkbox(b):
                print("[hcaptcha] clicked the checkbox directly (NoneCap may be inactive)", flush=True)
                b.wait(2.0)
                continue
            if reset_hcaptcha(b):
                b.wait(1.5)
                click_submit(b)
                b.wait(2.0)
        if entered.is_set():
            if appeared_at is None:
                # No widget at all: nothing to solve; let the caller submit again.
                return "next-step"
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
        if appeared_at is None and time.monotonic() - start > NO_WIDGET_GRACE:
            # Widget never showed up: don't block for the full timeout.
            return "next-step"
        b.wait(1.5)
    print(f"[hcaptcha] timeout diagnostics: {hcaptcha_diag(b)}", flush=True)
    return "timeout"


STORE_CLAIM_JS = """async (cfg) => {
  const out = {actions: [], error: null, steps: []};
  const csrfM = document.cookie.match(/(?:^|; )egs-csrf=([^;]*)/);
  const csrf = csrfM ? decodeURIComponent(csrfM[1]) : null;
  const api = async (path, body) => {
    const headers = {'content-type': 'application/json'};
    if (csrf) headers['x-csrf-token'] = csrf;
    if (window.crypto && crypto.randomUUID) headers['x-epic-correlation-id'] = crypto.randomUUID();
    const r = await fetch(path, {method: 'POST', credentials: 'include',
                                 headers: headers, body: JSON.stringify(body)});
    let text = '';
    try { text = await r.text(); } catch (e) {}
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch (e) {}
    return {status: r.status, json: json, text: String(text || '').slice(0, 300)};
  };
  try {
    const {offers, sandboxId, country, locale} = cfg;
    // Price validation (free CLAIMs only), mirroring gen.EpicClient.claim_offers
    // exactly: one bulk-pricing call per offer WITH locale, and the price
    // object nested under pricing[sandbox:offer].price. (The previous JS sent
    // all offers without locale -> HTTP 400, and read type/rawPrice off the
    // wrapper instead of .price, always reporting "{}".)
    for (const offerId of offers) {
      const pricing = await api('/proxy/api/purchase/bulk-pricing', {
        country: country, locale: locale,
        offers: [{offerId: offerId, sandboxId: sandboxId}]});
      out.steps.push('pricing:' + pricing.status);
      if (pricing.status !== 200) {
        throw new Error('bulk-pricing failed ' + offerId + ' HTTP ' + pricing.status +
                        ': ' + (pricing.text || JSON.stringify(pricing.json)).slice(0, 300));
      }
      const entry = ((pricing.json || {}).pricing || {})[sandboxId + ':' + offerId] || {};
      const pr = entry.price || entry;
      if (pr.type !== 'CLAIM' || !(pr.rawPrice === 0 || pr.rawPrice === '0' || pr.rawPrice === 0.0)) {
        throw new Error('refusing non-free offer ' + offerId + ': ' + JSON.stringify(pr));
      }
    }
    const entitlements = async (offerId) => {
      const r = await api('/proxy/api/purchase/offer-entitlements', {
        offers: [{offerId: offerId, sandboxId: sandboxId}]});
      const res = (r.json || {}).results || [];
      return res.length ? (res[0].status || '') : '';
    };
    const quickBuy = async (offerId) => {
      const r = await api('/proxy/api/purchase/quick-purchase', {
        country: country,
        lineOffers: [{offerId: offerId, namespace: sandboxId}],
        salesChannel: 'MacOS-Store-EGSWebV2'});
      if (r.status !== 200 || !r.json || r.json.quickPurchaseStatus !== 'SUCCESS') {
        throw new Error('quick-purchase failed ' + offerId + ' HTTP ' + r.status +
                        ': ' + JSON.stringify(r.json).slice(0, 300));
      }
      return (r.json || {}).transactionId || '';
    };
    // 1) quick-purchase every offer except the last (Discord first).
    for (const offerId of offers.slice(0, -1)) {
      if ((await entitlements(offerId)) === 'OWNED') {
        out.steps.push('owned:' + offerId); continue;
      }
      const tx = await quickBuy(offerId);
      out.actions.push({offerId: offerId, action: 'quick_purchase', transactionId: tx});
      out.steps.push('bought:' + offerId);
    }
    // 2) promo (last offer) into the cart, then 3) quick-purchase it too.
    const promo = offers[offers.length - 1];
    const cart = await api('/proxy/api/cart', {offerId: promo, sandboxId: sandboxId});
    out.steps.push('cart:' + cart.status);
    if (cart.status !== 200 && cart.status !== 201) {
      throw new Error('cart add failed HTTP ' + cart.status + ': ' + JSON.stringify(cart.json).slice(0, 300));
    }
    out.actions.push({offerId: promo, action: 'add_to_cart',
                      cartItemId: (cart.json || {}).id || '',
                      quantity: (cart.json || {}).quantity || 1});
    if ((await entitlements(promo)) === 'OWNED') {
      out.steps.push('owned:' + promo);
    } else {
      const tx = await quickBuy(promo);
      out.actions.push({offerId: promo, action: 'quick_purchase', transactionId: tx});
      out.steps.push('bought:' + promo);
    }
  } catch (e) {
    out.error = String(e && e.message ? e.message : e).slice(0, 500);
  }
  return out;
}"""


def browser_store_claim(client: "gen.EpicClient", cfg: "gen.Config", actions: list) -> list:
    """Fallback: establish the store session and claim offers INSIDE a real
    browser (in-page fetch), then merge its cookies back into the HTTP jar.

    The pure-HTTP path keeps failing on the store zone: cf_clearance minted
    by the solver browser is rejected for the curl client (TLS/HTTP2
    fingerprint coherence), so auth/login 403s forever. Executing the same
    API calls from the PDP page origin with the browser's own fingerprint
    and the injected SSO session cookies sidesteps the transfer problem.
    """
    open_browser = _load_browser()
    ext_args = _nonecap_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0 and "--no-sandbox" not in ext_args:
        ext_args = [*ext_args, "--no-sandbox"]
    launch_kwargs: dict = {"headless": False, "proxy": cfg.proxy or None,
                           "profile": "temp", "window": (1280, 900), "args": ext_args}
    executable = _nonecap_executable()
    if executable:
        launch_kwargs["executable"] = executable

    jar_cookies: list[dict] = []
    jar = getattr(client.sess.cookies, "jar", None)
    source = list(jar) if jar is not None else list(client.sess.cookies)
    for c in source:
        if c.name == "EPIC_AUTH_SKIP":
            continue  # would make the store skip SSO in this browser too
        item = {"name": c.name, "value": c.value,
                "domain": c.domain or ".epicgames.com", "path": c.path or "/"}
        try:
            if c.expires:
                item["expires"] = float(c.expires)
        except Exception:
            pass
        jar_cookies.append(item)
    print(f"browser store claim: launching browser with {len(jar_cookies)} session cookies", flush=True)
    # Establishing the store session requires the /auth/login chain (SSO ->
    # callback mints the store cookie). Loading the PDP directly only renders
    # the guest page (and plants EPIC_AUTH_SKIP), so navigate to auth first.
    from urllib.parse import quote as _quote
    _return_path = _quote(f"{gen.PDP_PATH}?purchaseIntentId={gen.SANDBOX_ID}|{cfg.offers[-1]}"
                          f"&lang={cfg.locale}", safe="")
    auth_url = f"{gen.STORE}/auth/login?returnPath={_return_path}&clientId={gen.CLIENT_ID}&prompt=none"
    with open_browser(**launch_kwargs) as b:
        if jar_cookies:
            b.set_cookies(jar_cookies)
        result = {}
        for nav_round in range(2):
            b.goto(auth_url if nav_round == 0 else client.purchase_intent_url,
                   wait_until="domcontentloaded", timeout=60.0)
            # Let the auth redirect chain + any CF interstitial settle.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    title = b.evaluate("() => document.title") or ""
                    ready = b.evaluate("() => document.readyState") or ""
                except Exception:
                    title, ready = "", ""
                names = [c.get("name") for c in (b.cookies() or [])]
                if ("cf_clearance" in names and "Just a moment" not in title
                        and ready != "loading"):
                    break
                b.wait(2.0)
            # Let CSS/JS settle before screenshotting/evaluating: through a
            # slow proxy the snapshot otherwise catches the mid-render page
            # (e.g. the PDP loading spinner at natural SVG size, no CSS yet).
            b.wait(3.0)
            try:
                final_url = b.evaluate("() => location.href") or ""
            except Exception:
                final_url = ""
            store_names = sorted({c.get("name") for c in (b.cookies() or [])
                                  if "store" in (c.get("domain") or "")})
            print(f"browser store claim round {nav_round + 1}: url={str(final_url)[:140]} "
                  f"title={title!r} store_cookies={store_names}", flush=True)
            shot(b, f"manual_store_claim_before{nav_round + 1}.png")
            result = b.evaluate(STORE_CLAIM_JS, {"offers": list(cfg.offers),
                                                 "sandboxId": gen.SANDBOX_ID,
                                                 "country": cfg.country,
                                                 "locale": cfg.locale}) or {}
            print(f"browser store claim steps: {result.get('steps')}", flush=True)
            if not result.get("error") and not result.get("steps"):
                result["error"] = "empty result from in-page claim (page navigated away?)"
            if not result.get("error"):
                break
            # e.g. pricing 401 (session not established): one more pass via
            # the PDP (which now sits behind the auth chain attempt) and retry.
            gen.log(f"browser store claim round {nav_round + 1} error: {result.get('error')}")
        print(f"browser store claim steps: {result.get('steps')}", flush=True)
        if result.get("error"):
            shot(b, "manual_store_claim_error.png")
            raise gen.EpicError(f"browser store claim failed: {result['error']}")
        done_actions = list(actions or []) + list(result.get("actions") or [])
        # Merge browser cookies (store session, cf_clearance, egs-csrf) back.
        for c in b.cookies() or []:
            if not c.get("name"):
                continue
            try:
                gen.set_cookie(client.sess, c["name"], c.get("value", ""),
                               c.get("domain") or ".epicgames.com")
            except Exception:
                pass
        client._drop_cookies("EPIC_AUTH_SKIP")
        return done_actions


def _deliver_promo_async(mail: gen.TempMail, mailbox: dict, seen_ids: set,
                         cfg: gen.Config, record: dict,
                         promo_webhook_url: str) -> None:
    """Wait for the promo email after the account loop has moved on.

    Runs in a daemon thread so the next account can start as soon as the
    purchase is claimed (the promo mail arrives 5-10 minutes later and used to
    block the loop for up to webhook_timeout). The record passed in is a copy:
    the accounts.jsonl line is already written and must not gain a promo after
    the fact, or the batch loop would post it to the webhook a second time.
    """
    try:
        msg = mail.wait_for_message(mailbox["address"], mailbox["token"],
                                    exclude_ids=seen_ids, timeout=cfg.webhook_timeout,
                                    interval=cfg.webhook_poll)
    except Exception as exc:  # noqa: BLE001 - background thread; just log
        gen.log(f"background promo wait failed: {str(exc)[:160]}")
        return
    if not msg:
        gen.log("warning: no promo email within webhook_timeout (background)")
        return
    promo = gen.extract_promo_code(msg)
    record["promo_email"] = {"subject": msg.get("subject"), "code": promo,
                             "from": msg.get("from")}
    try:
        if cfg.webhook_url:
            gen.post_webhook(cfg.webhook_url, gen.build_webhook_payload(msg, record))
            gen.log(f"promo email forwarded to webhook (background): "
                    f"subject={msg.get('subject')!r}")
        else:
            gen.log(f"promo email recorded (background): subject={msg.get('subject')!r}")
    except Exception as exc:  # noqa: BLE001 - claimed; don't lose the promo link
        gen.log(f"warning: promo webhook failed in background ({str(exc)[:160]})")
    if promo:
        with RECORD_LOCK:
            _append_line(DATA / "promo.txt", promo + "\n")
        if promo_webhook_url:
            try:
                gen.post_webhook(promo_webhook_url,
                                 {"embeds": [{"description": promo, "color": 0x5865F2}],
                                  "allowed_mentions": {"parse": []}})
            except Exception as exc:  # noqa: BLE001
                gen.log(f"warning: promo-only webhook failed ({str(exc)[:160]})")


def http_continue(cfg: gen.Config, identity: dict, mail: gen.TempMail,
                  mailbox: dict, domain: str, register_only: bool,
                  cookies: list | None = None, browser_ua: str = "",
                  browser_hints: dict | None = None,
                  promo_wait_async: bool = False,
                  promo_webhook_url: str = "") -> tuple[dict, bool]:
    """Pure-HTTP continuation after the browser is closed.

    bootstrap -> email verify -> final account POST -> store login ->
    Discord purchase + promo cart -> promo email webhook.
    Returns (record, ok).
    """
    record: dict = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "email": identity["email"],
        "password": identity["password"],
        "display_name": identity["display_name"],
        "first_name": identity["first_name"],
        "last_name": identity["last_name"],
        "country": cfg.country,
        "date_of_birth": cfg.dob,
        "mail_token": mailbox["token"],
        "mail_domain": domain,
        "source": "manual-browser+http",
        "actions": [],
        "status": "browser-registered",
    }
    client = None
    bootstrapped = False
    last_exc: Exception | None = None
    rotated = False
    for attempt in range(3):
        try:
            client = gen.EpicClient(cfg)
            gen.attach_browser_cf_solver(client)
            if browser_ua:
                # Imported cf_clearance/cookies are bound to the browser UA:
                # send the same UA over HTTP or CF re-challenges every call.
                client.ua = browser_ua
            if browser_hints:
                # Matching sec-ch-ua* from the same browser: the hardcoded
                # macOS/Chrome158 hints contradict a Linux Chromium UA.
                client.browser_hints = browser_hints
            client.bootstrap()
            bootstrapped = True
            break
        except Exception as exc:  # noqa: BLE001 - CF 403s rotate with the proxy IP
            last_exc = exc
            gen.log(f"bootstrap attempt {attempt + 1} failed: {str(exc)[:160]}; retrying")
            if not rotated:  # one fresh exit IP per account, then give up
                rotated = True
                fresh = proxy_pool.fresh_proxy(f"bootstrap failed: {str(exc)[:80]}")
                if fresh:
                    old = cfg.proxy
                    cfg.proxy = fresh
                    if cfg.solver_proxy == old:
                        cfg.solver_proxy = fresh
                    gen.log("switched to a fresh proxy; retrying bootstrap")
                    continue
            time.sleep(5)
    if not bootstrapped:
        proxy_pool.report_network_failure(last_exc or Exception("bootstrap failed"),
                                         "bootstrap")
        record["status"] = "http-bootstrap-failed"
        record["error"] = str(last_exc)[:300]
        return record, False
    # The pending verification is bound to the BROWSER session (its XSRF-TOKEN
    # cookie): a fresh HTTP bootstrap alone gets email_not_specified. Import
    # the exported browser cookies so verify/final POST carry the same session.
    imported = 0
    for c in cookies or []:
        name = (c or {}).get("name")
        if not name:
            continue
        try:
            client.sess.cookies.set(
                name, c.get("value", ""),
                domain=c.get("domain") or ".epicgames.com",
                path=c.get("path") or "/")
            imported += 1
        except Exception:  # noqa: BLE001
            pass
    if imported:
        gen.log(f"imported {imported} browser cookies into the HTTP session")
    else:
        gen.log("warning: no browser cookies to import; email verify may fail "
                "with email_not_specified (pending state is session-bound)")
    record["promo"] = {
        "product_url": f"{gen.STORE}{gen.PDP_PATH}",
        "purchase_intent_url": client.purchase_intent_url,
        "register_url": client.register_url,
        "login_url": client.login_url,
        "offer_ids": list(cfg.offers),
        "sandbox_id": gen.SANDBOX_ID,
    }
    try:
        gen.log("HTTP: email verification + final account POST")
        client._finish_registration(identity, mail, mailbox)
        record["status"] = "registered"
        if register_only:
            return record, True
        # Snapshot so the webhook wait only reacts to NEW mail (promo email).
        try:
            seen_ids = {m.get("id") for m in mail.messages(mailbox["address"], mailbox["token"])}
        except Exception:  # noqa: BLE001
            seen_ids = set()
        gen.log("HTTP: store login + Discord purchase + promo cart")
        actions = record["actions"]
        try:
            # Browser FIRST (main path): the store zone keeps rejecting the
            # curl client's CF clearance (TLS/HTTP2 fingerprint mismatch), so
            # let a real browser establish the store session and run the claim
            # fetches itself. HTTP is only the fallback now.
            actions[:] = browser_store_claim(client, cfg, actions)
        except Exception as browser_exc:  # noqa: BLE001 - HTTP fallback below
            proxy_pool.report_network_failure(browser_exc, "browser store claim")
            gen.log(f"browser store claim failed ({str(browser_exc)[:160]}); "
                    "trying the HTTP store/claim path once")
            try:
                client.store_login()
                actions[:] = client.claim_offers(actions)
            except Exception as http_exc:
                proxy_pool.report_network_failure(http_exc, "HTTP store claim")
                raise
        record["status"] = "claimed"
        if promo_wait_async:
            # The promo mail arrives 5-10 min after purchase; waiting for
            # it here would stall the batch. Deliver it in the background
            # so the next account starts immediately.
            threading.Thread(target=_deliver_promo_async,
                             args=(mail, mailbox, seen_ids, cfg, dict(record),
                                   promo_webhook_url),
                             daemon=True).start()
            gen.log("promo email wait moved to the background; "
                    "starting the next account")
        else:
            gen.log(f"HTTP: waiting for promo code email (up to {cfg.webhook_timeout}s)")
            try:
                msg = mail.wait_for_message(mailbox["address"], mailbox["token"],
                                            exclude_ids=seen_ids, timeout=cfg.webhook_timeout,
                                            interval=cfg.webhook_poll)
            except Exception as exc:  # noqa: BLE001 - account is already claimed
                gen.log(f"warning: promo wait failed ({str(exc)[:160]}); "
                        "account stays claimed, promo link not recorded")
                msg = None
            if msg:
                record["promo_email"] = {"subject": msg.get("subject"),
                                         "code": gen.extract_promo_code(msg),
                                         "from": msg.get("from")}
                if cfg.webhook_url:
                    try:
                        gen.post_webhook(cfg.webhook_url, gen.build_webhook_payload(msg, record))
                        gen.log(f"promo email forwarded to webhook: subject={msg.get('subject')!r}")
                    except Exception as exc:  # noqa: BLE001 - account is claimed; don't fail it for the webhook
                        gen.log(f"warning: promo webhook failed ({str(exc)[:160]}); promo link kept in record")
                else:
                    gen.log(f"promo email recorded: subject={msg.get('subject')!r}")
            else:
                record["promo_email"] = None
                gen.log("warning: no promo email within webhook_timeout")
        return record, True
    except Exception as exc:  # noqa: BLE001
        record["error"] = str(exc)[:400]
        gen.log(f"HTTP continuation failed: {record['error']}")
        return record, False


def run_manual(proxy: str, domain_choice: str, wait_s: int,
               register_only: bool = False,
               webhook_timeout: int | None = None,
               promo_wait_async: bool = False,
               promo_webhook_url: str = "") -> int:
    """Mode 4: browser creates the pending account, HTTP finishes everything."""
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

    client = gen.EpicClient(cfg)  # only for the register URL; no bootstrap/HTTP here
    month = int(cfg.dob.split("-")[1])
    browser_ok = False
    browser_cookies: list = []
    browser_ua = ""
    browser_hints: dict | None = None
    # NOTE: never pass locale= to browser (blanks hCaptcha iframes; see capture_captcha).
    ext_args = _nonecap_args()
    ext_browser = _nonecap_executable() if ext_args else None
    launch_kwargs: dict = {"headless": False, "proxy": proxy or None, "profile": "temp",
                           "window": (1280, 900), "args": ext_args}
    if ext_browser:
        launch_kwargs["executable"] = ext_browser
    # Snapshot BEFORE the pre-flight probe: parallel workers that all see the
    # same dead credential must advance it once, not once per worker.
    cred_serial = nonecap_rotate_serial()
    with open_browser(**launch_kwargs) as b:
        # Pre-flight: ask the extension itself whether it can solve here
        # (no key registered / out of free solves / dead key). Saves the whole
        # register + 5-minute captcha cycle on a hopeless exit IP.
        nonecap_dir = nonecap_ext_dir() if ext_args else None
        if nonecap_dir is not None:
            nc = nonecap_status.probe(b, nonecap_dir)
            print(f"nonecap status: { {k: nc.get(k) for k in ('ok','registered','keyKind','freeRemaining','creditsBalance','registerFailure','error')} }",
                  flush=True)
            adv = nonecap_status.advice(nc)
            if adv["fatal"]:
                print(f"ERROR: {adv['reason']} - rotating before registering",
                      file=sys.stderr, flush=True)
                if adv["advance_key"]:
                    advance_nonecap_key(adv["reason"], expected_serial=cred_serial)
                if adv["rotate_proxy"]:
                    proxy_pool.report_failure(adv["reason"])
                return 3
            if adv["rotate_proxy"]:
                gen.log(f"{adv['reason']}; rotating the proxy for the next account")
                proxy_pool.report_failure(adv["reason"])
        # The rotating proxy can hand the browser a dead/slow exit: goto then
        # fails with net::ERR_TIMED_OUT before the page exists at all. Retry
        # the navigation in the same browser (fresh connection = fresh exit)
        # instead of letting the exception kill the account.
        loaded = False
        for load_attempt in range(3):
            try:
                b.goto(client.register_url, wait_until="domcontentloaded", timeout=60.0)
                b.wait_for(text="Enter your date of birth", timeout=45.0)
                loaded = True
                break
            except Exception as exc:  # noqa: BLE001 - NavigationError / timeout / CF deny
                text = str(exc).lower()
                print(f"register page load attempt {load_attempt + 1}/3 failed: "
                      f"{str(exc)[:160]}; retrying", flush=True)
                shot(b, f"manual4_loadfail_{load_attempt + 1}.png")
                if any(hint in text for hint in PROXY_DEAD_HINTS):
                    # Chromium could not open the tunnel through the proxy
                    # (URnetwork edge with its upstream provider offline).
                    # Every retry through the same proxy fails identically;
                    # report and let the caller rotate instead of burning
                    # 3 x 60s per account.
                    proxy_pool.report_failure(f"proxy does not tunnel: {str(exc)[:100]}")
                    print("ERROR: the proxy itself cannot tunnel (CONNECT failed); "
                          "rotating instead of retrying this exit", file=sys.stderr)
                    return 2
                # Diagnose what actually rendered: CF block/challenge page,
                # redirect to login/error, or a slow page that just needs
                # more time. Title+URL+first body text pinpoints it.
                blocked = False
                try:
                    diag = b.evaluate(
                        "() => ({url: location.href, title: document.title, "
                        "state: document.readyState, "
                        "htmlLen: document.documentElement.outerHTML.length, "
                        "bodyChildren: document.body ? document.body.children.length : -1, "
                        "text: (document.body ? document.body.innerText : '').slice(0, 400)})")
                    if isinstance(diag, dict):
                        print(f"  loadfail diag: url={str(diag.get('url', ''))[:160]} "
                              f"title={diag.get('title')!r} state={diag.get('state')} "
                              f"htmlLen={diag.get('htmlLen')} bodyChildren={diag.get('bodyChildren')} "
                              f"text={str(diag.get('text', ''))[:300]!r}",
                              flush=True)
                        text = str(diag.get("text", "")).lower()
                        blocked = ("access denied" in text
                                   or "request has been blocked" in text)
                except Exception:
                    pass
                if blocked:
                    # Epic denied this exit IP outright: retrying the same
                    # proxy cannot help. Rotate now and let the caller retry
                    # the account on the fresh IP.
                    fresh = proxy_pool.fresh_proxy("Epic access denied (blocked exit IP)")
                    print("ERROR: Epic blocked this exit IP"
                          + ("; rotated proxy - retrying the account" if fresh
                             else "; could not rotate the proxy")
                          + ". Screenshot: logs/manual4_loadfail.png", file=sys.stderr)
                    return 3 if fresh else 2
                b.wait(3.0)
        if not loaded:
            shot(b, "manual4_loadfail.png")
            proxy_pool.report_failure("register page did not load (dead/slow proxy exit?)")
            print("ERROR: register page did not load after 3 attempts (dead proxy exit / "
                  "Cloudflare access denied on this exit IP is the usual cause). "
                  "Screenshot: logs/manual4_loadfail.png.", file=sys.stderr)
            return 2
        b.click("#month", timeout=10.0)
        b.wait(0.4)
        b.click(f"#month-option-{month - 1}", timeout=10.0)
        b.fill("#day", cfg.dob.split("-")[2])
        b.fill("#year", cfg.dob.split("-")[0])
        click_when_enabled(b, "#continue")
        b.wait_for("input[name='email']", timeout=45.0)
        b.fill("input[name='email']", ident["email"])
        click_when_enabled(b, "#continue, button[type='submit']")
        b.wait_for("input[name='name']", timeout=45.0)
        b.fill("input[name='name']", first)
        b.fill("input[name='lastName']", last)
        b.fill("input[name='password']", password)
        ident["display_name"] = _fill_display_name(b)
        if b.evaluate("() => !!document.querySelector(\"input[name='tos']\")"):
            try:
                b.click("input[name='tos']", timeout=8.0)
            except Exception:
                pass
        print(f"identity filled: {first} {last} / {ident['display_name']} <{ident['email']}>", flush=True)
        shot(b, "manual4_details.png")

        # Press Continue. The hCaptcha widget normally does NOT appear (backup
        # path only: if it does, wait_for_solve handles it).
        print("Pressing Continue...", flush=True)
        click_submit(b)
        b.wait(2.0)
        shot(b, "manual4_challenge.png")

        state = ""
        cred_serial = nonecap_rotate_serial()
        # Unattended Space with no solver extension and no TTY: waiting for a
        # human is pointless, so try once with a short grace instead of
        # 4 × CAPTCHA_WAIT.
        captcha_attempts = 4
        if not ext_args and not sys.stdin.isatty():
            captcha_attempts = 1
            wait_s = min(wait_s, 90)
            print("warning: no hCaptcha solver extension and no TTY; "
                  "single captcha attempt with a short wait", file=sys.stderr, flush=True)
        for _attempt in range(captcha_attempts):
            state = wait_for_solve(b, wait_s, auto=bool(ext_args),
                                   nonecap_dir=nonecap_dir, cred_serial=cred_serial)
            if state == "nocredits":
                # NoneCap itself reported no usable credit/free quota; the
                # credential and proxy were already rotated inside.
                print("hCaptcha blocked (NoneCap has no usable credits or free solves "
                      "on this exit) - aborting account", file=sys.stderr, flush=True)
                return 1
            if state == "next-step":
                click_submit(b)
                b.wait(2.0)
                continue
            if state == "timeout":
                # Unattended: one stuck challenge must not kill the account.
                # Reset the widget, resubmit for a fresh challenge, and wait
                # again (the attempt loop bounds the total effort).
                print(f"hCaptcha timed out (attempt {_attempt + 1}/{captcha_attempts}) "
                      "— resetting widget and retrying with a fresh challenge", flush=True)
                shot(b, f"manual4_timeout_retry{_attempt + 1}.png")
                if reset_hcaptcha(b):
                    b.wait(2.0)
                click_submit(b)
                b.wait(2.0)
                continue
            if state != "solved":
                break
            print("Solve detected — pressing Continue again (browser submits itself)...", flush=True)
            if not click_submit(b):
                print("ERROR: submit button not found after solve", file=sys.stderr)
                return 1
            deadline = time.monotonic() + 45
            rejected = False
            while time.monotonic() < deadline:
                p = probe(b)
                if p.get("hasSingle") or (p.get("sixCount") or 0) >= 4 or p.get("inbox"):
                    state = "code-step"
                    break
                if p.get("err"):
                    rejected = True
                    break
                try:
                    if b.evaluate(CHALLENGE_OPEN_JS):
                        break
                except Exception:
                    pass
                b.wait(1.5)
            shot(b, "manual4_after_submit.png")
            if state == "code-step":
                break
            if rejected:
                print("Epic rejected the response (invalid response) — resetting the "
                      "hCaptcha widget and retrying...", flush=True)
                reset_hcaptcha(b)
                b.wait(1.5)
                if click_submit(b):
                    b.wait(2.0)
                continue
            print("No verification step yet (popup reopened?) — waiting for the next solve...", flush=True)

        if state == "next-step":
            # Last submit just happened: give the page a short final chance.
            final_deadline = time.monotonic() + 15
            while time.monotonic() < final_deadline:
                p = probe(b)
                if p.get("hasSingle") or (p.get("sixCount") or 0) >= 4 or p.get("inbox"):
                    state = "code-step"
                    break
                b.wait(1.5)
        if state == "timeout":
            shot(b, "manual4_timeout.png")
            if ext_args:
                # One credential/proxy change per account (not per attempt):
                # the next browser launch gets the next NoneCap key or the
                # free tier, and the next account starts on a fresh exit IP.
                advance_nonecap_key("hCaptcha timed out", expected_serial=cred_serial)
                proxy_pool.report_failure("hCaptcha could not be solved")
            print("ERROR: timed out waiting for the manual solve. Screenshot: logs/manual4_timeout.png", file=sys.stderr)
            return 1
        browser_ok = state == "code-step"
        shot(b, "manual4_code_step.png" if browser_ok else "manual4_final.png")
        if not browser_ok:
            if ext_args:
                # Widget closed without a token / never appeared: same signal
                # as a timeout - rotate the credential and the exit IP.
                advance_nonecap_key("hCaptcha not solved", expected_serial=cred_serial)
                proxy_pool.report_failure("hCaptcha not solved")
            p = probe(b)
            print(f"verification step never appeared; page head: {str(p.get('head'))[:160]}", flush=True)
        if browser_ok:
            # Export cookies BEFORE closing: the pending email verification is
            # bound to this browser session (XSRF-TOKEN); HTTP needs the jar.
            try:
                browser_cookies = b.cookies() or []
                print(f"exported {len(browser_cookies)} cookies from the browser", flush=True)
                try:
                    browser_ua = b.evaluate("() => navigator.userAgent") or ""
                except Exception:  # noqa: BLE001
                    browser_ua = ""
                try:
                    got_hints = b.evaluate(gen.CLIENT_HINTS_JS)
                    if isinstance(got_hints, dict) and got_hints:
                        browser_hints = {k: str(v) for k, v in got_hints.items() if v}
                        print(f"client hints captured: {sorted(browser_hints)}", flush=True)
                except Exception:  # noqa: BLE001
                    browser_hints = None
            except Exception as exc:  # noqa: BLE001
                print(f"warning: cookie export failed ({exc}); HTTP verify may fail", flush=True)

    # Browser is closed now. Pure HTTP from here.
    print("\n>>> Browser closed. Continuing over HTTP (verify -> purchase -> promo email)...", flush=True)
    http_cfg = gen.Config(
        proxy=proxy,
        country=cfg.country,
        mail_base=cfg.mail_base,
        mail_api_key=cfg.mail_api_key,
        webhook_url=os.environ.get("WEBHOOK_URL", ""),
        webhook_timeout=webhook_timeout or int(os.environ.get("WEBHOOK_TIMEOUT", "900") or "900"),
        webhook_poll=int(os.environ.get("WEBHOOK_POLL", "20") or "20"),
    )
    identity = {"first_name": ident["first_name"], "last_name": ident["last_name"],
                "display_name": ident.get("display_name", ""),
                "email": ident["email"], "password": ident["password"]}
    if not browser_ok:
        record = {"email": ident["email"], "password": ident["password"],
                  "display_name": identity["display_name"], "source": "manual-browser+http",
                  "status": "browser-step-failed",
                  "ts": datetime.now(timezone.utc).isoformat()}
        _append_record(record)
        print("recorded browser-step failure to accounts.jsonl", flush=True)
        return 1
    record, ok = http_continue(http_cfg, identity, mail, mailbox, domain, register_only,
                               cookies=browser_cookies, browser_ua=browser_ua,
                               browser_hints=browser_hints,
                               promo_wait_async=promo_wait_async,
                               promo_webhook_url=promo_webhook_url)
    _append_record(record)
    print(f"\nrecorded to accounts.jsonl: status={record.get('status')} ok={ok}")
    return 0 if ok else 1


def main() -> int:
    gen.load_dotenv()
    print("=== Epic manual registration: browser solve -> HTTP finish ===\n")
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
    register_only = ask("Register only, skip purchase? y/n", "n").lower() == "y"
    return run_manual(proxy, domain_choice, wait_s, register_only=register_only)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
