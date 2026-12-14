#!/usr/bin/env python3
"""Read NoneCap's own status (key, free credits, failure reason) from the page.

The extension's status pill lives in a CLOSED shadow root, so it cannot be
read from the page. But an extension-origin document has full ``chrome.*``
access, so a throwaway background tab on
``chrome-extension://<id>/manifest.json`` can read ``chrome.storage.local``
directly (~0.1-0.3 s, no UI change, no network, no service-worker wake-up).

This turns "hCaptcha timed out - maybe credits, maybe not" into a real signal:
  * no key registered at all (IP quota for the free registration used up)
  * free tier exhausted ("Out of free solves")
  * paid key rejected / balance 0
  * one free solve left (rotate after this account)
"""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

# Read-only: never call chrome.storage.local.set / GET_STATE with fresh:true.
_PROBE_JS = r"""async () => {
  const DAY = 100;  // extension's free daily limit; rolled over below
  const s = await chrome.storage.local.get([
    'userKey','extKey','credits','stats','recentSolves','lastSolve',
    'lastSolveCredits','registerFailure','solvedCount','provisionSig','update']);
  const c = s.credits || null;
  const now = Date.now();
  const resetsMs = c && c.resetsAt ? Date.parse(c.resetsAt) : NaN;
  const expired = !Number.isNaN(resetsMs) && resetsMs <= now;
  const freeRemaining = c ? (expired ? DAY : (typeof c.remaining === 'number' ? c.remaining : null)) : null;
  const hasUserKey = !!(s.userKey && /^nc_(live|test)_/.test(s.userKey));
  const hasExtKey = !!s.extKey;
  return {
    ok: true,
    registered: hasUserKey || hasExtKey,
    keyKind: hasUserKey ? 'paid' : (hasExtKey ? 'free' : 'none'),
    userKeyTail: hasUserKey ? String(s.userKey).slice(-4) : null,  // never the key itself
    provisioned: !!s.provisionSig,
    freeRemaining: freeRemaining,
    freeResetsAt: c ? c.resetsAt : null,
    expired: expired,
    creditsBalance: s.stats ? (s.stats.creditsBalance ?? null) : null,
    monthSolves: s.stats ? s.stats.monthSolves : null,
    lastSolve: s.lastSolve || null,
    recentSolves: ((s.recentSolves && s.recentSolves.entries) || []).slice(0, 5)
      .map((e) => ({host: e.host, reason: e.reason || null, at: e.at, secs: e.secs})),
    registerFailure: s.registerFailure ? {kind: s.registerFailure.kind} : null,
    solvedCount: s.solvedCount || 0,
    outOfFreeSolves: !hasUserKey && hasExtKey && freeRemaining !== null && freeRemaining <= 0,
  };
}"""

_DEAD_KEY_REASONS = {"key_rejected", "no_credits", "free_limit_reached",
                     "ip_daily_cap", "no-solves", "no-key"}


def extension_id(ext_dir: str | Path) -> str:
    """Chrome's unpacked-extension id: sha256(abs path), 16 bytes, 0-f -> a-p."""
    digest = hashlib.sha256(os.path.abspath(str(ext_dir)).encode()).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def _cdp(b, method: str, params: dict | None = None, session: str | None = None):
    """Raw CDP through the bundled browser's connection (sync bridge)."""
    return b._loop.run(b.raw.conn.send(method, params, session=session))


def probe(b, ext_dir: str | Path, timeout: float = 6.0) -> dict:
    """Read NoneCap state in a throwaway background tab.

    Never changes ``b.page`` / the active page and never writes anything.
    Returns {"ok": bool, ...}; failures are reported, never raised.
    """
    ext_dir = ext_dir or ""
    if not ext_dir:
        return {"ok": False, "error": "no extension dir"}
    eid = extension_id(ext_dir)
    url = f"chrome-extension://{eid}/manifest.json"
    for attempt in (1, 2):
        target = ""
        session = ""
        try:
            target = _cdp(b, "Target.createTarget",
                          {"url": "about:blank", "background": True})["targetId"]
            session = _cdp(b, "Target.attachToTarget",
                           {"targetId": target, "flatten": True})["sessionId"]
            _cdp(b, "Page.navigate", {"url": url}, session=session)
            deadline = time.monotonic() + timeout
            error = "timeout"
            while time.monotonic() < deadline:
                r = _cdp(b, "Runtime.evaluate",
                         {"expression": f"({_PROBE_JS})()", "awaitPromise": True,
                          "returnByValue": True}, session=session)
                if r.get("exceptionDetails"):
                    exc = r["exceptionDetails"].get("exception") or {}
                    error = str(exc.get("description") or exc.get("value") or "js error")[:200]
                    if "chrome" in error.lower() or "storage" in error.lower():
                        break  # wrong origin / not an extension page: retrying won't help
                else:
                    value = (r.get("result") or {}).get("value")
                    if isinstance(value, dict) and value.get("ok"):
                        value["extId"] = eid
                        return value
                time.sleep(0.15)
            if attempt == 2:
                return {"ok": False, "error": error, "extId": eid}
        except Exception as exc:  # noqa: BLE001 - probe must never break an account
            if attempt == 2:
                return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                        "extId": eid}
        finally:
            if target:
                try:
                    _cdp(b, "Target.closeTarget", {"targetId": target})
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(0.2)
    return {"ok": False, "error": "unreachable", "extId": eid}


def advice(status: dict) -> dict:
    """What to do about a probe result.

    Returns {"fatal": bool, "advance_key": bool, "rotate_proxy": bool,
             "reason": str}. `fatal` means this browser cannot solve the
    captcha, so continuing to wait is pointless.
    """
    out = {"fatal": False, "advance_key": False, "rotate_proxy": False, "reason": ""}
    if not status.get("ok"):
        return out  # probe failed: keep the old timeout-based behaviour
    if not status.get("registered"):
        kind = (status.get("registerFailure") or {}).get("kind") or ""
        if kind:
            # The extension tried to register a free key for this IP and was
            # refused (e.g. rate_limited): another exit IP is the only fix.
            out.update(fatal=True, rotate_proxy=True,
                       reason=f"NoneCap cannot register on this exit "
                              f"(registerFailure={kind})")
        # Fresh profile and no failure yet: the service worker simply has not
        # registered its free key yet - not a problem.
        return out
    last_reason = ""
    recent = status.get("recentSolves") or []
    if recent:
        last_reason = recent[0].get("reason") or ""
    if status.get("outOfFreeSolves"):
        out.update(fatal=True, rotate_proxy=True,
                   reason="NoneCap out of free solves for this exit IP")
        return out
    if status.get("keyKind") == "paid" and (
            status.get("creditsBalance") == 0 or last_reason in _DEAD_KEY_REASONS):
        out.update(fatal=True, advance_key=True,
                   reason=f"NoneCap API key unusable (balance={status.get('creditsBalance')}, "
                          f"last={last_reason or '-'})")
        return out
    remaining = status.get("freeRemaining")
    if (status.get("keyKind") == "free" and isinstance(remaining, int)
            and 0 < remaining <= 10):
        # Last free solve on this IP: rotate the proxy for the next account
        # instead of letting the 10th solve fail mid-challenge.
        out.update(rotate_proxy=True,
                   reason=f"NoneCap free quota nearly used ({remaining} left)")
        return out
    return out
