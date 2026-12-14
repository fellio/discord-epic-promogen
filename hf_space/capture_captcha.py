#!/usr/bin/env python3
"""Capture a genuine Epic hCaptcha Enterprise token from a REAL browser.

Epic's registration captcha is hCaptcha Enterprise: the P1_ token is bound to
the browser instance that solved it. Tokens from cloud solvers (NoneCap etc.)
are rejected with `captcha_invalid`, and externally-injected tokens are not
accepted by the widget either (getRespKey() stays empty).  The reliable path is
therefore to let a human solve the widget in a real browser and reuse that
token once.

Default mode is an Epic CAPTCHA Relay, ported from
`discord-tools/discord-hcaptcha` + `discord-tools/qr`: a localhost page loads
`js.hcaptcha.com/1/api.js?...&host=www.epicgames.com` and renders the widget
with the REAL sitekey + enterprise rqdata from this Talon session. Because
`host=www.epicgames.com` gives the challenge iframe Epic's host, the
domain-bound sitekey works on the relay page. The page is opened in a
browser-controlled Chrome window (same proxy/exit IP and a consistent
fingerprint), so no separate browser app is launched and the page can
auto-fit a tall challenge.

    python3 capture_captcha.py --out captcha.json

The solved P1_ token and E1_ resp_key are posted back to the relay automatically
and written to --out. Optional alternatives:

  --system-browser  open the relay in your current browser instead of browser.
  --browser         drive the real register page with browser instead (legacy;
                    Epic may passive-pass the form without showing a challenge).
  --manual          mode 4 (recommended full path): solve on the real register
                    page in browser by hand, close the browser, finish over
                    HTTP (email verify -> purchases -> promo email -> webhook).
  --manual-browser  mode 5: saved all-browser variant (code entry in browser).

Then, promptly (tokens expire in ~50 minutes and are single use):

    python3 gen.py --captcha-file captcha.json --count 1 --register-only
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gen

def _default_browser_dir() -> str:
    """The bundled browser package (works in both the repo and the HF Space)."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "browser", here.parent / "browser"):
        if candidate.is_dir():
            return str(candidate)
    return str(here.parent / "browser")


BROWSER_DIR = os.environ.get("BP_BROWSER_DIR", "") or _default_browser_dir()

# The hCaptcha challenge iframe is taller than a laptop viewport once Epic's
# "One more step" modal is open, which hides the bottom controls ("Next" /
# checkbox) below the window. This guard measures the real challenge iframe,
# and if it overflows, scales the WHOLE page down just enough to fit. CSS zoom
# keeps hit-testing and layout consistent (including the iframe content), so
# the challenge stays fully clickable. Shared by the relay page and the
# browser-driven register page.
FIT_CHALLENGE_JS = r"""() => {
  const html = document.documentElement;
  const frames = [...document.querySelectorAll('iframe')].filter(
    (f) => /(?:[#&?])frame=challenge(?:[&#]|$)/.test(f.src || ''));
  const f = frames.find((el) => {
    const r = el.getBoundingClientRect();
    return r.width >= 120 && r.height >= 100;
  });
  const reset = () => {
    if (html.dataset.fitZoom) {
      html.style.zoom = '';
      delete html.dataset.fitZoom;
    }
  };
  if (!f) { reset(); return 'idle'; }
  const vh = innerHeight || 800;
  const fits = (r) => r.bottom <= vh - 2 && r.top >= 0;
  const applied = html.dataset.fitZoom ? parseFloat(html.dataset.fitZoom) : 0;
  if (!applied && fits(f.getBoundingClientRect())) return 'ok';
  // Always measure at 1x so the scale is not compounded.
  html.style.zoom = '1';
  const r = f.getBoundingClientRect();
  if (fits(r)) { reset(); return applied ? 'reset' : 'ok'; }
  let z = (vh - 12) / Math.max(1, r.bottom);
  if (r.top < 0) z = Math.min(z, (vh - 12) / Math.max(1, r.height + r.top));
  z = Math.max(0.55, Math.min(1, z));
  if (z < 0.995) {
    html.style.zoom = String(z);
    html.dataset.fitZoom = String(z);
    return applied && Math.abs(applied - z) < 0.005 ? 'ok' : 'zoom ' + z.toFixed(2);
  }
  reset();
  return 'no-fit';
}"""


def _load_browser():
    """Import browser from BP_BROWSER_DIR (or the installed package)."""
    if Path(BROWSER_DIR).is_dir() and BROWSER_DIR not in sys.path:
        sys.path.insert(0, BROWSER_DIR)
    from browser import open_browser
    return open_browser


def _write_capture(path: str, token: str, resp_key: str, session_wrapper: dict,
                   client: gen.EpicClient) -> None:
    # Prefer the xal minted with this very Talon session over a synthesized blob.
    xal = getattr(client, "talon_xal", "") or base64.b64encode(secrets.token_bytes(9200)).decode()
    out = {
        "token": token,
        "resp_key": resp_key,
        "user_agent": getattr(client, "ua", gen.DEFAULT_UA),
        # gen.py must POST the account from this exact exit IP: the hCaptcha
        # token and Talon session are bound to the IP that solved them.
        "proxy": getattr(client, "proxy", getattr(client.cfg, "proxy", "")),
        "session_wrapper": session_wrapper,
        "xal": xal,
        "ewa": "b",
        "kid": "Yjqmlr",
        "url": client.register_url,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    Path(path).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"Captured P1_ token ({len(token)} chars), resp_key "
          f"({'yes' if resp_key else 'no'})", flush=True)
    print(f"Wrote {path} — now run: python3 gen.py --captcha-file {path} "
          "--count 1 --register-only", flush=True)


def _session_wrapper(client: gen.EpicClient) -> dict:
    init = client.talon_init()
    session = init.get("session") or {}
    return {"session": session, "signature": init.get("signature", "")}


# ---------------------------------------------------------------------------
# A) browser (system Chrome, no Chrome for Testing)
# ---------------------------------------------------------------------------
_HCAP_JS = """() => {
    const h = window.hcaptcha;
    let token = '', resp_key = '';
    if (h && typeof h.getResponse === 'function') {
      try { token = h.getResponse() || ''; } catch (e) {}
      try { resp_key = h.getRespKey() || ''; } catch (e) {}
    }
    if (!token) {
      // Explicitly-rendered enterprise widgets need a widget id for
      // getResponse(); the response textarea always has the token.
      const el = document.querySelector('[name="h-captcha-response"], #h-captcha-response');
      if (el && el.value) token = el.value;
    }
    return {token: token, resp_key: resp_key};
}"""


NONECAP_EXT_DIR = Path(__file__).resolve().parent / "extensions" / "nonecap"

# NoneCap API keys: the primary (NONECAP_USER_KEY) plus fallbacks used when
# its credits run out (NONECAP_FALLBACK_KEYS, comma-separated). The active key
# is process-wide: after a solve times out, the next browser launch uses the
# next key. provision.json is only read by the extension at service-worker
# startup, so a switch takes effect on the next launch, not mid-session.
_NONECAP_KEY_LOCK = threading.RLock()   # re-entered by _apply_nonecap_provision
_NONECAP_KEY_INDEX = 0
_NONECAP_EXHAUSTED = False
_NONECAP_FREE_FAILURES = 0
_NONECAP_ROTATE_SERIAL = 0


def _nonecap_keys() -> list[str]:
    keys: list[str] = []
    primary = (os.environ.get("NONECAP_USER_KEY") or os.environ.get("NONECAP_API_KEY") or "").strip()
    if primary:
        keys.append(primary)
    for part in (os.environ.get("NONECAP_FALLBACK_KEYS") or "").replace(";", ",").split(","):
        part = part.strip()
        if part and part not in keys:
            keys.append(part)
    return keys


def _active_nonecap_key_locked() -> str:
    """Active key; caller already holds _NONECAP_KEY_LOCK."""
    keys = _nonecap_keys()
    if not keys or _NONECAP_EXHAUSTED:
        # Credits are gone: provisioning the dead key makes the extension
        # refuse to solve at all. Run it on the per-IP free tier instead.
        return ""
    return keys[min(_NONECAP_KEY_INDEX, len(keys) - 1)]


def _active_nonecap_key() -> str:
    with _NONECAP_KEY_LOCK:
        return _active_nonecap_key_locked()


def advance_nonecap_key(reason: str = "", expected_serial: int | None = None) -> bool:
    """Move to the next NoneCap credential for subsequent browser launches.

    Cycles: key #1 -> #2 -> ... -> free per-IP tier -> key #1 -> ...
    We cannot read the extension's real credit balance, so a solve timeout is
    the only signal; cycling (instead of latching on "exhausted" forever)
    means a false positive or a topped-up key recovers on the next account.
    Returns True when a key is active afterwards.

    `expected_serial` guards against parallel workers all reacting to the same
    failure: if another worker already changed the credential since this solve
    started, this call does nothing.
    """
    global _NONECAP_KEY_INDEX, _NONECAP_EXHAUSTED, _NONECAP_ROTATE_SERIAL
    global _NONECAP_FREE_FAILURES
    keys = _nonecap_keys()
    with _NONECAP_KEY_LOCK:
        if expected_serial is not None and expected_serial != _NONECAP_ROTATE_SERIAL:
            return not _NONECAP_EXHAUSTED
        if not keys:
            _NONECAP_EXHAUSTED = True
            _NONECAP_ROTATE_SERIAL += 1
            message = "NoneCap: no API key configured; using the per-IP free tier"
            active = False
        elif _NONECAP_EXHAUSTED:
            if not keys:
                # No key to fall back to: stay on the free tier so the proxy
                # pool keeps rotating exit IPs. Flipping _NONECAP_EXHAUSTED off
                # here (the old behaviour) made proxy_pool believe an API key
                # was active and stop rotating - every later account then
                # retried the same rate-limited exit forever.
                _NONECAP_FREE_FAILURES = 0
                _NONECAP_ROTATE_SERIAL += 1
                message = ("NoneCap: free tier failed; staying on the free tier "
                           "(no API key configured)")
                active = False
            else:
                # Free tier failed too. Retry the free tier on a fresh IP a
                # couple of times before going back to a key that may still be
                # dead (a single dead key would otherwise flip-flop forever and
                # waste half of every account's captcha wait).
                _NONECAP_FREE_FAILURES += 1
                if _NONECAP_FREE_FAILURES < 2:
                    return False
                _NONECAP_FREE_FAILURES = 0
                _NONECAP_EXHAUSTED = False
                _NONECAP_KEY_INDEX = 0
                _NONECAP_ROTATE_SERIAL += 1
                message = ("NoneCap: free tier still failing; retrying API key #1"
                           f"{(' (' + reason + ')') if reason else ''}")
                active = True
        elif _NONECAP_KEY_INDEX < len(keys) - 1:
            _NONECAP_KEY_INDEX += 1
            _NONECAP_ROTATE_SERIAL += 1
            message = (f"NoneCap: switching to fallback API key #{_NONECAP_KEY_INDEX + 1}"
                       f"{(' (' + reason + ')') if reason else ''}")
            active = True
        else:
            _NONECAP_EXHAUSTED = True
            _NONECAP_FREE_FAILURES = 0
            _NONECAP_ROTATE_SERIAL += 1
            message = ("NoneCap: API-key credits unavailable; using the per-IP "
                       "free tier (rotate IP, 100 free credits per IP)")
            active = False
    print(message, flush=True)
    return active


def nonecap_free_tier_active() -> bool:
    """True while the per-IP free tier is the active credential.

    With no key configured the extension can only ever use the free tier, so
    the proxy pool must rotate exit IPs even before the first free-tier
    failure was reported.
    """
    return _NONECAP_EXHAUSTED or not _nonecap_keys()


def nonecap_rotate_serial() -> int:
    """Changes whenever the active NoneCap credential changes."""
    with _NONECAP_KEY_LOCK:
        return _NONECAP_ROTATE_SERIAL

def _apply_nonecap_provision(ext_dir: Path) -> None:
    """Write provision.json so the extension starts with our API key.

    Official fresh-profile channel (nonecap-extension README, requires
    extension >= 0.3.3): {"key": "nc_live_...", "settings": {...}} next to
    manifest.json, read by the service worker at startup. This bypasses the
    anonymous free tier ("Out of free solves", 100/day per exit IP) with
    account credits. Set NONECAP_USER_KEY / NONECAP_API_KEY in the
    environment (Space secret) or NONECAP_USER_KEY in manual_register24.
    """
    provision = Path(ext_dir) / "provision.json"
    # Hold the key lock across read + write/remove: otherwise a thread that
    # read the old key could replace provision.json AFTER another thread
    # switched to the free tier, resurrecting the dead key for the next launch.
    with _NONECAP_KEY_LOCK:
        key = _active_nonecap_key_locked()
        if not key or not key.startswith("nc_live_"):
            if key:
                print("warning: NONECAP_USER_KEY does not look like an nc_live_ key; "
                      "removing provision.json", file=sys.stderr)
            # No key configured, or its credits are exhausted: the extension
            # has to run on the free per-IP tier. A stale provision.json
            # holding a dead key would make it fail instead, so remove it.
            try:
                provision.unlink(missing_ok=True)
            except OSError as exc:
                print(f"warning: could not remove {provision}: {exc}", file=sys.stderr)
            return
        payload = {"key": key,
                   "settings": {"autoSolve": True, "style": "fast", "showOverlay": True}}
        try:
            # Atomic replace with a UNIQUE temp name: batch threads (and
            # parallel Space/CLI processes) launch browsers concurrently. A
            # shared "provision.json.tmp" lost the race - one writer's
            # os.replace removed the temp file another was about to rename.
            tmp = provision.with_name(
                f"{provision.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp, provision)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            print("NoneCap provision.json written (API-key credits)", flush=True)
        except Exception as exc:  # noqa: BLE001 - provisioning is best-effort
            print(f"warning: could not write NoneCap provision.json: {exc}", file=sys.stderr)


def nonecap_ext_dir() -> Path:
    """Extension directory actually loaded (EPIC_NONECAP_EXT override or bundled)."""
    override = os.environ.get("EPIC_NONECAP_EXT", "").strip()
    if override and override.lower() not in ("0", "off", "none", "false"):
        return Path(override).expanduser()
    return NONECAP_EXT_DIR


def _nonecap_args() -> list[str]:
    """Chrome flags that load the bundled NoneCap solver extension.

    The extension dir is unpacked from the Chrome Web Store CRX
    (https://chromewebstore.google.com/detail/hcaptcha-solver-by-noneca/kahepbmokpbbkfognbmimpmnlfibcolf)
    and kept in extensions/nonecap. It auto-solves hCaptcha (image grid + drag)
    so a run can be left unattended. Set EPIC_NONECAP_EXT=0 to disable, or
    EPIC_NONECAP_EXT=/path/to/other-extension to load a different one.
    """
    override = os.environ.get("EPIC_NONECAP_EXT", "").strip()
    if override.lower() in ("0", "off", "none", "false"):
        return []
    ext_dir = Path(override).expanduser() if override else NONECAP_EXT_DIR
    if not (ext_dir / "manifest.json").is_file():
        print(f"warning: NoneCap extension not found at {ext_dir}; "
              "continuing without it", file=sys.stderr)
        return []
    _apply_nonecap_provision(ext_dir)
    print(f"loading NoneCap hCaptcha solver extension from {ext_dir}", flush=True)
    flags = [f"--disable-extensions-except={ext_dir}",
             f"--load-extension={ext_dir}"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # Chromium refuses to start as root without --no-sandbox (containers).
        # browser spawns the browser with os.posix_spawn, so this flag has to
        # ride along in the extra args.
        flags.append("--no-sandbox")
    return flags


def _nonecap_executable() -> str | None:
    """A Chromium build that still honours --load-extension.

    Google Chrome 137+ ignores --load-extension on Windows/macOS, so with the
    NoneCap extension enabled we prefer a Chrome for Testing / Chromium build
    (browser cache or Playwright cache). EPIC_NONECAP_BROWSER overrides.
    Returns None to keep the default browser.
    """
    override = os.environ.get("EPIC_NONECAP_BROWSER", "").strip()
    if override:
        return override
    if not _nonecap_args_enabled():
        return None
    candidates: list[Path] = []
    pw = Path.home() / "Library" / "Caches" / "ms-playwright"
    if pw.is_dir():
        # Newest build first (chromium-1248 > chromium-1234).
        found = sorted(pw.glob("chromium-*/chrome-mac-*/*.app/Contents/MacOS/*"), reverse=True)
        found += sorted(pw.glob("chromium-*/chrome-mac-*/chrome-mac-*/*"), reverse=True)
        candidates += found
    # Linux (HF Space, VPS): Debian chromium and Playwright builds.
    for binary in ("chromium", "chromium-browser", "google-chrome",
                   "google-chrome-stable", "chrome"):
        found = shutil.which(binary)
        if found:
            candidates.append(Path(found))
    linux_pw = Path.home() / ".cache" / "ms-playwright"
    if linux_pw.is_dir():
        candidates += sorted(linux_pw.glob("chromium-*/chrome-linux/chrome"), reverse=True)
        candidates += sorted(linux_pw.glob("chromium-*/chrome-linux64/chrome"), reverse=True)
    cache = Path.home() / "Library" / "Caches" / "browser"
    if cache.is_dir():
        candidates += sorted(cache.glob("**/Chromium.app/Contents/MacOS/Chromium"))
        candidates += sorted(cache.glob("**/*.app/Contents/MacOS/*"))
    for path in candidates:
        if path.is_file():
            return str(path)
    print("warning: no extension-capable Chromium found; the installed Chrome "
          "may ignore --load-extension (Chrome 137+)", file=sys.stderr)
    return None


def _nonecap_args_enabled() -> bool:
    override = os.environ.get("EPIC_NONECAP_EXT", "").strip()
    return override.lower() not in ("0", "off", "none", "false")


CF_WIDGET_POINT_JS = r"""() => {
  const f = [...document.querySelectorAll('iframe')].find((el) =>
    /challenges\.cloudflare\.com|turnstile/i.test(el.src || ''));
  if (!f) return null;
  const r = f.getBoundingClientRect();
  if (r.width < 20 || r.height < 20) return null;
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
}"""


def solve_cf_clearance_browser(url: str, proxy: str = "") -> tuple[str, str] | None:
    """Obtain a cf_clearance cookie with a real browser through ``proxy``.

    Fallback for environments without a working cfsolve build (e.g. the HF
    Space: Linux, where the bundled cfsolve binary is macOS arm64). Opens the
    challenged URL in browser/Chromium, waits for Cloudflare's managed
    challenge to pass, and returns (cf_clearance, navigator UA). The caller
    (gen.EpicClient) applies the cookie together with that UA, since a
    clearance is bound to exit IP + UA. Returns None on timeout/failure.
    """
    timeout_s = float(os.environ.get("EPIC_CF_BROWSER_TIMEOUT", "75") or 75)
    try:
        open_browser = _load_browser()
    except ImportError as exc:
        print(f"browser cf solver: browser not importable: {exc}", flush=True)
        return None
    args = _nonecap_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0 and "--no-sandbox" not in args:
        args = [*args, "--no-sandbox"]  # containers run as root
    launch_kwargs: dict = {"headless": False, "proxy": proxy or None,
                           "profile": "temp", "window": (1280, 900), "args": args}
    executable = _nonecap_executable()
    if executable:
        launch_kwargs["executable"] = executable
    # Clearance is zone-scoped (host-level cookie): the origin root usually
    # clears fast, while the challenged URL itself often hangs in redirect
    # loops (prompt=none bounces) for the full timeout. Try root first,
    # then the challenged URL. Short budgets keep a stuck interstitial from
    # burning minutes (and hammering the exit IP) per solve.
    targets = []
    parts = url.split("/", 3)
    if len(parts) >= 3:
        root_url = f"{parts[0]}//{parts[2]}/"
        if root_url != url:
            targets.append(root_url)
    targets.append(url)
    per_target = max(25.0, timeout_s / len(targets))
    print(f"browser cf solver: opening {url} to obtain cf_clearance", flush=True)
    with open_browser(**launch_kwargs) as b:
        clearance = ""
        for target in targets:
            if clearance:
                break
            try:
                b.goto(target, wait_until="domcontentloaded", timeout=25.0)
            except Exception as exc:  # noqa: BLE001 - CF interstitial may still settle below
                print(f"browser cf solver: goto {target} error ({exc}); waiting anyway", flush=True)
            deadline = time.monotonic() + per_target
            last_click = 0.0
            while time.monotonic() < deadline:
                try:
                    for cookie in b.cookies() or []:
                        if cookie.get("name") == "cf_clearance" and cookie.get("value"):
                            clearance = cookie["value"]
                            break
                except Exception:  # noqa: BLE001
                    pass
                if clearance:
                    break
                # Interactive Turnstile/checkbox interstitials do not always
                # auto-pass headful: give the widget a trusted click.
                if time.monotonic() - last_click >= 20.0:
                    last_click = time.monotonic()
                    try:
                        point = b.evaluate(CF_WIDGET_POINT_JS) or {}
                        if point.get("x"):
                            b.click(x=float(point["x"]), y=float(point["y"]))
                            print("browser cf solver: clicked CF widget", flush=True)
                    except Exception:  # noqa: BLE001
                        pass
                b.wait(2.0)
            if clearance:
                break
            print(f"browser cf solver: no clearance from {target}; trying next target", flush=True)
        if not clearance:
            diag = {}
            try:
                diag = b.evaluate("() => ({url: location.href, title: document.title})", world="main") or {}
            except Exception:  # noqa: BLE001
                pass
            names = []
            try:
                names = [c.get("name") for c in b.cookies() or []]
            except Exception:  # noqa: BLE001
                pass
            try:
                Path("logs").mkdir(exist_ok=True)
                b.screenshot("logs/cf_solver_timeout.png")
            except Exception:  # noqa: BLE001
                pass
            print(f"browser cf solver: FAILED url={diag.get('url')} title={diag.get('title')!r} "
                  f"cookies={names} screenshot=logs/cf_solver_timeout.png", flush=True)
            return None
        ua = ""
        hints = None
        try:
            ua = b.evaluate("() => navigator.userAgent") or ""
        except Exception:  # noqa: BLE001
            pass
        try:
            got_hints = b.evaluate(gen.CLIENT_HINTS_JS)
            if isinstance(got_hints, dict) and got_hints:
                hints = {k: str(v) for k, v in got_hints.items() if v}
        except Exception:  # noqa: BLE001
            pass
        print("browser cf solver: cf_clearance obtained", flush=True)
        return clearance, ua, hints


def _fill_display_name(b, tries: int = 4) -> str:
    """Fill an available display name. Epic rejects taken names asynchronously."""
    for _ in range(tries):
        name = gen.rand_display_name_fallback()
        b.fill("input[name='displayName']", name)
        b.wait(2.5)
        taken = b.evaluate(
            "() => /display name[^\\n]*not available/i.test(document.body.innerText)")
        if not taken:
            return name
        print(f"displayName {name!r} is taken; trying another", flush=True)
    raise RuntimeError("no available display name found")


def run_browser(args, cfg, client) -> int:
    try:
        open_browser = _load_browser()
    except ImportError as exc:
        print(f"ERROR: browser not importable from {BROWSER_DIR}: {exc}", file=sys.stderr)
        return 2

    month = int(client.cfg.dob.split("-")[1])
    email = f"captchaprobe{secrets.randbelow(100000)}@gmo.cc.cd"
    first, last = gen.rand_name(), gen.rand_name()
    display_name = gen.rand_display_name_fallback()
    print("Opening INSTALLED Chrome via browser — solve the hCaptcha in the window.",
          flush=True)
    # NOTE: never pass locale= to browser here. With an explicit locale,
    # browser applies Emulation.setLocaleOverride to the hCaptcha iframes as
    # well, which makes the widget render blank/unclickable (verified live:
    # omitted locale -> checkbox renders, with locale -> white box).
    with open_browser(headless=args.headless, proxy=cfg.proxy or None, profile="temp") as b:
        b.goto(client.register_url, wait_until="domcontentloaded", timeout=90.0)
        b.wait_for(text="Enter your date of birth", timeout=60.0)
        b.click("#month", timeout=10.0)
        b.wait(0.4)
        b.click(f"#month-option-{month - 1}", timeout=10.0)
        b.fill("#day", client.cfg.dob.split("-")[2])
        b.fill("#year", client.cfg.dob.split("-")[0])
        b.click("#continue", timeout=10.0)
        b.wait_for("input[name='email']", timeout=45.0)
        b.fill("input[name='email']", email)
        b.click("#continue, button[type='submit']", timeout=10.0)
        b.wait_for("input[name='name']", timeout=45.0)
        for selector, value in (("input[name='name']", first),
                                ("input[name='lastName']", last),
                                ("input[name='password']", gen.rand_password())):
            b.fill(selector, value)
        display_name = _fill_display_name(b)
        print(f"identity: {first} {last} / {display_name}", flush=True)
        tos = b.evaluate("() => !!document.querySelector(\"input[name='tos']\")",
                         world="isolated")
        if tos:
            b.click("input[name='tos']", timeout=8.0)

        # The invisible hCaptcha challenge is only issued after a submit
        # attempt. This POST fails with captcha_invalid (no account is
        # created) but makes the widget show its challenge so it can be solved.
        # The button is disabled until the widget validates, so enable it for
        # this one triggering click (a real/trusted click via browser).
        try:
            b.evaluate("() => { const btn=document.querySelector('#btn-submit');"
                       " if (btn) btn.disabled=false; }", world="isolated")
            b.click("#btn-submit", timeout=6.0)
        except Exception:
            b.evaluate("() => { const f=document.querySelector('form');"
                       " if (f && f.requestSubmit) f.requestSubmit(); }", world="isolated")
        b.wait(1.0)
        deadline = time.monotonic() + args.timeout
        token = resp_key = ""
        zoomed = False
        print("Waiting for the captcha to be solved — solve the challenge shown "
              f"in the Chrome window (up to {args.timeout}s)...", flush=True)
        while time.monotonic() < deadline:
            try:
                result = b.evaluate(_HCAP_JS, world="main") or {}
                token = result.get("token") or ""
                resp_key = result.get("resp_key") or ""
                if token.startswith("P1_"):
                    break
            except Exception:
                pass
            try:
                fit = b.evaluate(FIT_CHALLENGE_JS) or ""
                if fit.startswith("zoom") and not zoomed:
                    print("Challenge is taller than the window — scaled the page "
                          f"down ({fit}) so Next/verify are visible.", flush=True)
                    zoomed = True
            except Exception:
                pass
            try:
                page_text = b.evaluate("() => document.body.innerText") or ""
                if "Check your inbox" in page_text or "security code" in page_text:
                    print("\nNOTE: Epic accepted the form without issuing a captcha "
                          "challenge (passive pass), so there is no token to capture. "
                          "Use the relay mode for a reproducible challenge.", flush=True)
                    break
            except Exception:
                pass
            b.wait(1.0)
        # A screenshot helps if the widget never appeared.
        try:
            b.screenshot(str(Path(args.out).with_suffix(".png")))
        except Exception:
            pass

    if not token.startswith("P1_"):
        print("ERROR: no P1_ token captured (captcha not solved in time). "
              "Screenshot saved next to --out; try --localhost or a longer --timeout.",
              file=sys.stderr)
        return 1
    _write_capture(args.out, token, resp_key, _session_wrapper(client), client)
    return 0


# ---------------------------------------------------------------------------
# B) Epic hCaptcha Relay — served on localhost, solved in a browser Chrome
#
# Ported from discord-tools/discord-hcaptcha + discord-tools/qr: the key trick
# is `host=www.epicgames.com` on api.js, which makes the challenge iframe use
# Epic's host, together with the real sitekey + rqdata from Talon. The page is
# opened in a browser-controlled Chrome window that reuses the Talon proxy and
# applies a consistent fingerprint; --system-browser falls back to a tab in the
# browser the user is already using.
# ---------------------------------------------------------------------------
RELAY_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Epic CAPTCHA Relay</title>
<style>
:root{color-scheme:dark;--bg:#1e1f22;--panel:#2b2d31;--text:#f2f3f5;--muted:#b5bac1;--accent:#5865f2;--border:#3f4147;--danger:#f23f43}
*{box-sizing:border-box}html,body{overflow-y:auto}body{margin:0;min-height:100vh;display:grid;place-items:center;align-content:safe center;background:var(--bg);color:var(--text);font:15px/1.5 system-ui;padding:24px}
main{width:min(560px,100%);background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:24px}
h1{margin:0 0 8px;font-size:20px}p{margin:0 0 16px;color:var(--muted)}
#hcaptcha-container{display:flex;justify-content:center;min-height:80px;margin:20px 0}
label{display:block;margin-bottom:6px;font-size:13px;color:var(--muted)}
textarea{width:100%;min-height:80px;resize:vertical;background:#1e1f22;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px;font:12px/1.4 ui-monospace,monospace;word-break:break-all}
.row{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
button{border:0;border-radius:8px;padding:9px 14px;background:var(--accent);color:#fff;font-weight:600;cursor:pointer}
button.secondary{background:#4e5058}button:disabled{opacity:.5;cursor:not-allowed}
#status{min-height:20px;margin-top:12px;font-size:13px;color:var(--muted)}#status.error{color:var(--danger)}
</style></head><body><main>
<h1>Epic CAPTCHA Relay</h1>
<p>Solve the challenge below. The token is sent back automatically.
This page runs in a browser-controlled Chrome — no separate app was launched.
If the challenge is taller than your window, the page scales it down
automatically so the checkbox and Next stay visible.</p>
<div id="hcaptcha-container"></div>
<p>Click the hCaptcha checkbox above. A challenge popup will appear — solve it.
The token is recorded only after the popup is solved.</p>
<label for="token">CAPTCHA token</label>
<textarea id="token" readonly placeholder="Solve the challenge to receive a token"></textarea>
<div class="row"><button id="copy" type="button" disabled>Copy token</button>
<button id="reset" class="secondary" type="button" disabled>Reset challenge</button></div>
<div id="status" role="status">Loading hCaptcha…</div>
</main><script>
const CHALLENGE = __CHALLENGE__;
const TOKEN_PATH = "__TOKEN_PATH__";
const attempt = parseInt(new URLSearchParams(location.search).get('a')||'0');
const MAX_ATTEMPTS = 5;
const tokenField = document.getElementById('token');
const copyButton = document.getElementById('copy');
const resetButton = document.getElementById('reset');
const statusBox = document.getElementById('status');
let widgetId = null;
let observedKey = '';
let pendingToken = '';
let posted = false;
let solving = false;
function setStatus(message, isError=false){statusBox.textContent=message;statusBox.classList.toggle('error',isError);}
const sleep = (ms)=>new Promise(r=>setTimeout(r,ms));
// hCaptcha Enterprise exposes the E1_ resp_key in the checkcaptcha URL. Observe
// it from the network so we get the genuine key even when getRespKey() is empty.
function sniffKey(url){
  try{const m=String(url).match(/\/(?:checkcaptcha|getcaptcha)\/[^/]+\/(E1_[A-Za-z0-9_.-]+)/);if(m)observedKey=m[1];}catch(e){}
}
const _xopen = XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open = function(method, url, ...rest){sniffKey(url);return _xopen.call(this,method,url,...rest);};
const _fetch = window.fetch;
window.fetch = function(input, init){sniffKey(typeof input==='string'?input:(input&&input.url)||'');return _fetch.apply(this,arguments);};
window.addEventListener('message', function(e){
  try{const s=JSON.stringify(e.data||'');const m=s.match(/E1_[A-Za-z0-9_.-]{20,}/);if(m)observedKey=m[0];}catch(err){}
});
function respKey(){
  try{const k=(typeof hcaptcha.getRespKey==='function')?(hcaptcha.getRespKey(widgetId)||''):'';if(k)return k;}catch(e){}
  return observedKey;
}
// ONLY a token that came back after an interactive challenge (i.e. has a
// non-empty resp_key) is recorded. A passive auto-pass token is ignored.
async function postResult(token, rk, source){
  if(posted) return false;
  if(!token || !token.startsWith('P1_')){setStatus('No P1_ token yet.',true);return false;}
  if(!rk){
    tokenField.value=token;copyButton.disabled=false;
    setStatus('Waiting for a solved challenge…');
    return false;
  }
  posted=true;
  tokenField.value=token;copyButton.disabled=false;
  setStatus('Sending solved token to gen.py…');
  const dbg='source='+source+' resp_key_len='+rk.length;
  try{
    const r=await fetch(TOKEN_PATH,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({token,resp_key:rk,debug:dbg})});
    if(!r.ok)throw new Error('HTTP '+r.status);
    setStatus('Sent. You can close this tab.');
    return true;
  }catch(e){posted=false;setStatus('Could not send ('+e+').',true);return false;}
}
// The widget callback fires on passive auto-pass AND after an interactive solve.
// Never post from here unless a resp_key is present (real solve).
function onWidgetToken(token){
  pendingToken=token||'';
  if(!posted){tokenField.value=pendingToken;copyButton.disabled=!!pendingToken;}
  const rk=respKey();
  if(rk){postResult(pendingToken,rk,'callback');return;}
  // Passive auto-pass: never record it. Reload silently with a FRESH Talon
  // session + rqdata + matching IP from the server until a real challenge fires.
  if(attempt < MAX_ATTEMPTS){
    setStatus('Preparing a fresh challenge ('+(attempt+1)+'/'+MAX_ATTEMPTS+')…');
    setTimeout(function(){location.href=location.pathname+'?a='+(attempt+1);},700);
  }else{
    setStatus('Click the hCaptcha checkbox to open the challenge popup.');
  }
}
function handleExpired(){tokenField.value='';copyButton.disabled=true;posted=false;setStatus('Challenge expired. Solve it again.',true);}
function handleError(code){setStatus('hCaptcha error: '+String(code),true);}
copyButton.addEventListener('click',async()=>{const t=tokenField.value;if(!t)return;
  try{await navigator.clipboard.writeText(t);setStatus('Token copied.');}catch{tokenField.focus();tokenField.select();setStatus('Clipboard unavailable; token selected, copy manually.');}});
resetButton.addEventListener('click',()=>{if(widgetId===null||typeof hcaptcha==='undefined')return;
  hcaptcha.reset(widgetId);tokenField.value='';copyButton.disabled=true;
  posted=false;solving=false;observedKey='';pendingToken='';
  setStatus('Challenge reset. Press Solve to open a new challenge.');});
window.onHcaptchaLoad=function(){
  const container=document.getElementById('hcaptcha-container');
  const rqdata=CHALLENGE.rqdata||'';
  widgetId=hcaptcha.render(container,{sitekey:CHALLENGE.sitekey,theme:'dark',reCaptchaCompat:false,
    ...(rqdata?{rqdata}:{}),callback:onWidgetToken,'expired-callback':handleExpired,'error-callback':handleError});
  let rqdataError=false;
  if(rqdata&&typeof hcaptcha.setData==='function'){try{hcaptcha.setData(widgetId,{rqdata});}catch{rqdataError=true;}}
  resetButton.disabled=false;
  setStatus(rqdataError?'Could not attach rqdata. Click the hCaptcha checkbox to try anyway.'
                       :'Click the hCaptcha checkbox, then solve the popup that appears.',rqdataError);
};
// Keep the bottom of a tall challenge (Next / verify / checkbox) on screen.
const fitChallenge = __FIT_JS__;
setInterval(function(){try{fitChallenge();}catch(e){}},600);
</script>
<script src="https://js.hcaptcha.com/1/api.js?render=explicit&host=www.epicgames.com&onload=onHcaptchaLoad&recaptchacompat=off"
 onerror="setStatus('Could not load hCaptcha. Check your network/extensions and reload.',true)"></script>
</body></html>"""


class EpicCaptchaRelay:
    def __init__(self, refresh):
        # refresh() -> {sitekey, rqdata, session_wrapper, xal}. Called on every
        # page load so each challenge carries a FRESH Talon session, rqdata and
        # the same exit IP — no stale context, no passive pass reuse.
        self._refresh = refresh
        challenge = refresh()
        self._sitekey = challenge["sitekey"]
        self._rqdata = challenge["rqdata"]
        self._session_wrapper = challenge["session_wrapper"]
        self._xal = challenge["xal"]
        self.page_path = f"/{secrets.token_urlsafe(24)}/"
        self.token_path = self.page_path + "token"
        self._token = ""
        self._resp_key = ""
        self._solved = threading.Event()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), partial(RelayHandler, relay=self))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def url(self) -> str:
        return self.origin + self.page_path

    def __enter__(self) -> "EpicCaptchaRelay":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def page(self) -> str:
        challenge = self._refresh()
        self._sitekey = challenge["sitekey"]
        self._rqdata = challenge["rqdata"]
        self._session_wrapper = challenge["session_wrapper"]
        self._xal = challenge["xal"]
        print(f"relay: fresh challenge sitekey={self._sitekey} rqdata_len={len(self._rqdata)} "
              f"session={(self._session_wrapper.get('session') or {}).get('id')}", flush=True)
        payload = json.dumps({"sitekey": self._sitekey, "rqdata": self._rqdata}).replace("<", "\\u003c")
        return (RELAY_HTML.replace("__CHALLENGE__", payload)
                .replace("__TOKEN_PATH__", self.token_path)
                .replace("__FIT_JS__", FIT_CHALLENGE_JS))

    def submit(self, token: object, resp_key: object, debug: str = "") -> bool:
        if not isinstance(token, str) or not token.startswith("P1_") or len(token) > 16384:
            return False
        if any(c.isspace() for c in token):
            return False
        # A real solve always returns an E1_ response key together with the
        # token. A passive auto-pass has none — reject it so we never record
        # the wrong token (the one recorded before the challenge panel showed).
        if not isinstance(resp_key, str) or not resp_key.startswith("E1_"):
            return False
        self._token = token
        self._resp_key = resp_key if isinstance(resp_key, str) else ""
        self._debug = debug if isinstance(debug, str) else ""
        self._solved.set()
        return True

    def wait_token(self, timeout: float) -> bool:
        return self._solved.wait(timeout)


class RelayHandler(BaseHTTPRequestHandler):
    def __init__(self, request, client_address, server, relay: EpicCaptchaRelay):
        self.relay = relay
        super().__init__(request, client_address, server)

    def do_GET(self):
        # Ignore the query string: the page reloads itself as ?a=N to request a
        # fresh challenge, but the check must be on the random path only.
        from urllib.parse import urlsplit
        if urlsplit(self.path).path != self.relay.page_path:
            self._respond(404, "Not Found")
            return
        self._respond(200, self.relay.page())

    def do_POST(self):
        if self.path != self.relay.token_path:
            self._respond(404, "Not Found")
            return
        origin = self.headers.get("Origin")
        if origin and origin != self.relay.origin:
            self._respond(403, "Forbidden")
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except ValueError:
            body = None
        if isinstance(body, dict) and self.relay.submit(body.get("token"), body.get("resp_key"),
                                                    body.get("debug", "")):
            self._respond(200, '{"ok":true}')
        else:
            self._respond(400, '{"ok":false}')

    def _respond(self, status: int, text: str, ctype: str = "text/html; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run_relay(args, cfg, client) -> int:
    # Each challenge is minted from a fresh Talon session so the relay sends
    # sitekey + enterprise rqdata + the matching session/IP every single time.
    def refresh() -> dict:
        client.talon_init()
        rqdata = client.talon_execute()
        wrapper = client.talon_session_wrapper or {}
        return {
            "sitekey": client.talon_sitekey(),
            "rqdata": rqdata,
            "session_wrapper": {"session": wrapper.get("session") or {},
                                "signature": wrapper.get("signature", "")},
            "xal": client.talon_xal,
        }

    with EpicCaptchaRelay(refresh) as relay:
        ok = False
        open_browser = None
        if not args.system_browser:
            try:
                open_browser = _load_browser()
            except ImportError as exc:
                print(f"browser unavailable ({exc}); falling back to the current browser.",
                      file=sys.stderr)
        if open_browser is not None:
            # The relay must share the Talon session's exit IP, so it uses the
            # same proxy as the HTTP client. Do NOT pass locale= (see
            # run_browser): it blanks the hCaptcha widget. browser derives
            # locale/timezone/UA from the host/proxy exit by itself.
            print(f"Opening relay in a browser Chrome window: {relay.url}", flush=True)
            with open_browser(headless=False, proxy=cfg.proxy or None, profile="temp",
                              window=(1280, 900)) as b:
                b.goto(relay.url, wait_until="domcontentloaded", timeout=90.0)
                print(f"Solve the hCaptcha on that page (waiting up to {args.timeout}s)...",
                      flush=True)
                deadline = time.monotonic() + args.timeout
                while time.monotonic() < deadline:
                    if relay.wait_token(0.5):
                        ok = True
                        break
                    try:
                        fit = b.evaluate(FIT_CHALLENGE_JS) or ""
                        if fit.startswith("zoom"):
                            print("Challenge is taller than the window — scaled the "
                                  f"page down ({fit}) so Next/verify are visible.",
                                  flush=True)
                    except Exception:
                        pass
        else:
            print(f"Opening relay in your current browser: {relay.url}", flush=True)
            try:
                webbrowser.open(relay.url, new=2)
            except Exception as exc:
                print(f"webbrowser.open failed ({exc}); open the URL above manually.",
                      flush=True)
            print(f"Solve the hCaptcha on that page (waiting up to {args.timeout}s)...",
                  flush=True)
            ok = relay.wait_token(args.timeout)
    if not ok:
        print("ERROR: no captcha token arrived in time", file=sys.stderr)
        print("Hint: the checkbox must show 'I am human' and a popup must open "
              "when clicked; if the widget area is blank, press Reset or rerun "
              "(a fresh Talon challenge is minted per page load).", file=sys.stderr)
        return 1
    if getattr(relay, "_debug", ""):
        print(f"relay debug: {relay._debug}", flush=True)
    _write_capture(args.out, relay._token, relay._resp_key, relay._session_wrapper, client)
    client.talon_xal = relay._xal
    return 0


def _ask(prompt: str, default: str) -> str:
    value = gen.console.prompt(prompt, default)
    return value or default


def _cf_blocked(message: str) -> bool:
    lowered = message.lower()
    return ("403" in lowered or "cloudflare" in lowered
            or "access denied" in lowered or "challenge" in lowered)


def main(argv: list[str] | None = None) -> int:
    """Interactive by default. -- flags are optional overrides for scripts."""
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", default=None, help="output JSON (default: prompt)")
    p.add_argument("--timeout", type=int, default=None, help="wait seconds (default: prompt)")
    p.add_argument("--headless", action="store_true",
                   help="with the direct register mode: headless (not recommended)")
    p.add_argument("--browser", action="store_true",
                   help="drive the Epic register page in browser instead of the relay")
    p.add_argument("--system-browser", action="store_true",
                   help="open the relay in your current browser instead of browser")
    p.add_argument("--manual", action="store_true",
                   help="mode 4: drive the real register page in browser, solve by hand, "
                        "then CLOSE the browser and finish over HTTP (verify/purchase/webhook)")
    p.add_argument("--manual-browser", action="store_true",
                   help="mode 5: like mode 4 but the browser also enters the verification "
                        "code (saved all-browser variant, manual_register_browser.py)")
    args = p.parse_args(argv)

    gen.load_dotenv()
    print("=== Epic CAPTCHA Relay (cancel with Ctrl+C) ===")

    proxy_default = os.environ.get("EPIC_PROXY", "")
    proxy = _ask("Proxy URL (Enter = .env value; 'none' = direct; or paste a NEW URL)",
                 proxy_default)
    if proxy.lower() == "none":
        proxy = ""
    if args.browser:
        mode = "3"
    elif args.system_browser:
        mode = "2"
    elif args.manual:
        mode = "4"
    elif args.manual_browser:
        mode = "5"
    else:
        mode = _ask("Mode: 1=Relay in a browser Chrome (recommended), "
                    "2=Relay in your current browser, "
                    "3=Direct Epic page token capture (browser), "
                    "4=Manual solve in browser, then HTTP verify/purchase/webhook, "
                    "5=Manual all-browser (saved variant)", "4")
        if mode not in ("1", "2", "3", "4", "5"):
            mode = "4"
    manual_domain = None
    out = "captcha.json"
    if mode in ("4", "5"):
        manual_domain = _ask("Mail domain (Enter = auto, gmo.cc.cd preferred)", "auto")
    else:
        out = args.out if args.out is not None else _ask("Output JSON", "captcha.json")
    timeout_raw = str(args.timeout) if args.timeout is not None else \
        _ask("Timeout in seconds", "300")
    try:
        timeout = max(10, int(timeout_raw))
    except ValueError:
        print("ERROR: timeout must be a number")
        return 2
    headless = args.headless or (mode == "3" and
                                 _ask("browser headless? y/n", "n").lower() == "y")
    if mode == "4":
        from manual_register import run_manual
        return run_manual(proxy, manual_domain or "auto", timeout)
    if mode == "5":
        from manual_register_browser import run_manual
        return run_manual(proxy, manual_domain or "auto", timeout)

    from types import SimpleNamespace
    opts = SimpleNamespace(out=out, timeout=timeout, headless=headless,
                           browser=mode == "3", system_browser=mode == "2")

    capture_proxy = proxy
    if mode == "2" and proxy:
        # The relay opens in your normal Chrome, which does not use EPIC_PROXY.
        # Mint Talon on the direct connection so the Talon IP, the browser that
        # solves hCaptcha, and gen.py's account POST all share one exit IP.
        print("NOTE: your current browser is not using the proxy — Talon will "
              "use a direct connection so the IPs match.", flush=True)
        capture_proxy = ""

    cfg = gen.Config(proxy=capture_proxy, country=os.environ.get("EPIC_COUNTRY", "US"))
    client = gen.EpicClient(cfg)
    try:
        client.bootstrap()
        return run_browser(opts, cfg, client) if opts.browser else run_relay(opts, cfg, client)
    except gen.EpicError as exc:
        message = str(exc)
        if _cf_blocked(message):
            print("\nERROR: Epic/Cloudflare blocked this exit IP (HTTP 403 Access denied).",
                  file=sys.stderr)
            print("This is a proxy problem, not a captcha problem. Restart and paste a NEW",
                  file=sys.stderr)
            print("proxy URL at the first prompt, or update EPIC_PROXY in .env.", file=sys.stderr)
            print("No browser tab was opened.", file=sys.stderr)
        else:
            print(f"\nERROR: {message[:400]}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
