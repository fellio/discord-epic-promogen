#!/usr/bin/env python3
"""Epic Games (Discord Nitro promo) account generator.

Replays the flow captured in www.epicgames.com.har:

  1. Bootstrap an Epic ID session (login page -> /id/api/analytics sets the
     XSRF-TOKEN cookie, then client / age-gate / displayName endpoints).
  2. Temp-mail address from the Cloudflare Email Routing worker
     (POST /create, poll /messages for the 6-digit Epic verification code).
     By default a RANDOM domain from all available domains is used per
     account (--domain / EPIC_MAIL_DOMAIN to pin one).
  3. Talon (Epic ecosec) session: POST /v1/init {flow_id,url} ->
     {session,signature}; POST /v1/init/execute {session,xal,ewa,kid} ->
     {h_captcha:{data}}  (the data is the hCaptcha enterprise rqdata).
     Default (--talon-mode http) is pure HTTP: a synthesized xal is sent
     with no browser involved. --talon-mode browser optionally mints a
     genuine xal/rqdata pair by driving the real register page in
     Playwright Chromium (DOB -> email -> details -> submit, as in the HAR).
  4. Solve hCaptcha (sitekey from the Talon plan) via the hcaptcha skill
     scripts (NoneCap preferred: resp_key + proxy; VanishCaptcha fallback;
     manual paste also supported). IMPORTANT: solve from the same egress IP
     as the Talon session (pass --proxy / --solver-proxy to NoneCap);
     live tests with a remote solver IP were rejected as captcha_invalid
     even with a genuine browser-minted xal/rqdata pair.
  5. POST /id/api/account with the base64 Talon captcha wrapper.
     -> 400 email_verification_required is the expected first response.
     -> POST /id/api/email/verify {verificationCode}   (from temp mail)
     -> POST /id/api/account again (no captcha)        -> account created.
  6. Store login chain (store auth/login -> id/api/login -> callback code)
     lands authenticated on the Discord Nitro PDP.
  7. Store purchase (pure HTTP, no browser): quick-purchase the Discord
     offer (41d30a...) first, add the promo offer (1cc324...) to the cart,
     then quick-purchase the promo too (HAR-proven final step; the promo
     code email is issued after it). Price verified 0 / CLAIM per step.
  8. Webhook: with --webhook, poll the temp mailbox for the promo code
     email (arrives a few minutes after the promo purchase) and POST a
     Discord Components V2 payload (email / Epic account / promo link only,
     needs ?with_components=true) to the webhook.
  9. Multiple accounts can be created in parallel (--workers N). Each
     account's data and the promo links (product / purchase-intent /
     register / login URLs + offer ids) are recorded to data/accounts.jsonl.

Cloudflare: if a store/www page answers with a managed challenge
(cf-mitigated: challenge), a cf_clearance cookie is obtained from
  - --cf-clearance / $CF_CLEARANCE (copy it from a real browser, same
    proxy IP + UA), or
  - cfsolve (https://github.com/chris124567/cfsolve):
    `challenge --page <url> <workdir> --solve --fingerprint <profile>`
    prints cf_clearance=...  (see CFSOLVE_* env vars / README).

Nothing (passwords, captcha tokens, mail tokens) is ever printed in full.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

try:
    from log import Console, console
    _log_console = Console(stream=sys.stderr)
except Exception:  # log.py is optional (standalone copy of gen.py)
    class _PlainConsole:
        def info(self, detail: str) -> None:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {detail}", flush=True)
        def warn(self, target: str, detail: str) -> None:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] ! {detail}", flush=True)
        def err(self, target: str, detail: str) -> None:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] x {detail}", flush=True)
    console = _log_console = _PlainConsole()
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

# --------------------------------------------------------------------------
# Constants (from www.epicgames.com.har)
# --------------------------------------------------------------------------

CLIENT_ID = "875a3b57d3a640a6b7f9b4e883463ab4"            # dieselWebsite (EGS)
SANDBOX_ID = "5f3c898b2a3244af99e9900e015717f8"            # Discord Nitro (EPIC)
OFFER_PREREQ = "41d30a1df0474cc698d1c5f8e30feb1d"           # Discord offer — quick-purchased first
OFFER_MAIN = "1cc324d7dbad41c1973953a99eae5139"             # promo offer — added to the cart
DEFAULT_OFFERS = [OFFER_PREREQ, OFFER_MAIN]
TURNSTILE_SITEKEY = "0x4AAAAAAADnPIDROrmt1Wwj"             # www challenge page widget

WWW = "https://www.epicgames.com"
STORE = "https://store.epicgames.com"
TALON = "https://talon-service-prod.ecosec.on.epicgames.com"
PDP_PATH = "/p/discord--discord-nitro"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
DEFAULT_TEMPMAIL_BASE = "https://temp-mail.example.workers.dev"
DEFAULT_HCAPTCHA_SKILL_DIR = Path.home() / ".config" / "devin" / "skills" / "hcaptcha"
DEFAULT_HCAPTCHA_SCRIPT_DIR = DEFAULT_HCAPTCHA_SKILL_DIR / "scripts"
# Fallback domain used only if the worker reports no domains. By default a
# RANDOM domain from all available ones is picked per account (--domain to pin).
# gmo.cc.cd was accepted by Epic in the HAR (mabo60@petchi.uk was rejected
# with invalid_email), so it is a safe value to pin if a domain is needed.
DEFAULT_MAIL_DOMAIN = "gmo.cc.cd"


_SUCCESS_WORDS = ("created", " ok", "ok:", "sent", "solved", "purchased", "registered",
                  "claimed", "forwarded", "imported", "success", "authenticated")

def log(msg: str) -> None:
    """Styled console log: severity glyph + inline highlighting."""
    low = msg.lower()
    if low.startswith("warning") or " failed" in low or low.startswith("error") \
            or "rejected" in low or "captcha_invalid" in low:
        _log_console.event(msg, "warn")
    elif low.startswith(("http:", "store login", "purchase", "cart", "webhook")) \
            or " -> " in low:
        _log_console.event(msg, "stage")
    elif any(word in low for word in _SUCCESS_WORDS):
        _log_console.event(msg, "ok")
    else:
        _log_console.event(msg, "info")


def mask_email(email: str) -> str:
    local, sep, domain = email.partition("@")
    return f"{local[:2]}***{local[-1:] if local else ''}@{domain}" if sep else "***"


def mask_token(token: str) -> str:
    return f"{token[:12]}...({len(token)} chars)" if len(token) > 24 else "***"


def mask_proxy(proxy: str) -> str:
    """Hide credentials in a proxy URL before logging it."""
    if not proxy:
        return "(none)"
    return re.sub(r"(?<=://)[^/@]+@", "***@", proxy)


class EpicError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Identity generation
# --------------------------------------------------------------------------

_SYL = ["ka", "ze", "mi", "to", "ra", "nu", "se", "lo", "pi", "da", "fu", "yo",
        "an", "er", "oi", "um", "xa", "qwe", "ty", "gh", "jk", "zv", "bn", "mw"]


def rand_name(min_len: int = 4, max_len: int = 7) -> str:
    while True:
        name = "".join(random.choice(_SYL) for _ in range(random.randint(2, 4)))
        if min_len <= len(name) <= max_len:
            return name


def rand_password(length: int = 18) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*.-_"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(not c.isalnum() for c in pw)):
            return pw


def rand_display_name_fallback() -> str:
    words = ["Silent", "Asleep", "Quiet", "Cosmic", "Rapid", "Lunar", "Velvet", "Hidden"]
    return f"{random.choice(words)}{random.choice(_SYL).capitalize()}{random.randint(1000, 9999)}"


# --------------------------------------------------------------------------
# Temp mail (Cloudflare Email Routing worker)
# --------------------------------------------------------------------------

_CODE_CTX = re.compile(r"(verif|code|captcha|確認コード|認証|検証|コード)", re.I)
_CODE_RE = re.compile(r"\b(\d{6})\b")


def extract_verification_code(message: dict) -> str | None:
    """Pull the 6-digit Epic verification code out of a mail message."""
    parts = [str(message.get("subject") or "")]
    for key in ("text", "html"):
        val = message.get(key)
        if val:
            parts.append(re.sub(r"<[^>]+>", " ", str(val)))
    blob = "\n".join(parts)
    candidates = list(_CODE_RE.finditer(blob))
    if not candidates:
        return None
    # Prefer a code near verification wording, else the first plausible code.
    for m in candidates:
        window = blob[max(0, m.start() - 90): m.end() + 40]
        if _CODE_CTX.search(window):
            return m.group(1)
    return candidates[0].group(1)


_PROMO_CTX = re.compile(r"(promo|redeem|nitro|discord|activat|claim your|your code)", re.I)
_PROMO_HYPHEN_RE = re.compile(r"\b[A-Za-z0-9]{3,8}(?:-[A-Za-z0-9]{3,8}){1,4}\b")
_PROMO_SPACED_RE = re.compile(r"\b[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){2,3}\b")
_PROMO_LONG_RE = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_-]{11,}\b")


_PROMO_URL_RE = re.compile(
    r"(?:https?://)?(?:discord\.com/billing/promotions|promos\.discord\.gg)/[A-Za-z0-9_-]+", re.I)


def _mail_blob(message: dict, keep_urls: bool = False) -> str:
    parts = [str(message.get("subject") or "")]
    for key in ("text", "html"):
        val = message.get(key)
        if val:
            val = re.sub(r"<(style|script).*?</\1>", " ", str(val), flags=re.S | re.I)
            # Preserve href targets first: redeem links live in button hrefs
            # (e.g. https://promos.discord.gg/<token>) and tag-stripping would
            # otherwise delete them.
            parts.extend(re.findall(r'href\s*=\s*"([^"]+)"', val))
            parts.append(re.sub(r"<[^>]+>", " ", val))
    blob = "\n".join(parts)
    if not keep_urls:
        blob = re.sub(r"https?://\S+", " ", blob)      # drop URLs (ids inside them)
    blob = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", " ", blob)  # drop addresses
    return blob


def extract_promo_code(message: dict) -> str | None:
    """Pull a Discord Nitro promo code out of a mail message via regex.

    Promo codes are NOT the 6-digit verification code. The proven format
    is a Discord promotions URL ``discord.com/billing/promotions/<token>``;
    otherwise hyphenated groups, spaced groups, or a long alphanumeric
    token near promo/redeem wording. Falls back to the 6-digit extractor.
    """
    # 0) Discord promotions URL (the redeemable link itself) — check first,
    #    on the unstripped blob before generic URL removal.
    raw = _mail_blob(message, keep_urls=True)
    m = _PROMO_URL_RE.search(raw)
    if m:
        url = m.group(0)
        return url if url.lower().startswith("http") else "https://" + url
    blob = _mail_blob(message)

    def near_ctx(m) -> bool:
        window = blob[max(0, m.start() - 140): m.end() + 60]
        return bool(_PROMO_CTX.search(window))

    def mixed(tok: str) -> bool:
        return any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok)

    # 1) hyphenated groups, preferring promo/redeem context. Require a
    # code-like shape so CSS/font names ("Inter-Tight-Bold700") never win:
    # >=2 groups containing a digit, or every group upper-case alphanumeric.
    def code_like(tok: str) -> bool:
        parts = tok.split("-")
        if len(parts) < 2 or any(len(part) < 3 for part in parts):
            return False
        digit_groups = sum(any(c.isdigit() for c in part) for part in parts)
        return digit_groups >= 2 or all(part.upper() == part for part in parts)

    hits = [m for m in _PROMO_HYPHEN_RE.finditer(blob) if code_like(m.group(0))]
    for m in hits:
        if near_ctx(m):
            return m.group(0)
    if hits:
        return hits[0].group(0)
    # 2) spaced groups, only with context (too many false positives otherwise)
    for m in _PROMO_SPACED_RE.finditer(blob):
        if mixed(m.group(0)) and near_ctx(m):
            return m.group(0).replace(" ", "-")
    # 3) long token near promo/redeem wording, then any long mixed token
    #    (hyphenated tokens must pass code_like, else CSS names win)
    hits = [m for m in _PROMO_LONG_RE.finditer(blob)
            if mixed(m.group(0)) and not m.group(0).lower().startswith("http")
            and ("-" not in m.group(0) or code_like(m.group(0)))]
    for m in hits:
        if near_ctx(m):
            return m.group(0)
    for m in hits:
        if len(m.group(0)) >= 16:
            return m.group(0)
    # 4) legacy 6-digit code
    return extract_verification_code(message)


class TempMail:
    """Client for a temp-mail HTTP API (bring your own compatible service).

    Contract - any server implementing these endpoints works:
      GET  {base}/health
           -> {"addressDomains": ["example.com", ...]}          (optional)
      POST {base}/create   {"domain": "<domain>"?}
           -> {"address": "<inbox@domain>", "token": "<inbox token>"}
      GET  {base}/messages?address=<inbox>&token=<token>
           -> {"messages": [{"id", "subject", "text", "html", "from"}, ...]}

    TEMPMAIL_BASE selects the server; TEMPMAIL_CREATE_API_KEY is sent as a
    Bearer token when set. Common response variants (email/password/...,
    data/items lists, dict-shaped "from") are normalized below, so other mail
    APIs only need a tiny shim if their paths differ.
    """

    def __init__(self, base: str, api_key: str = "", timeout: int = 25):
        import requests
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.http = requests.Session()
        self.timeout = timeout

    def _headers(self) -> dict:
        h = {"accept": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def health(self) -> dict:
        """Domain list when the server offers it; never fatal."""
        try:
            r = self.http.get(f"{self.base}/health", headers=self._headers(),
                              timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - /health is optional
            return {}

    def create(self, domain: str | None = None) -> dict:
        body = {"domain": domain} if domain else {}
        r = self.http.post(f"{self.base}/create", json=body, headers=self._headers(),
                           timeout=self.timeout)
        if r.status_code >= 400:
            raise EpicError(f"temp-mail /create failed: {r.status_code} {r.text[:300]}")
        try:
            data = r.json()
        except Exception:  # noqa: BLE001 - non-JSON error body
            data = {}
        if not isinstance(data, dict):
            data = {}
        # Normalize common field names so other mail APIs can be adapted.
        address = data.get("address") or data.get("email") or ""
        token = (data.get("token") or data.get("password")
                 or data.get("auth_token") or "")
        if not address or not token:
            raise EpicError(f"temp-mail /create unexpected response: {str(data)[:200]}")
        return {**data, "address": address, "token": token}

    def messages(self, address: str, token: str) -> list[dict]:
        r = self.http.get(
            f"{self.base}/messages",
            params={"address": address, "token": token, "limit": 20, "include": "text,html"},
            headers=self._headers(), timeout=self.timeout)
        if r.status_code >= 400:
            raise EpicError(f"temp-mail /messages failed: {r.status_code} {r.text[:200]}")
        payload = r.json()
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = (payload.get("messages") or payload.get("data")
                     or payload.get("items") or [])
        else:
            items = []
        out: list[dict] = []
        for msg in items:
            if not isinstance(msg, dict):
                continue
            norm = dict(msg)
            norm["id"] = (msg.get("id") or msg.get("_id") or msg.get("uid")
                          or msg.get("messageId"))
            sender = msg.get("from")
            if isinstance(sender, dict):
                sender = sender.get("address") or sender.get("name") or ""
            norm["from"] = sender or ""
            out.append(norm)
        return out

    def wait_code(self, address: str, token: str, timeout: int = 180,
                  interval: float = 3.0, tried: set[str] | None = None) -> str:
        tried = tried if tried is not None else set()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msgs = self.messages(address, token)
            except EpicError:
                msgs = []
            # newest first from the worker; scan all, skip already-tried codes
            for msg in msgs:
                code = extract_verification_code(msg)
                if code and code not in tried:
                    return code
            time.sleep(interval)
        raise EpicError(f"no verification code arrived for {mask_email(address)} within {timeout}s")

    def wait_for_message(self, address: str, token: str, exclude_ids: set,
                         timeout: int = 900, interval: float = 20.0) -> dict | None:
        """Return the first message whose id is not in exclude_ids (new mail),
        or None if nothing new arrives within timeout."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msgs = self.messages(address, token)
            except EpicError:
                msgs = []
            for msg in msgs:
                if msg.get("id") not in exclude_ids:
                    return msg
            time.sleep(interval)
        return None


# --------------------------------------------------------------------------
# HTTP session helpers (curl_cffi preferred, requests fallback)
# --------------------------------------------------------------------------

# Exact browser header values from the HAR (Chrome 158 on macOS).
SEC_CH_UA = ('"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"')
SEC_CH_UA_MOBILE = "?0"
SEC_CH_UA_PLATFORM = '"macOS"'
# High-entropy Client Hints: sent only where the HAR shows them (store.* API,
# which requested them via Accept-CH). /id/api/* and Talon send low-entropy only.
SEC_CH_UA_ARCH = '"arm"'
SEC_CH_UA_BITNESS = '"64"'
SEC_CH_UA_FULL_VERSION = '"158.0.8127.37"'
SEC_CH_UA_FULL_VERSION_LIST = ('"Chromium";v="158.0.8127.37", '
                               '"Not.A/Brand";v="24.0.0.0", '
                               '"Google Chrome";v="158.0.8127.37"')
SEC_CH_UA_MODEL = '""'
SEC_CH_UA_PLATFORM_VERSION = '"26.0.1"'


def new_traceparent() -> str:
    """W3C trace-context header value Chrome sends on store.* fetches."""
    return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"
ACCEPT_JSON = "application/json, text/plain, */*"
ACCEPT_HTML = ("text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,"
               "image/avif,image/webp,image/apng,*/*;q=0.8,"
               "application/signed-exchange;v=b3;q=0.7")
ACCEPT_ENCODING = "gzip, deflate, br, zstd"
ACCEPT_LANG_API = "en-US"          # /id/api/* in the HAR
ACCEPT_LANG_DOC = "en-US,en;q=0.9"  # navigation + Talon in the HAR
PRIORITY_API = "u=1, i"
PRIORITY_DOC = "u=0, i"
# Exactly the value Epic's register page sent on all 53 /id/api/* POSTs.
STRATEGY_FLAGS = ("isolatedTestFlagEnabled=false;accountportal_-_fe_test=true;"
                  "accountportal_disable_sid=false;accountportal_laad=false;"
                  "login_page_by_login_id.show_guided_first=false")

# Headers a real browser NEVER sends in a request. curl_cffi / proxies / old
# clients sometimes add them; strip them so we do not look like a script.
FORBIDDEN_REQUEST_HEADERS = (
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
    "via", "forwarded", "client-ip", "connection", "keep-alive",
    "transfer-encoding", "upgrade", "proxy-connection", "server", "set-cookie",
    "etag", "last-modified", "access-control-allow-origin",
    "strict-transport-security", "x-frame-options", "content-security-policy",
    "te", "dnt",
)


# Chrome's real wire order, measured from Chrome 159 against tls.peet.ws
# (the HAR export sorts headers alphabetically, so it cannot be used for
# ordering). Two shapes exist:
#
#   fetch/XHR POST: content-length first, then the client hints, user-agent,
#                   content-type, accept, origin, Sec-Fetch-*, referer,
#                   accept-encoding, accept-language, cookie, priority last.
#   navigation:     sec-ch-ua, sec-ch-ua-mobile, sec-ch-ua-platform,
#                   upgrade-insecure-requests, user-agent, accept,
#                   Sec-Fetch-*, referer, accept-encoding, accept-language,
#                   priority.
#
# Headers set by JS (x-epic-*, x-xsrf-token, ...) are merged by Blink in a
# stable hash order that does not depend on insertion order, so they have no
# single canonical position; we group them after the browser-generated ones.
# The invariants worth preserving are content-length first and priority last.
HEADER_ORDER = (
    "content-length",
    "accept", "accept-encoding", "accept-language",
    "access-control-request-headers", "access-control-request-method",
    "cache-control", "content-type", "origin", "referer",
    "sec-ch-ua", "sec-ch-ua-arch", "sec-ch-ua-bitness",
    "sec-ch-ua-full-version", "sec-ch-ua-full-version-list",
    "sec-ch-ua-mobile", "sec-ch-ua-model", "sec-ch-ua-platform",
    "sec-ch-ua-platform-version", "sec-fetch-dest", "sec-fetch-mode",
    "sec-fetch-site", "sec-fetch-user", "traceparent",
    "upgrade-insecure-requests", "user-agent",
)

DOCUMENT_HEADER_ORDER = (
    "cache-control",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "upgrade-insecure-requests", "user-agent", "accept",
    "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user", "sec-fetch-dest",
    "referer", "accept-encoding", "accept-language",
)


def _header_value(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def order_headers(headers: dict) -> dict:
    """Return headers in Chrome's wire order (fetch or navigation shape)."""
    dest = (_header_value(headers, "sec-fetch-dest") or "").lower()
    canonical = DOCUMENT_HEADER_ORDER if dest == "document" else HEADER_ORDER
    index = {name: i for i, name in enumerate(canonical)}
    items = list(headers.items())
    known = sorted(
        (kv for kv in items if kv[0].lower() in index),
        key=lambda kv: index[kv[0].lower()],
    )
    unknown = [kv for kv in items
               if kv[0].lower() not in index and kv[0].lower() != "priority"]
    ordered = dict(known + unknown)
    # HTTP/2 priority is appended by Chrome after everything else (including
    # cookies). libcurl appends cookies after our list, so keep priority last.
    priority = _header_value(headers, "priority")
    if priority is not None:
        ordered["priority"] = priority
    return ordered


CLIENT_HINT_KEYS = (
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-ch-ua-arch", "sec-ch-ua-bitness", "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list", "sec-ch-ua-model", "sec-ch-ua-platform-version",
)

# Evaluate in the real browser to capture its actual Client Hints. The
# hardcoded HAR values (macOS / Chrome 158 / arm) contradict a Linux
# Chromium UA and get the HTTP client CF-challenged on the store zone;
# hints captured from the same browser that carries cf_clearance agree
# with the UA/TLS and let the clearance stick.
CLIENT_HINTS_JS = """async () => {
  const out = {};
  try {
    const uad = navigator.userAgentData;
    if (uad) {
      const hi = await uad.getHighEntropyValues(
        ['brands', 'fullVersionList', 'platform', 'platformVersion',
         'architecture', 'bitness', 'model', 'mobile', 'uaFullVersion']);
      const fmt = (list) => (list || []).map(
        (b) => '"' + b.brand + '";v="' + b.version + '"').join(', ');
      if (hi.brands) out['sec-ch-ua'] = fmt(hi.brands);
      if (hi.fullVersionList) out['sec-ch-ua-full-version-list'] = fmt(hi.fullVersionList);
      if (hi.mobile !== undefined) out['sec-ch-ua-mobile'] = hi.mobile ? '?1' : '?0';
      if (hi.platform) out['sec-ch-ua-platform'] = '"' + hi.platform + '"';
      if (hi.architecture) out['sec-ch-ua-arch'] = '"' + hi.architecture + '"';
      if (hi.bitness) out['sec-ch-ua-bitness'] = '"' + hi.bitness + '"';
      if (hi.model !== undefined) out['sec-ch-ua-model'] = '"' + (hi.model || '') + '"';
      if (hi.platformVersion) out['sec-ch-ua-platform-version'] = '"' + hi.platformVersion + '"';
      if (hi.uaFullVersion) out['sec-ch-ua-full-version'] = '"' + hi.uaFullVersion + '"';
    }
  } catch (e) {}
  return out;
}"""


def browser_base_headers(*, kind: str = "api", locale: str = "en-US",
                         hints: dict | None = None) -> dict:
    """The full header set a Chrome 158 browser sends for one request kind.

    curl_cffi's `impersonate="chrome"` fills in TLS/HTTP2 correctly but its
    static headers are for a *navigation* (Sec-Ch-Ua v150, Accept text/html,
    Sec-Fetch-Site none). We override every one of them with the exact values
    observed in the HAR so JS fingerprinting and server-side checks agree.
    """
    document = kind == "document"
    store = kind == "store"
    h = {
        "accept": ACCEPT_HTML if document else ("*/*" if store else ACCEPT_JSON),
        "accept-encoding": ACCEPT_ENCODING,
        "accept-language": (ACCEPT_LANG_DOC if (document or kind in ("talon", "store"))
                            else ACCEPT_LANG_API),
        "priority": PRIORITY_DOC if document else PRIORITY_API,
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": SEC_CH_UA_PLATFORM,
        "sec-fetch-dest": "document" if document else "empty",
        "sec-fetch-mode": "navigate" if document else "cors",
        "sec-fetch-site": "same-site" if (document or kind == "talon") else "same-origin",
    }
    if document:
        h["sec-fetch-user"] = "?1"
        h["upgrade-insecure-requests"] = "1"
    if store:
        # Exactly the high-entropy set the store fetches carried in the HAR.
        h.update({
            "sec-ch-ua-arch": SEC_CH_UA_ARCH,
            "sec-ch-ua-bitness": SEC_CH_UA_BITNESS,
            "sec-ch-ua-full-version": SEC_CH_UA_FULL_VERSION,
            "sec-ch-ua-full-version-list": SEC_CH_UA_FULL_VERSION_LIST,
            "sec-ch-ua-model": SEC_CH_UA_MODEL,
            "sec-ch-ua-platform-version": SEC_CH_UA_PLATFORM_VERSION,
            "traceparent": new_traceparent(),
        })
    if hints:
        # Captured-from-browser hints win over the hardcoded HAR constants.
        # Non-store kinds only ever carried the low-entropy trio in the HAR,
        # so only override keys already present there; store requests also
        # adopt the high-entropy set.
        for key in CLIENT_HINT_KEYS:
            val = hints.get(key)
            if val and (key in h or store):
                h[key] = val
    return order_headers(h)


def browser_api_headers(*, referer: str, origin: str | None = None,
                        json_body: bool = False, kind: str = "api",
                        locale: str = "en-US", duration_ms: int | None = None,
                        event_action: str | None = "register",
                        event_category: str | None = "register",
                        event_entrypoint: str | None = "ACCOUNT_REGISTER_EPIC_OPEN",
                        event_flow: str | None = "register",
                        strategy_flags: str | None = STRATEGY_FLAGS,
                        suggested_login_id: str | None = None,
                        hints: dict | None = None) -> dict:
    """API/XHR headers: base + origin/referer + Epic's x-epic-* headers.

    Field order follows the HAR: client-id, display-mode, duration,
    event-action, event-category, event-entrypoint, flow, platform,
    strategy-flags, suggested-login-id, requested-with. GET /id/api/analytics
    has no x-epic-event-* / flow and an *empty* strategy-flags value.
    """
    h = browser_base_headers(kind=kind, locale=locale, hints=hints)
    h["referer"] = referer
    if origin:
        h["origin"] = origin
    h["x-epic-client-id"] = CLIENT_ID
    h["x-epic-display-mode"] = "web"
    h["x-epic-duration"] = str(duration_ms if duration_ms is not None
                               else random.randint(1000, 200000))
    if event_action:
        h["x-epic-event-action"] = event_action
    if event_category:
        h["x-epic-event-category"] = event_category
    if event_entrypoint:
        h["x-epic-event-entrypoint"] = event_entrypoint
    if event_flow:
        h["x-epic-flow"] = event_flow
    h["x-epic-platform"] = "WEB"
    if strategy_flags is not None:
        h["x-epic-strategy-flags"] = strategy_flags
    if suggested_login_id:
        h["x-epic-suggested-login-id"] = suggested_login_id
    h["x-requested-with"] = "XMLHttpRequest"
    if json_body:
        h["content-type"] = "application/json"
    return order_headers(h)


def strip_forbidden_headers(headers: dict) -> dict:
    """Remove headers no real browser sends, then restore Chrome's order."""
    clean = {k: v for k, v in headers.items()
             if k.lower() not in FORBIDDEN_REQUEST_HEADERS}
    return order_headers(clean)


def new_session(proxy: str = "", impersonate: str = "chrome"):
    try:
        from curl_cffi import requests as creq
        # default_headers=False is essential: without it curl_cffi injects its
        # own v150 navigation header set (sec-fetch-user, upgrade-insecure-
        # requests, ...) into every fetch and appends user-agent last. We send
        # the complete HAR-derived set explicitly on every request instead.
        sess = creq.Session(impersonate=impersonate, default_headers=False)
        kind = "curl_cffi"
    except Exception:
        import requests
        sess = requests.Session()
        kind = "requests"
        log("warning: curl_cffi unavailable — falling back to requests; "
            "HTTP/2/TLS browser fingerprinting is disabled")
    sess.kind = kind  # type: ignore[attr-defined]
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def cookie_value(sess, name: str) -> str | None:
    jar = getattr(sess.cookies, "jar", None)
    if jar is not None:  # curl_cffi
        for c in jar:
            if c.name == name:
                return c.value
        return None
    try:  # requests
        for c in sess.cookies:
            if c.name == name:
                return c.value
    except Exception:
        pass
    return sess.cookies.get(name)  # type: ignore[attr-defined]


def set_cookie(sess, name: str, value: str, domain: str) -> None:
    try:
        sess.cookies.set(name, value, domain=domain, path="/")
        return
    except TypeError:
        pass
    except Exception:
        pass
    try:
        sess.cookies.set(name, value, domain=domain)
    except Exception:
        jar = getattr(sess.cookies, "jar", None)
        if jar is not None:
            from http.cookiejar import Cookie
            jar.set_cookie(Cookie(0, name, value, None, False, domain, True, False,
                                  "/", True, False, None, False, None, None, {}))


def profile_user_agent(profile_path: Path) -> str | None:
    """Find a Mozilla UA inside a cfsolve browser profile JSON."""
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.lower() in ("user_agent", "useragent", "ua") and isinstance(v, str) \
                        and v.startswith("Mozilla/"):
                    return v
                found = walk(v)
                if found:
                    return found
        elif isinstance(obj, list):
            for v in obj:
                found = walk(v)
                if found:
                    return found
        return None

    return walk(data)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class Config:
    country: str = "JP"
    locale: str = "en-US"
    mail_domain: str | None = DEFAULT_MAIL_DOMAIN
    mail_base: str = DEFAULT_TEMPMAIL_BASE
    mail_api_key: str = ""
    mail_timeout: int = 180
    proxy: str = ""
    solver_proxy: str = ""                    # overrides proxy for the (NoneCap) solve only
    solver: str = "auto"                      # auto | nonecap | vanish | manual
    hcaptcha_script_dir: Path = field(default_factory=lambda: DEFAULT_HCAPTCHA_SCRIPT_DIR)
    dob: str = "2000-01-01"
    offers: list[str] = field(default_factory=lambda: list(DEFAULT_OFFERS))
    cf_clearance: str = ""
    cfsolve_bin: str = ""
    cfsolve_profile: str = ""
    cfsolve_dir: str = ""
    cfsolve_ua: str = ""
    talon_xal: str = ""                       # explicit xal override
    talon_xal_file: str = ""
    talon_xal_empty: bool = False             # send xal="" (experiment)
    use_rqdata: bool = True                   # feed Talon data to the solver as rqdata
    talon_mode: str = "http"                  # http (synthesized xal, pure HTTP — default) | browser (Playwright-minted xal)
    talon_kid: str = "Yjqmlr"
    talon_ewa: str = "b"
    captcha_attempts: int = 2
    captcha_file: str = ""                    # replay a genuine browser-captured captcha/session JSON
    manual_code: bool = False
    user_agent: str = DEFAULT_UA
    webhook_url: str = ""                     # POST the promo code email here (Discord-compatible)
    webhook_timeout: int = 900                # seconds to wait for the promo email (~5-10 min expected)
    webhook_poll: int = 20                    # seconds between mailbox polls while waiting


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


# --------------------------------------------------------------------------
# Epic client
# --------------------------------------------------------------------------

@dataclass
class SolveResult:
    token: str
    resp_key: str = ""
    user_agent: str = ""


def _impersonate_for_ua(ua: str) -> str | None:
    """curl_cffi impersonate target matching the UA's Chrome major version.

    cf_clearance is bound to the solving browser's TLS/JA3 fingerprint as
    well as IP+UA: a generic "chrome" JA3 against (say) Chrome 140 headers
    gets re-challenged on the store zone. Returns None to keep the session
    default when the version is unknown/unparseable.
    """
    m = re.search(r"Chrome/(\d+)", ua or "")
    if not m:
        return None
    major = int(m.group(1))
    known = (142, 140, 136, 133, 131, 124, 123, 120, 119, 116, 110, 107, 104, 101, 100, 99)
    for cand in known:
        if cand <= major:
            return f"chrome{cand}"
    return None


def _retry_after_seconds(resp) -> float | None:
    try:
        raw = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
    except Exception:
        return None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None  # HTTP-date form: fall back to exponential backoff


class EpicClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.proxy = cfg.proxy
        self.sess = new_session(proxy=cfg.proxy)
        self.ua = cfg.user_agent
        self._apply_captured_proxy()
        # Every request supplies the exact HAR header set explicitly via
        # browser_*_headers(); the session carries no headers of its own.
        # (A session-level User-Agent would be appended *after* the per-request
        # headers, which changes Chrome's header order and is fingerprintable.)
        try:
            self.sess.headers.clear()
        except Exception:
            pass
        self.display_name = ""
        # x-epic-duration is the number of ms since the page loaded. Start with
        # a plausible dwell time and grow it monotonically during the flow.
        self._page_t0 = time.monotonic()
        self._page_base_ms = random.randint(1500, 7000)
        self._suggested_login_id = new_uuid()
        self.talon_session_wrapper: dict | None = None
        self.talon_xal = ""
        self.talon_ewa = cfg.talon_ewa
        self.talon_kid = cfg.talon_kid
        self._cf_tried_for: set[str] = set()
        self._cf_attempts: dict[str, int] = {}
        # Optional callable(url, proxy) -> (cf_clearance, ua) | None that
        # obtains clearance with a real browser (capture_captcha). Wired by
        # manual_register / generate_one; used when cfsolve is unavailable
        # (e.g. the HF Space has no Linux cfsolve binary).
        self.browser_cf_solver = None
        # Client Hints captured from the real browser (manual_register /
        # CF solver); None keeps the hardcoded HAR constants.
        self.browser_hints: dict | None = None
        self.transport = getattr(self.sess, "kind", "?")

    def _apply_captured_proxy(self) -> None:
        """Replay a captured captcha from the exact exit IP that solved it.

        The hCaptcha token and Talon session are IP-bound: posting the account
        from a different proxy than the browser that solved the challenge is
        rejected. capture_captcha.py records the proxy it used, so honour it
        here (this happens before bootstrap, so cookies are created on that
        same IP too).
        """
        path = self.cfg.captcha_file
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return
        if "proxy" not in data:
            log("warning: captcha file has no proxy field (old capture); using the "
                "configured exit IP — recapture if Epic rejects the token")
            return
        proxy = data.get("proxy") or ""
        if proxy == self.proxy:
            return
        log("captcha file was solved with a different exit IP — using its "
            f"{'direct connection' if not proxy else 'proxy'} for this registration")
        self.proxy = proxy
        self.sess.proxies = ({"http": proxy, "https": proxy} if proxy else {})

    # ---- URLs -------------------------------------------------------------
    @property
    def purchase_intent_url(self) -> str:
        return (f"{STORE}{PDP_PATH}?purchaseIntentId={SANDBOX_ID}%7C{self.cfg.offers[-1]}"
                f"&lang={self.cfg.locale}")

    @property
    def register_url(self) -> str:
        return (f"{WWW}/id/register?lang={self.cfg.locale}&redirect_uri="
                f"{quote(self.purchase_intent_url, safe='')}&client_id={CLIENT_ID}")

    @property
    def login_url(self) -> str:
        return (f"{WWW}/id/login?lang={self.cfg.locale}&noHostRedirect=true&redirectUrl="
                f"{quote(self.purchase_intent_url, safe='')}&client_id={CLIENT_ID}")

    # ---- header builders ---------------------------------------------------
    def _duration_ms(self) -> int:
        return self._page_base_ms + int((time.monotonic() - self._page_t0) * 1000)

    def _reset_page_timer(self) -> None:
        self._page_t0 = time.monotonic()
        self._page_base_ms = random.randint(1500, 7000)

    def id_headers(self, referer: str | None = None, json_body: bool = False,
                   suggested_login_id: bool = False, flow: str = "register",
                   entrypoint: str | None = None,
                   analytics: bool = False) -> dict:
        """Headers for www.epicgames.com/id/api/*.

        flow="login" mirrors the login page (ACCOUNT_LOGIN_LOAD); the register
        SPA uses flow="register" with ACCOUNT_LOGIN_OPEN or
        ACCOUNT_REGISTER_EPIC_OPEN depending on the endpoint. GET
        /id/api/analytics is special: no event fields, empty strategy-flags.
        """
        common = dict(
            referer=referer or self.register_url,
            origin=WWW if json_body else None,
            json_body=json_body,
            kind="api",
            locale=self.cfg.locale,
            duration_ms=self._duration_ms(),
            suggested_login_id=(self._suggested_login_id
                                if suggested_login_id else None),
        )
        if analytics:
            h = browser_api_headers(
                event_action=None, event_category=None, event_entrypoint=None,
                event_flow=None, strategy_flags="", hints=getattr(self, "browser_hints", None), **common)
        else:
            if flow == "login":
                action, category, event_flow = "login", "login", "login"
                default_entry = "ACCOUNT_LOGIN_LOAD"
            else:
                action, category, event_flow = "register", "register", "register"
                default_entry = "ACCOUNT_REGISTER_EPIC_OPEN"
            h = browser_api_headers(
                event_action=action, event_category=category,
                event_entrypoint=entrypoint or default_entry,
                event_flow=event_flow, hints=getattr(self, "browser_hints", None), **common)
        h["user-agent"] = self.ua
        xsrf = cookie_value(self.sess, "XSRF-TOKEN")
        if xsrf:
            h["x-xsrf-token"] = xsrf
        return strip_forbidden_headers(h)

    def store_headers(self, referer: str | None = None, json_body: bool = False) -> dict:
        h = browser_base_headers(kind="store", locale=self.cfg.locale, hints=getattr(self, "browser_hints", None))
        h["user-agent"] = self.ua
        if referer:
            h["referer"] = referer
        if json_body:
            h["content-type"] = "application/json"
            h["origin"] = STORE
            # x-csrf-token is present only on store POSTs in the HAR, and it
            # precedes x-epic-correlation-id.
            csrf = cookie_value(self.sess, "egs-csrf")
            if csrf:
                h["x-csrf-token"] = csrf
        h["x-epic-correlation-id"] = new_uuid()
        return strip_forbidden_headers(h)

    def _document_headers(self, referer: str | None = None,
                          site: str = "same-site") -> dict:
        """Top-level navigation headers (login page, store auth, PDP)."""
        h = browser_base_headers(kind="document", locale=self.cfg.locale, hints=getattr(self, "browser_hints", None))
        h["sec-fetch-site"] = site
        h["user-agent"] = self.ua
        if referer:
            h["referer"] = referer
        return strip_forbidden_headers(h)

    def _talon_headers(self, preflight: bool = False) -> dict:
        """Talon SDK fetch headers (no x-epic-* — the HAR Talon calls have none).

        Talon is cross-origin, so Chrome first sends an OPTIONS preflight
        (access-control-request-headers: content-type) and then the POST.
        Reproducing both is part of looking like the real SDK.
        """
        h = browser_base_headers(kind="talon", locale=self.cfg.locale, hints=getattr(self, "browser_hints", None))
        if preflight:
            h.update({
                "accept": "*/*",
                "access-control-request-headers": "content-type",
                "access-control-request-method": "POST",
                "origin": WWW,
                "referer": f"{WWW}/",
                "user-agent": self.ua,
            })
        else:
            h.update({
                "content-type": "application/json",
                "origin": WWW,
                "referer": f"{WWW}/",
                "user-agent": self.ua,
            })
        return strip_forbidden_headers(h)

    def _talon_preflight(self, url: str) -> bool:
        r = self.request("OPTIONS", url, headers=self._talon_headers(preflight=True))
        ok = r.status_code in (200, 204)
        if not ok:
            log(f"warning: Talon preflight {url} returned {r.status_code}; "
                "POSTing anyway")
        return ok

    # ---- Cloudflare challenge handling -------------------------------------
    @staticmethod
    def _is_cf_challenge(resp) -> bool:
        if resp.status_code not in (403, 503):
            return False
        if (resp.headers.get("cf-mitigated") or "").lower() == "challenge":
            return True
        body = (resp.text or "")[:8000].lower()
        return any(marker in body for marker in (
            "__cf_chl", "challenge-platform", "just a moment",
            # Older CF interstitial / "Attention Required" pages (seen on
            # the HF Space store-login chain) carry none of the above:
            "cf_challenge", "attention required", "/cdn-cgi/challenge",
            "enable javascript and cookies to continue",
        ))

    def _resolve_cfsolve(self) -> tuple[Path | None, Path | None]:
        cfg = self.cfg
        bin_path: Path | None = None
        for cand in [cfg.cfsolve_bin, os.environ.get("CFSOLVE_BIN", "")]:
            if cand and Path(cand).is_file():
                bin_path = Path(cand)
                break
        if bin_path is None and cfg.cfsolve_dir:
            p = Path(cfg.cfsolve_dir) / "target" / "release" / "challenge"
            if p.is_file():
                bin_path = p
        if bin_path is None:
            found = shutil.which("challenge")
            if found:
                bin_path = Path(found)
        prof: Path | None = None
        for cand in [cfg.cfsolve_profile, os.environ.get("CFSOLVE_PROFILE", "")]:
            if cand and Path(cand).is_file():
                prof = Path(cand)
                break
        if prof is None and bin_path is not None:
            for cand in [bin_path.parent.parent / "profiles" / "safari-26-ios.json",
                         Path(cfg.cfsolve_dir) / "profiles" / "safari-26-ios.json"
                         if cfg.cfsolve_dir else Path("")]:
                if str(cand) and cand.is_file():
                    prof = cand
                    break
        return bin_path, prof

    def solve_cf_clearance(self, url: str, *, force_fresh: bool = False) -> str:
        """Return a cf_clearance value.

        Order: manual env/arg -> cfsolve CLI -> browser solver (real Chrome
        through the same proxy, wired via ``browser_cf_solver``). The browser
        fallback covers environments without a native cfsolve build (the HF
        Space is Linux; the bundled binary is macOS arm64). ``force_fresh``
        skips the manual value, used when a retry still hits the challenge
        (clearance is bound to exit IP + UA, so a stale one may not stick).
        """
        if not force_fresh:
            if self.cfg.cf_clearance:
                return self.cfg.cf_clearance
            env_clearance = os.environ.get("CF_CLEARANCE", "").strip()
            if env_clearance:
                return env_clearance
        clearance = self._solve_via_cfsolve(url)
        if clearance:
            return clearance
        solver = getattr(self, "browser_cf_solver", None)
        if solver is not None:
            try:
                got = solver(url, self.proxy)
            except Exception as exc:  # noqa: BLE001 - fallback must not mask the original error
                log(f"browser cf solver failed: {exc}")
                got = None
            if got:
                clearance = got[0]
                browser_ua = got[1] if len(got) > 1 else ""
                browser_hints = got[2] if len(got) > 2 else None
                if clearance:
                    if browser_ua:
                        self.ua = browser_ua
                    if browser_hints:
                        self.browser_hints = browser_hints
                        log(f"browser cf solver: client hints captured ({sorted(browser_hints)})")
                    log(f"browser cf solver: clearance ok ({mask_token(clearance)})")
                    return clearance
        raise EpicError(
            "Cloudflare challenge page hit and no cf_clearance available. "
            "Either build cfsolve (https://github.com/chris124567/cfsolve, "
            "`cargo build --release --bin challenge`) and set CFSOLVE_BIN / "
            "CFSOLVE_PROFILE, or copy cf_clearance from a browser opened "
            "through the same proxy and pass --cf-clearance / $CF_CLEARANCE, "
            "or enable the browser cf solver (EPIC_CF_BROWSER=1).")

    def _solve_via_cfsolve(self, url: str) -> str | None:
        """cfsolve CLI solve; None when unavailable/fails (caller falls back)."""
        bin_path, profile = self._resolve_cfsolve()
        if bin_path is None or profile is None:
            return None
        workdir = Path(tempfile.mkdtemp(prefix="cfsolve-")) / "solve"
        cmd = [str(bin_path), "--page", url, str(workdir), "--solve",
               "--fingerprint", str(profile)]
        if self.proxy:
            cmd += ["--proxy", self.proxy]
        log(f"cfsolve: {' '.join(cmd[:2])} ... (clearance for {url})")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except Exception as exc:  # noqa: BLE001
            log(f"cfsolve failed to run: {exc}")
            return None
        out = proc.stdout or ""
        m = re.search(r"cf_clearance=([^\s\"']+)", out) or \
            re.search(r"cf_clearance[\":=\s]+([A-Za-z0-9_.\-]{30,})", out)
        if not m:
            log(f"cfsolve failed (rc={proc.returncode}). stdout tail: {out[-400:]!r} "
                f"stderr tail: {(proc.stderr or '')[-400:]!r}")
            return None
        clearance = m.group(1)
        # cf_clearance is bound to the profile UA + exit IP: adopt the profile UA.
        prof_ua = self.cfg.cfsolve_ua or os.environ.get("CFSOLVE_UA", "") \
            or profile_user_agent(profile)
        if prof_ua:
            self.ua = prof_ua
            # The profile UA is not the browser UA the captured Chrome
            # Client Hints belong to; drop them rather than mixing.
            self.browser_hints = None
            log(f"cfsolve: clearance ok ({mask_token(clearance)}); UA switched to profile UA")
        return clearance

    def apply_cf_clearance(self, clearance: str, url: str) -> None:
        from urllib.parse import urlparse
        host = urlparse(url).netloc
        for domain in {host, ".epicgames.com", "epicgames.com"}:
            set_cookie(self.sess, "cf_clearance", clearance, domain)

    def request(self, method: str, url: str, *, cf_retry: bool = True, **kw):
        # Central guarantee: every request carries a complete, consistently
        # ordered Chrome-158 header set, regardless of the caller. This also
        # backfills any header a partial caller-supplied dict forgot.
        h = dict(kw.get("headers") or {})
        present = {k.lower() for k in h}
        for key, value in browser_base_headers(kind="api",
                                               locale=self.cfg.locale).items():
            if key.lower() not in present:
                h[key] = value
                present.add(key.lower())
        if "user-agent" not in present:
            h["user-agent"] = self.ua
        if kw.get("json") is not None:
            # libcurl would add Content-Length at the very end; a browser sends
            # it between accept-language and content-type.
            body = json.dumps(kw["json"], separators=(",", ":")).encode()
            h["content-length"] = str(len(body))
        kw["headers"] = strip_forbidden_headers(h)
        resp = self._send(method, url, kw)
        attempts = getattr(self, "_cf_attempts", None)
        if attempts is None:
            attempts = self._cf_attempts = {}
        # 429 / CF-challenge handling. Hammering a rate-limited exit IP with
        # immediate re-solves makes both worse, so pace retries with
        # exponential backoff (+jitter), honouring Retry-After when present.
        # A clearance is bound to the solving exit IP + UA + TLS fingerprint;
        # on a rotating proxy the first retry can still be challenged, so
        # re-solve fresh (up to 3 rounds) instead of giving up at once.
        rate_retries = 0
        while True:
            if getattr(resp, "status_code", None) == 429 and rate_retries < 3:
                rate_retries += 1
                wait_s = _retry_after_seconds(resp)
                if wait_s is None:
                    wait_s = min(90.0, 10.0 * (2 ** (rate_retries - 1)))
                wait_s = min(wait_s, 120.0) + random.uniform(0, 3)
                log(f"429 on {url}; backing off {wait_s:.0f}s "
                    f"(retry {rate_retries}/3)")
                time.sleep(wait_s)
                resp = self._send(method, url, kw)
                continue
            # Store-zone clearances minted by the solver browser do not stick
            # for curl (fingerprint coherence): capping store URLs at 2 solves
            # avoids burning minutes per request in a hopeless loop — the
            # caller falls back to executing the store flow in a real browser.
            cf_cap = 2 if "store.epicgames.com" in url else 3
            if not (cf_retry and self._is_cf_challenge(resp) and attempts.get(url, 0) < cf_cap):
                break
            attempts[url] = attempts.get(url, 0) + 1
            self._cf_tried_for.add(url)
            pace = (0.0, 8.0, 20.0)[min(attempts[url] - 1, 2)]
            if pace:
                log(f"pacing {pace:.0f}s before cf re-solve for {url}")
                time.sleep(pace + random.uniform(0, 2))
            log(f"Cloudflare challenge on {url} -> solving cf_clearance "
                f"(attempt {attempts[url]}/{cf_cap})")
            clearance = self.solve_cf_clearance(url, force_fresh=attempts[url] > 1)
            self.apply_cf_clearance(clearance, url)
            resp = self._send(method, url, kw)
        return resp

    def _send(self, method: str, url: str, kw: dict):
        """One HTTP round-trip with transport-error retries.

        The rotating proxy occasionally hands back a dead/slow exit: curl
        then fails with (28) timeout / connection reset and 0 bytes. A
        fresh connection usually lands on a working exit, so retry the
        same request a couple of times before giving up to the caller.
        """
        kw.setdefault("timeout", 30)
        # Match the TLS fingerprint to the adopted browser UA (see
        # _impersonate_for_ua); cached per UA string on the instance.
        ua_now = getattr(self, "ua", "")
        cache_key = getattr(self, "_impersonate_ua", None)
        if ua_now != cache_key:
            self._impersonate_ua = ua_now
            self._impersonate = _impersonate_for_ua(ua_now)
            if self._impersonate:
                log(f"impersonate: {self._impersonate} (UA: {str(ua_now)[:80]})")
        if getattr(self, "_impersonate", None) and "impersonate" not in kw:
            kw = {**kw, "impersonate": self._impersonate}
        last: BaseException | None = None
        for attempt in range(1, 4):
            try:
                return self.sess.request(method, url, **kw)
            except Exception as exc:  # noqa: BLE001 - transport failures only reach here
                last = exc
                if "impersonate" in kw and "impersonate" in str(exc).lower():
                    # This curl_cffi build lacks that target: drop to the
                    # session default instead of failing every request.
                    kw = {k: v for k, v in kw.items() if k != "impersonate"}
                    self._impersonate = None
                    continue
                if attempt == 3:
                    raise
                log(f"transport error on {method} {url}: {str(exc)[:120]}; "
                    f"retrying ({attempt}/2)")
                time.sleep(2 * attempt)
        raise last  # pragma: no cover - loop always returns or raises

    # ---- bootstrap ----------------------------------------------------------
    def bootstrap(self) -> dict:
        log(f"transport={self.transport} proxy={'yes' if self.proxy else 'no'}")
        r = self.request("GET", self.login_url,
                         headers=self._document_headers(referer=f"{STORE}{PDP_PATH}"))
        if self._is_cf_challenge(r):
            raise EpicError("Cloudflare challenge on id/login persisted after clearance attempt")
        self._reset_page_timer()
        # /id/api/analytics sets EPIC_DEVICE + XSRF-TOKEN cookies (HAR #168).
        # In the HAR this one GET has no x-epic-event-* and an empty
        # strategy-flags value; matching that is important for consistency.
        r = self.request("GET", f"{WWW}/id/api/analytics",
                         headers=self.id_headers(referer=self.login_url,
                                                 suggested_login_id=True,
                                                 analytics=True))
        if cookie_value(self.sess, "XSRF-TOKEN") is None:
            # Some flows set it on the client call; try once more below.
            log("warning: no XSRF-TOKEN cookie after analytics; continuing")
        info: dict[str, object] = {}
        r = self.request("GET",
                         f"{WWW}/id/api/client/{CLIENT_ID}?redirectUrl={quote(self.purchase_intent_url, safe='')}",
                         headers=self.id_headers(referer=self.login_url, flow="login"))
        if r.status_code != 200:
            raise EpicError(f"/id/api/client failed: {r.status_code} {r.text[:300]}")
        info["client"] = r.json()
        # The register SPA is a client-side route: subsequent calls use the
        # register URL as Referer, exactly like the HAR.
        r = self.request("GET", f"{WWW}/id/api/age-gate",
                         headers=self.id_headers(referer=self.register_url,
                                                 entrypoint="ACCOUNT_LOGIN_OPEN"))
        info["age_gate"] = r.json() if r.status_code == 200 else {}
        r = self.request("GET", f"{WWW}/id/api/account/displayName/generate",
                         headers=self.id_headers(referer=self.register_url,
                                                 entrypoint="ACCOUNT_LOGIN_OPEN"))
        if r.status_code == 200 and r.json().get("displayName"):
            self.display_name = r.json()["displayName"]
        else:
            self.display_name = rand_display_name_fallback()
        log(f"bootstrap ok: client={info['client'].get('clientName')} "
            f"ip-country={info['age_gate'].get('country')} displayName={self.display_name}")
        return info

    # ---- Talon --------------------------------------------------------------
    def _browser_mint(self) -> str:
        """Mint a genuine Talon xal/rqdata pair with a real (Playwright) browser.

        Loads the register page, lets talon_sdk.js run init/execute, and
        captures the last /v1/init/execute request+response. The browser runs
        on this machine, so Talon sees the same egress IP as our HTTP calls.
        Returns the h_captcha.data (rqdata) and stores session/xal/ewa/kid.
        """
        from playwright.sync_api import sync_playwright

        captured: dict = {"executes": []}

        def on_response(resp):
            try:
                if "/v1/init/execute" in resp.url:
                    captured["executes"].append((resp.request.post_data, resp.text()))
            except Exception:
                pass

        with sync_playwright() as pw:
            browser = None
            errors = []
            launch_args = ["--disable-blink-features=AutomationControlled"]
            # Headed mode (EPIC_BROWSER_HEADLESS=0) is less often flagged by
            # hCaptcha, so the widget can auto-validate and Talon fires.
            headless = os.environ.get("EPIC_BROWSER_HEADLESS", "1") != "0"
            for launch_kw in ({"args": launch_args}, {"channel": "chrome", "args": launch_args}):
                try:
                    browser = pw.chromium.launch(headless=headless, **launch_kw)
                    break
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc)[:160])
            if browser is None:
                raise EpicError(f"browser talon mint: cannot launch chromium: {errors}")
            ctx_kwargs: dict = {"user_agent": self.ua, "locale": "en-US",
                                "viewport": {"width": 1440, "height": 900}}
            if self.proxy:
                ctx_kwargs["proxy"] = {"server": self.proxy}
            ctx = browser.new_context(**ctx_kwargs)
            # Light anti-detection so the embedded hCaptcha widget loads and
            # auto-validates (plain headless Chromium is otherwise flagged and
            # the Talon SDK never fires /v1/init/execute).
            ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
                "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});"
                "window.chrome=window.chrome||{runtime:{}};"
            )
            page = ctx.new_page()
            page.on("response", on_response)
            try:
                for attempt in range(3):
                    self._browser_drive(page)
                    deadline = time.time() + 60
                    while time.time() < deadline and not captured["executes"]:
                        page.wait_for_timeout(500)
                    if captured["executes"]:
                        page.wait_for_timeout(3000)  # settle: take the last execute
                        break
                    log(f"browser-mint: no Talon execute captured, retrying drive "
                        f"({attempt + 2}/3)")
            finally:
                browser.close()
        if not captured["executes"]:
            raise EpicError("browser talon mint: no /v1/init/execute captured from the register page")
        req_json, resp_text = captured["executes"][-1]
        req = json.loads(req_json)
        resp = json.loads(resp_text)
        self.talon_session_wrapper = req.get("session")
        self.talon_xal = req.get("xal", "") or ""
        self.talon_ewa = req.get("ewa", self.talon_ewa)
        self.talon_kid = req.get("kid", self.talon_kid)
        data = (((resp or {}).get("h_captcha") or {}).get("data") or "")
        sess = ((self.talon_session_wrapper or {}).get("session") or {})
        log(f"browser talon mint ok: session={sess.get('id')} ip={sess.get('ip_address')} "
            f"xal_len={len(self.talon_xal)} rqdata_len={len(data)} executes={len(captured['executes'])}")
        return data

    def _browser_drive(self, page) -> None:
        """Drive the register SPA (DOB -> email -> details -> submit) so the
        Talon SDK fires /v1/init/execute, exactly as in the HAR browser flow.
        Best-effort per step; success is judged by the captured execute."""
        import calendar as _calendar

        ident = getattr(self, "_identity_hint", None) or {
            "email": f"dryrun{random.randint(100, 999)}@{self.cfg.mail_domain or DEFAULT_MAIL_DOMAIN}",
            "password": rand_password(),
            "first_name": rand_name(),
            "last_name": rand_name(),
            "display_name": self.display_name or rand_display_name_fallback(),
        }
        dob = self.cfg.dob.split("-")
        month_name = _calendar.month_name[int(dob[1])] if len(dob) == 3 else "January"
        day_num = str(int(dob[2])) if len(dob) == 3 else "1"
        year_num = dob[0] if len(dob) == 3 else "2000"

        def step(label, fn):
            try:
                fn()
                log(f"browser-mint step ok: {label}")
            except Exception as exc:  # noqa: BLE001
                log(f"browser-mint step failed: {label}: {str(exc)[:180]}")

        def fill_first(selectors, value):
            for sel in selectors:
                loc = page.locator(sel)
                if loc.count():
                    loc.first.fill(value, timeout=8000)
                    return True
            return False

        def click_continue():
            # The submit button stays disabled until the embedded hCaptcha
            # widget validates; wait for it to enable, then click. Fall back
            # to the Continue-role button or a forced form submit.
            btn = page.locator("#btn-submit, button[type='submit']").first
            try:
                btn.wait_for(state="enabled", timeout=20000)
                btn.click(timeout=8000)
                return
            except Exception:
                pass
            cont = page.get_by_role("button", name="Continue", exact=False)
            if cont.count():
                cont.first.click(timeout=8000)
                return
            page.evaluate("() => { const f = document.querySelector('form');"
                          " if (f && f.requestSubmit) f.requestSubmit();"
                          " else if (f) f.submit(); }")

        def goto_step():
            last_exc = None
            for _attempt in range(3):
                try:
                    page.goto(self.register_url, wait_until="domcontentloaded", timeout=90000)
                    return
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    page.wait_for_timeout(2000)
            raise last_exc

        step("goto register", goto_step)

        def dob_step():
            page.get_by_text("Enter your date of birth").wait_for(timeout=60000)
            page.get_by_label("Month", exact=False).first.click(timeout=8000)
            page.wait_for_timeout(600)
            page.get_by_role("option", name=month_name, exact=True).first.click(timeout=8000)
            page.locator("input[name='day']").fill(day_num, timeout=8000)
            page.locator("input[name='year']").fill(year_num, timeout=8000)
            click_continue()

        step("date-of-birth", dob_step)

        def email_step():
            # Email-entry step (skipped automatically when the details form is shown)
            if page.locator("input[name='name']").count():
                return
            page.locator("input[name='email'], input[type='email']").first.wait_for(timeout=40000)
            fill_first(["input[name='email']", "input[type='email']"], ident["email"])
            click_continue()
            page.locator("input[name='name']").wait_for(timeout=40000)

        step("email", email_step)

        def details_step():
            fill_first(["input[name='name']"], ident["first_name"])
            fill_first(["input[name='lastName']"], ident["last_name"])
            fill_first(["input[name='password']", "input[type='password']"], ident["password"])
            fill_first(["input[name='displayName']"], ident["display_name"])
            tos = page.locator("input[name='tos']")
            if tos.count() and not tos.first.is_checked():
                tos.first.check(timeout=8000)
            # Option 1: solve hCaptcha via NoneCap and inject the response so
            # the submit button enables and Talon's /v1/init/execute fires.
            try:
                solve = self.solve_hcaptcha(self.talon_sitekey(), "", self.register_url)
                js = """([token]) => {
                    var names = ['h-captcha-response','g-hcaptcha-response','hcaptcha-response'];
                    names.forEach(function (n) {
                        var sel = "textarea[name='" + n + "'], input[name='" + n + "']";
                        document.querySelectorAll(sel).forEach(function (el) {
                            el.value = token;
                            el.dispatchEvent(new Event('input', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                        });
                    });
                    document.querySelectorAll("button[type='submit'], #btn-submit")
                        .forEach(function (b) { b.disabled = false; });
                }"""
                page.evaluate(js, [solve.token])
                log("browser-mint: injected NoneCap hCaptcha response")
            except Exception as exc:
                log(f"browser-mint: captcha solve/inject failed: {str(exc)[:120]}")
            click_continue()

        step("details+submit", details_step)

    def talon_init(self) -> dict:
        if self.cfg.talon_mode == "browser":
            # Session/xal are minted by talon_execute() via _browser_mint();
            # nothing to do here (avoids a second, divergent HTTP session).
            return self.talon_session_wrapper or {}
        payload = {"flow_id": "registration_prod", "url": self.register_url}
        self._talon_preflight(f"{TALON}/v1/init")
        r = self.request("POST", f"{TALON}/v1/init", json=payload,
                         headers=self._talon_headers())
        if r.status_code != 200:
            raise EpicError(f"talon /v1/init failed: {r.status_code} {r.text[:300]}")
        data = r.json()
        session = data.get("session") or {}
        self.talon_session_wrapper = {"session": session, "signature": data.get("signature", "")}
        sitekey = (((session.get("plan") or {}).get("h_captcha") or {}).get("site_key") or "")
        log(f"talon init ok: session={session.get('id')} ip={session.get('ip_address')} sitekey={sitekey}")
        return self.talon_session_wrapper

    def _talon_xal(self) -> str:
        cfg = self.cfg
        if cfg.talon_xal_empty:
            return ""
        if cfg.talon_xal:
            return cfg.talon_xal
        if cfg.talon_xal_file:
            return Path(cfg.talon_xal_file).read_text(encoding="utf-8").strip()
        env_file = os.environ.get("TALON_XAL_FILE", "")
        if env_file:
            return Path(env_file).read_text(encoding="utf-8").strip()
        # Synthesized blob with the same shape/size as the browser SDK payload.
        # /v1/init/execute accepted empty/short/random xal in live probes
        # (2026-12-11) and still issued h_captcha data; if Epic tightens this,
        # pass a fresh recorded xal via --talon-xal-file.
        return base64.b64encode(secrets.token_bytes(9200)).decode()

    def talon_execute(self) -> str:
        """POST /v1/init/execute -> h_captcha.data (enterprise rqdata)."""
        if self.cfg.talon_mode == "browser":
            return self._browser_mint()
        if self.talon_session_wrapper is None:
            self.talon_init()
        self.talon_xal = self._talon_xal()
        payload = {"session": self.talon_session_wrapper, "xal": self.talon_xal,
                   "ewa": self.talon_ewa, "kid": self.talon_kid}
        self._talon_preflight(f"{TALON}/v1/init/execute")
        r = self.request("POST", f"{TALON}/v1/init/execute", json=payload,
                         headers=self._talon_headers())
        if r.status_code != 200:
            raise EpicError(f"talon /v1/init/execute failed: {r.status_code} {r.text[:300]}")
        data = (((r.json() or {}).get("h_captcha") or {}).get("data") or "")
        log(f"talon execute ok: rqdata len={len(data)}")
        return data

    def talon_sitekey(self) -> str:
        if not self.talon_session_wrapper:
            self.talon_init()
        session = (self.talon_session_wrapper or {}).get("session") or {}
        return (((session.get("plan") or {}).get("h_captcha") or {}).get("site_key")
                or "b364b1fd-e3d8-4d24-8c41-77a19604b00d")

    # ---- hCaptcha solving -----------------------------------------------------
    def solve_hcaptcha(self, sitekey: str, rqdata: str, page_url: str) -> SolveResult:
        cfg = self.cfg
        solver = cfg.solver
        if solver == "auto":
            # NoneCap first: returns resp_key + user_agent and supports --proxy.
            if (cfg.hcaptcha_script_dir / "nonecap_solve.py").is_file():
                solver = "nonecap"
            elif (cfg.hcaptcha_script_dir / "vanish_solve.py").is_file():
                solver = "vanish"
            else:
                raise EpicError(
                    f"no hcaptcha solver scripts under {cfg.hcaptcha_script_dir}; "
                    "pass --hcaptcha-script-dir or --solver manual")
        if solver == "manual":
            token = input("Paste hCaptcha P1_ token: ").strip()
            resp_key = input("Paste resp_key (E1_..., Enter to skip): ").strip()
            if not token.startswith("P1_"):
                raise EpicError("manual token does not start with P1_")
            return SolveResult(token=token, resp_key=resp_key)

        script_name = "nonecap_solve.py" if solver == "nonecap" else "vanish_solve.py"
        script = cfg.hcaptcha_script_dir / script_name
        if not script.is_file():
            raise EpicError(f"solver script not found: {script}")
        work = Path(tempfile.mkdtemp(prefix="hcaptcha-"))
        cmd = [sys.executable, str(script),
               "--url", page_url, "--sitekey", sitekey,
               "--log-dir", str(work / "logs"), "--out-dir", str(work / "results")]
        if rqdata:
            cmd += ["--rqdata", rqdata, "--type", "hcaptcha_enterprise"]
        cmd += ["--user-agent", self.ua]
        solve_proxy = cfg.solver_proxy or cfg.proxy
        if solver == "nonecap":
            if solve_proxy:
                # NoneCap API: hcaptcha_enterprise accepts "proxy" (URL string).
                # Enterprise tokens are validated against the IP that solved
                # them, so the solver must egress from the same exit as Talon
                # and the account POST.
                cmd += ["--proxy", solve_proxy]
                log(f"hcaptcha: NoneCap enterprise proxy={mask_proxy(solve_proxy)} "
                    "(token is minted from this exit IP)")
            else:
                log("warning: no proxy for NoneCap — the token is minted from "
                    "NoneCap's pool and Epic may reject it as captcha_invalid; "
                    "set EPIC_PROXY (EPIC_SOLVER_PROXY should match it)")
            if (cfg.solver_proxy and cfg.proxy
                    and cfg.solver_proxy != cfg.proxy):
                log("warning: EPIC_SOLVER_PROXY differs from EPIC_PROXY; the token's "
                    "exit IP will not match the Talon session/account POST IP — "
                    "enterprise solves need one exit for all three")
        elif solver == "vanish" and solve_proxy:
            log("warning: VanishCaptcha script has no --proxy; solver IP will differ from "
                "the Talon session IP (NoneCap is recommended with a proxy)")
        log(f"hcaptcha: solving via {solver} (sitekey={sitekey}, rqdata={'yes' if rqdata else 'no'})")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        latest = work / "results" / "latest.json"
        token = resp_key = solver_ua = ""
        if latest.is_file():
            try:
                artifact = json.loads(latest.read_text(encoding="utf-8"))
                solve = artifact.get("solve") or {}
                token = solve.get("token") or ""
                resp_key = solve.get("resp_key") or ""
                solver_ua = solve.get("user_agent") or ""
            except Exception:
                pass
        if not token:
            m = re.search(r"(P1_[A-Za-z0-9_\-\.]+)", proc.stdout or "")
            if m:
                token = m.group(1)
        if not token:
            raise EpicError(
                f"hcaptcha solve failed (rc={proc.returncode}). "
                f"stdout tail: {(proc.stdout or '')[-600:]!r} stderr tail: {(proc.stderr or '')[-400:]!r}")
        result = SolveResult(token=token, resp_key=resp_key, user_agent=solver_ua)
        log(f"hcaptcha solved: token={mask_token(token)} resp_key={'yes' if resp_key else 'no'}")
        return result

    def build_captcha_wrapper(self, solve: SolveResult) -> str:
        plan_result: dict[str, str] = {"value": solve.token}
        if solve.resp_key:
            plan_result["resp_key"] = solve.resp_key
        wrapper = {
            "session_wrapper": self.talon_session_wrapper,
            "plan_results": {"h_captcha": plan_result},
            "xal": self.talon_xal,
            "ewa": getattr(self, "talon_ewa", self.cfg.talon_ewa),
            "kid": getattr(self, "talon_kid", self.cfg.talon_kid),
        }
        log(f"captcha wrapper: keys={sorted(wrapper.keys())} "
            f"session_wrapper_keys={sorted((self.talon_session_wrapper or {}).keys())} "
            f"xal_len={len(self.talon_xal)} h_captcha_keys={sorted(plan_result.keys())}")
        raw = json.dumps(wrapper, separators=(",", ":")).encode()
        return base64.b64encode(raw).decode()

    # ---- registration ---------------------------------------------------------
    def _account_payload(self, identity: dict, captcha: str | None) -> dict:
        body = {
            "country": self.cfg.country,
            "name": identity["first_name"],
            "lastName": identity["last_name"],
            "displayName": identity["display_name"],
            "email": identity["email"],
            "password": identity["password"],
            "rememberMe": True,
            "createdForClientId": CLIENT_ID,
            "dateOfBirth": self.cfg.dob,
        }
        if captcha:
            body["captcha"] = captcha
        return body

    def _post_account(self, identity: dict, captcha: str | None):
        body = self._account_payload(identity, captcha)
        return self.request("POST", f"{WWW}/id/api/account", json=body,
                            headers=self.id_headers(json_body=True))

    def _register_from_captcha_file(self, identity: dict, mail: TempMail, mailbox: dict) -> None:
        """Register using a captcha token + Talon session captured from a REAL
        browser (see capture_captcha.py). Epic's hCaptcha Enterprise tokens are
        bound to the browser instance that solved them, so third-party solver
        tokens are rejected; replaying a genuine captured session is the
        reliable path."""
        data = json.loads(Path(self.cfg.captcha_file).read_text(encoding="utf-8"))
        token = data.get("token", "")
        if not token.startswith("P1_"):
            raise EpicError(f"captcha file has no P1_ token: {self.cfg.captcha_file}")
        self.talon_session_wrapper = data.get("session_wrapper") or self.talon_session_wrapper
        self.talon_xal = data.get("xal", "") or self.talon_xal
        self.talon_ewa = data.get("ewa", self.talon_ewa)
        self.talon_kid = data.get("kid", self.talon_kid)
        solve = SolveResult(token=token, resp_key=data.get("resp_key", ""),
                            user_agent=data.get("user_agent", ""))
        if not solve.resp_key:
            log("warning: captured captcha has no E1_ resp_key — hCaptcha passed passively; "
                "Epic's HAR-proven wrapper includes resp_key, so this token may be rejected. "
                "Recapture when hCaptcha shows an interactive challenge.")
        wrapper = self.build_captcha_wrapper(solve)
        r = self._post_account(identity, wrapper)
        body: dict = {}
        try:
            body = r.json() or {}
        except Exception:
            pass
        err = body.get("errorCode") or ""
        log(f"POST /id/api/account (captcha file): {r.status_code} {err or 'ok'}")
        if r.status_code == 200:
            return
        if "captcha" in err.lower():
            raise EpicError(
                "captcha file token rejected — it is bound to the browser session that "
                "solved it and may have expired or been used already; capture a fresh one")
        self._finish_registration(identity, mail, mailbox)

    def register(self, identity: dict, mail: TempMail, mailbox: dict) -> None:
        self._identity_hint = identity  # browser Talon mint drives the real form
        if self.cfg.captcha_file:
            self._register_from_captcha_file(identity, mail, mailbox)
            return
        self.talon_init()
        last_err = ""
        for attempt in range(1, self.cfg.captcha_attempts + 1):
            rqdata = self.talon_execute() if self.cfg.use_rqdata else ""
            if not self.cfg.use_rqdata:
                self.talon_execute()  # still mint xal/session state; discard data
            solve = self.solve_hcaptcha(self.talon_sitekey(), rqdata, self.register_url)
            if solve.user_agent and solve.user_agent != self.ua:
                # Sites that verify resp_key/tokens expect the solver's UA.
                log("adopting solver-returned User-Agent for account submission")
                self.ua = solve.user_agent
            wrapper = self.build_captcha_wrapper(solve)
            r = self._post_account(identity, wrapper)
            body: dict = {}
            try:
                body = r.json() or {}
            except Exception:
                body = {}
            err = body.get("errorCode") or ""
            log(f"POST /id/api/account attempt {attempt}: {r.status_code} {err or 'ok'}")
            if r.status_code == 200:
                return  # already verified / created, nothing else to do
            if err.endswith("email_verification_required"):
                break  # expected path -> verify by mail code
            if "invalid_email" in err:
                raise EpicError(
                    f"Epic rejected the mail domain: {body.get('message')} "
                    f"(domain={identity['email'].partition('@')[2]}). "
                    "Try another --domain (gmo.cc.cd worked in the HAR).")
            last_err = f"{r.status_code} {err} {body.get('message', '')}".strip()
            if "captcha" in err.lower() and attempt < self.cfg.captcha_attempts:
                log("captcha rejected; re-executing Talon and re-solving (same Talon session)")
                continue
            raise EpicError(f"account creation rejected: {last_err} body={str(body)[:400]}")
        else:
            raise EpicError(f"account creation failed after captcha attempts: {last_err}")

        self._finish_registration(identity, mail, mailbox)

    def _finish_registration(self, identity: dict, mail: TempMail, mailbox: dict) -> None:
        """Email verification + final account POST (shared by all solve paths).

        Email verification loop (HAR #318 -> #319)
        """
        tried: set[str] = set()
        for _ in range(3):
            if self.cfg.manual_code:
                code = input("Enter the 6-digit verification code: ").strip()
            else:
                code = mail.wait_code(mailbox["address"], mailbox["token"],
                                      timeout=self.cfg.mail_timeout, tried=tried)
            tried.add(code)
            log(f"verification code received ({mask_token(code)}), submitting")
            r = self.request("POST", f"{WWW}/id/api/email/verify",
                             json={"verificationCode": code},
                             headers=self.id_headers(json_body=True))
            if r.status_code == 204:
                break
            log(f"email verify failed: {r.status_code} {r.text[:200]}; waiting for a fresh code")
            if self.cfg.manual_code:
                raise EpicError("email verification code rejected")
        else:
            raise EpicError("email verification failed (no accepted code)")

        # Final POST: retry transient rejections (CF 403 / rate limit / 5xx).
        r = self._post_account(identity, None)
        for attempt in range(1, 3):
            if r.status_code == 200 or not (r.status_code in (403, 408, 429)
                                           or r.status_code >= 500):
                break
            log(f"final account POST returned {r.status_code}; retrying ({attempt}/2)")
            time.sleep(2 * attempt)
            r = self._post_account(identity, None)
        if r.status_code != 200:
            raise EpicError(f"final account creation failed: {r.status_code} {r.text[:400]}")
        log("account created")

    # ---- store login + purchase ----------------------------------------------
    def _drop_cookies(self, name: str) -> None:
        """Remove every cookie with ``name`` from the jar (best-effort)."""
        cookies = self.sess.cookies
        try:
            cookies.delete(name)
            return
        except Exception:
            pass
        jar = getattr(cookies, "jar", None)
        if jar is not None:
            try:
                for c in list(jar):
                    if c.name == name:
                        try:
                            jar.clear(c.domain, c.path, c.name)
                        except Exception:
                            pass
                return
            except Exception:
                pass

    def _cookie_diag(self) -> str:
        """Names+domains of cookies in the jar (values never logged)."""
        jar = getattr(self.sess.cookies, "jar", None)
        try:
            if jar is not None:
                return ", ".join(sorted({f"{c.name}@{c.domain}" for c in jar}))
            return ", ".join(sorted({f"{c.name}@{c.domain}" for c in self.sess.cookies}))
        except Exception:
            return "(unavailable)"

    def store_login(self) -> None:
        # HAR #320: registration redirect for the store client. Each step is
        # status/final-URL logged: on an unattended host (HF Space) the 401
        # that used to surface at the end was undiagnosable without knowing
        # which step silently redirected to the login page.
        self._cf_attempts.clear()
        # A guest PDP load sets EPIC_AUTH_SKIP on the store domain, after
        # which /auth/login skips SSO entirely and no store session is ever
        # established (step3 then 401s forever). Never enter the chain with
        # it in the jar (it also leaks across whole-flow retries).
        self._drop_cookies("EPIC_AUTH_SKIP")
        log(f"store login cookies before chain: {self._cookie_diag()}")
        r = self.request("GET",
                         f"{WWW}/id/api/redirect?redirectUrl={quote(self.purchase_intent_url, safe='')}"
                         f"&flow=register&clientId={CLIENT_ID}",
                         headers=self.id_headers(referer=self.register_url))
        log(f"store login step1 id/redirect: {r.status_code} -> {getattr(r, 'url', '')[:120]}")
        if r.status_code >= 400 and self._is_cf_challenge(r):
            raise EpicError("Cloudflare challenge persisted after store login chain")
        return_path = quote(f"{PDP_PATH}?purchaseIntentId={SANDBOX_ID}|{self.cfg.offers[-1]}"
                            f"&lang={self.cfg.locale}", safe="")
        auth_url = (f"{STORE}/auth/login?returnPath={return_path}"
                    f"&clientId={CLIENT_ID}&prompt=none")

        def _step2():
            resp = self.request("GET", auth_url,
                                headers=self._document_headers(
                                    referer=self.purchase_intent_url, site="same-site"))
            url = getattr(resp, "url", "") or ""
            log(f"store login step2 store/auth: {resp.status_code} -> {url[:120]}")
            if resp.status_code >= 400 and self._is_cf_challenge(resp):
                raise EpicError("Cloudflare challenge persisted after store login chain")
            return resp, url

        r, final_url = _step2()
        if "/id/login" in final_url:
            # prompt=none bounced: step1's id/api/redirect answers 200 with a
            # browser-side redirect page, so curl never performed the chain
            # that establishes the store session. Loading the PDP directly
            # makes the store run that chain itself (auth -> www authorize
            # -> callback sets store cookies); then retry step2 once.
            log(f"store login step2 bounced to id/login; cookies: {self._cookie_diag()}; "
                "loading PDP to establish store session, then retrying step2")
            self._acquire_store_csrf()
            r, final_url = _step2()
            if "/id/login" in final_url:
                raise EpicError("store auth redirected to login page even after PDP load "
                                f"(SSO session missing; cookies: {self._cookie_diag()}) "
                                "— re-run bootstrap/registration session")
        r = self._store_account()
        if r.status_code in (401, 403) and not self._is_cf_challenge(r):
            # The PDP load mints egs-csrf + store session cookies; acquire
            # them automatically, then ask once more before failing.
            log(f"store login step3 account: {r.status_code}; loading PDP to acquire "
                "egs-csrf/session cookies, then retrying")
            self._acquire_store_csrf()
            r = self._store_account()
        if r.status_code != 200:
            raise EpicError(f"store session not authenticated after login chain: "
                            f"{r.status_code} {r.text[:300]}")
        acct = r.json()
        log(f"store login ok: account={acct.get('accountId') or acct.get('id') or '(authenticated)'}")
        if not cookie_value(self.sess, "egs-csrf"):
            self._acquire_store_csrf()

    def _store_account(self):
        return self.request("GET", f"{STORE}/proxy/api/account?locale={self.cfg.locale}",
                            headers=self.store_headers(referer=self.purchase_intent_url))

    def _acquire_store_csrf(self) -> None:
        """Load the purchase-intent PDP so the store mints egs-csrf + session cookies."""
        r = self.request("GET", self.purchase_intent_url,
                         headers=self._document_headers(referer=f"{STORE}/",
                                                        site="same-origin"))
        log(f"store PDP (egs-csrf acquire): {r.status_code} -> {getattr(r, 'url', '')[:120]}")
        # The (guest) PDP load plants EPIC_AUTH_SKIP; drop it so the next
        # /auth/login attempt runs the real SSO chain instead of skipping.
        self._drop_cookies("EPIC_AUTH_SKIP")

    # purchase primitives (kept small for testing)
    def offer_status(self, offer_id: str) -> str:
        r = self.request("POST", f"{STORE}/proxy/api/purchase/offer-entitlements",
                         json={"offers": [{"offerId": offer_id, "sandboxId": SANDBOX_ID}]},
                         headers=self.store_headers(referer=self.purchase_intent_url, json_body=True))
        if r.status_code != 200:
            raise EpicError(f"offer-entitlements failed for {offer_id}: {r.status_code} {r.text[:300]}")
        results = (r.json() or {}).get("results") or []
        return results[0].get("status", "") if results else ""

    def offer_pricing(self, offer_id: str) -> dict:
        r = self.request("POST", f"{STORE}/proxy/api/purchase/bulk-pricing",
                         json={"country": self.cfg.country, "locale": self.cfg.locale,
                               "offers": [{"offerId": offer_id, "sandboxId": SANDBOX_ID}]},
                         headers=self.store_headers(referer=self.purchase_intent_url, json_body=True))
        if r.status_code != 200:
            raise EpicError(f"bulk-pricing failed for {offer_id}: {r.status_code} {r.text[:300]}")
        pricing = ((r.json() or {}).get("pricing") or {}).get(f"{SANDBOX_ID}:{offer_id}") or {}
        return pricing.get("price") or {}

    def quick_purchase(self, offer_id: str) -> dict:
        referer = f"{STORE}{'' if offer_id == self.cfg.offers[-1] else PDP_PATH}"
        if offer_id == self.cfg.offers[-1]:
            referer = self.purchase_intent_url
        r = self.request("POST", f"{STORE}/proxy/api/purchase/quick-purchase",
                         json={"country": self.cfg.country,
                               "lineOffers": [{"offerId": offer_id, "namespace": SANDBOX_ID}],
                               "salesChannel": "MacOS-Store-EGSWebV2"},
                         headers=self.store_headers(referer=referer, json_body=True))
        if r.status_code != 200:
            raise EpicError(f"quick-purchase failed for {offer_id}: {r.status_code} {r.text[:300]}")
        data = r.json() or {}
        if data.get("quickPurchaseStatus") != "SUCCESS":
            raise EpicError(f"quick-purchase not SUCCESS for {offer_id}: {data}")
        return data

    def add_to_cart(self, offer_id: str) -> dict:
        """Add an offer to the store cart (POST /proxy/api/cart, as in the HAR)."""
        r = self.request("POST", f"{STORE}/proxy/api/cart",
                         json={"offerId": offer_id, "sandboxId": SANDBOX_ID},
                         headers=self.store_headers(referer=self.purchase_intent_url, json_body=True))
        if r.status_code not in (200, 201):  # live API answers 201 Created
            raise EpicError(f"cart add failed for {offer_id}: {r.status_code} {r.text[:300]}")
        return r.json() or {}

    def claim_offers(self, actions: list[dict] | None = None) -> list[dict]:
        """Buy the offers; already-bought ones are skipped (retry-safe).

        `actions` is a previous partial result: its quick_purchases are kept
        and not repeated when the offer already reads OWNED.
        """
        """Store purchase (pure HTTP, no browser):

        1. quick-purchase every offer except the last — the Discord offer
           (41d30a...) is purchased first;
        2. add the promo (last offer, 1cc324...) to the cart;
        3. quick-purchase the promo too (HAR-proven final step — the promo
           code email is only issued after this purchase completes).

        Each step verifies the price is a free CLAIM first.
        """
        actions = list(actions or [])
        offers = self.cfg.offers
        if not offers:
            raise EpicError("no offers configured")
        done = {a.get("offerId") for a in actions if a.get("action") == "quick_purchase"}
        if done:
            log(f"resuming claim: {len(done)} offer(s) already handled")
        # Validate every price up front: all must be free CLAIMs.
        for offer_id in offers:
            price = self.offer_pricing(offer_id)
            if price.get("type") != "CLAIM" or price.get("rawPrice") not in (0, "0", 0.0):
                raise EpicError(f"refusing non-free offer {offer_id}: price={price}")
        # 1. quick-purchase every offer except the last (Discord offer first).
        for offer_id in offers[:-1]:
            if offer_id in done or self.offer_status(offer_id) == "OWNED":
                log(f"offer {offer_id} already owned; skipping quick-purchase")
                continue
            data = self.quick_purchase(offer_id)
            actions.append({"offerId": offer_id, "action": "quick_purchase",
                            "transactionId": data.get("transactionId", "")})
            log(f"purchased offer {offer_id} tx={actions[-1]['transactionId']}")
        # 2. add the promo (last offer) to the cart. On a resumed run the
        #    cart-add may already have happened: repeating it can fail the
        #    whole claim ("already in cart"), so skip when already recorded.
        promo = offers[-1]
        if any(a.get("offerId") == promo and a.get("action") == "add_to_cart" for a in actions):
            log(f"promo offer {promo} already in cart (resumed); skipping cart add")
        else:
            cart_item = self.add_to_cart(promo)
            actions.append({"offerId": promo, "action": "add_to_cart",
                            "cartItemId": cart_item.get("id", ""),
                            "quantity": cart_item.get("quantity", 1)})
            log(f"added promo offer {promo} to cart id={cart_item.get('id')}")
        # 3. quick-purchase the promo as well (HAR: cart-add, then
        #    POST /purchase/quick-purchase for the promo offer).
        if promo in done or self.offer_status(promo) == "OWNED":
            log(f"promo offer {promo} already owned; skipping quick-purchase")
            return actions
        data = self.quick_purchase(promo)
        actions.append({"offerId": promo, "action": "quick_purchase",
                        "transactionId": data.get("transactionId", "")})
        log(f"purchased promo offer {promo} tx={actions[-1]['transactionId']}")
        return actions


def new_uuid() -> str:
    import uuid
    return str(uuid.uuid4())


# --------------------------------------------------------------------------
# Webhook (promo code email notification)
# --------------------------------------------------------------------------

def build_webhook_payload(msg: dict, record: dict) -> dict:
    """Discord Components V2 webhook payload: email + Epic account + promo link only."""
    code = extract_promo_code(msg) or "(none found)"
    epic_bits = [record.get("display_name") or "?"]
    if record.get("password"):
        epic_bits.append(record["password"])
    epic = " / ".join(epic_bits)
    # Escape markdown in user-controlled values so only our formatting renders.
    def esc(v: str) -> str:
        return (str(v).replace(chr(92), chr(92)*2)
                .replace("*", chr(92)+"*").replace("_", chr(92)+"_")
                .replace("`", "'").replace("[", chr(92)+"[").replace("<", ""))[:256]

    texts = [
        f"**Email**\n{esc(record.get('email', '?'))}",
        f"**Epic**\n{esc(epic)}",
        f"**Promo**\n{code}",
    ]
    return {
        "flags": 1 << 15,  # IS_COMPONENTS_V2
        "allowed_mentions": {"parse": []},
        "components": [{
            "type": 17,  # Container
            "accent_color": 0x5865F2,
            "components": [
                {"type": 10, "content": t} for t in texts  # Text Display
            ],
        }],
    }


def post_webhook(url: str, payload: dict) -> None:
    import requests
    if payload.get("flags", 0) & (1 << 15):  # IS_COMPONENTS_V2 needs this param
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}with_components=true"
    last: Exception | None = None
    for attempt in range(1, 4):
        try:
            r = requests.post(url, json=payload, timeout=15)
        except Exception as exc:  # noqa: BLE001 - transient network errors retry below
            last = exc
            if attempt == 3:
                raise EpicError(f"webhook POST failed: {exc}") from exc
            time.sleep(2 * attempt)
            continue
        if r.status_code < 300:
            log(f"webhook sent (HTTP {r.status_code})")
            return
        if r.status_code not in (429, 500, 502, 503, 504) or attempt == 3:
            raise EpicError(f"webhook POST failed: {r.status_code} {r.text[:200]}")
        last = EpicError(f"webhook POST failed: {r.status_code}")
        wait = _retry_after_seconds(r) or float(2 * attempt)
        log(f"webhook HTTP {r.status_code}; retrying in {wait:.0f}s ({attempt}/2)")
        time.sleep(min(wait, 60.0))
    raise EpicError(f"webhook POST failed: {last}")  # pragma: no cover


def attach_browser_cf_solver(client: EpicClient) -> None:
    """Wire the real-browser cf_clearance fallback (capture_captcha) onto a client.

    Lazy import: capture_captcha imports gen, so this must not run at module
    import time. No-op when EPIC_CF_BROWSER=0 or browser is unavailable.
    """
    if os.environ.get("EPIC_CF_BROWSER", "1").strip().lower() in ("0", "off", "false", "no"):
        return
    try:
        from capture_captcha import solve_cf_clearance_browser
    except Exception as exc:  # noqa: BLE001 - browser ordering/install issues are non-fatal
        log(f"browser cf solver unavailable ({exc}); cfsolve/manual clearance only")
        return
    client.browser_cf_solver = solve_cf_clearance_browser


# --------------------------------------------------------------------------
# One-account orchestration
# --------------------------------------------------------------------------

def generate_one(cfg: Config, mail: TempMail | None = None, *, register_only: bool = False,
                 dry_run: bool = False) -> dict:
    """Generate a single account. `mail` is optional; when omitted each call
    builds its own TempMail client, so accounts run safely in parallel."""
    if mail is None:
        mail = TempMail(cfg.mail_base, cfg.mail_api_key)
    client = EpicClient(cfg)
    attach_browser_cf_solver(client)
    client.bootstrap()
    if cfg.cf_clearance or os.environ.get("CF_CLEARANCE"):
        clearance = cfg.cf_clearance or os.environ["CF_CLEARANCE"]
        host = "store.epicgames.com"
        set_cookie(client.sess, "cf_clearance", clearance, host)
        set_cookie(client.sess, "cf_clearance", clearance, ".epicgames.com")

    health = mail.health()
    domains = health.get("addressDomains") or []
    if cfg.mail_domain:
        domain = cfg.mail_domain
    elif domains:
        domain = random.choice(domains)  # random from ALL available domains
    else:
        domain = DEFAULT_MAIL_DOMAIN
    log(f"temp-mail ok: addressDomains={domains} -> using '{domain}'")

    if dry_run:
        client.talon_init()
        rqdata = client.talon_execute()
        solver_name = cfg.solver
        if solver_name == "auto":
            solver_name = "nonecap" if (cfg.hcaptcha_script_dir / "nonecap_solve.py").is_file() else "vanish"
        log(f"DRY RUN ok: talon sitekey={client.talon_sitekey()} rqdata_len={len(rqdata)} "
            f"solver={solver_name} offers={cfg.offers} (no mailbox created, nothing solved/registered)")
        return {"dry_run": True, "sitekey": client.talon_sitekey(), "mail_domain": domain,
                "promo": {"product_url": f"{STORE}{PDP_PATH}",
                          "purchase_intent_url": client.purchase_intent_url,
                          "offer_ids": list(cfg.offers)}}

    mailbox = mail.create(domain)
    identity = {
        "first_name": rand_name(),
        "last_name": rand_name(),
        "display_name": client.display_name or rand_display_name_fallback(),
        "email": mailbox["address"],
        "password": rand_password(),
    }
    log(f"mailbox: {mask_email(identity['email'])} displayName={identity['display_name']}")
    client.register(identity, mail, mailbox)

    # Snapshot the mailbox so the webhook wait only reacts to NEW mail
    # (the registration verification-code email is already there).
    try:
        seen_ids = {m.get("id") for m in mail.messages(mailbox["address"], mailbox["token"])}
    except Exception:  # noqa: BLE001
        seen_ids = set()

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
        "promo": {
            "product_url": f"{STORE}{PDP_PATH}",
            "purchase_intent_url": client.purchase_intent_url,
            "register_url": client.register_url,
            "login_url": client.login_url,
            "offer_ids": list(cfg.offers),
            "sandbox_id": SANDBOX_ID,
        },
        "actions": [],
        "status": "registered",
    }
    if register_only:
        return record

    client.store_login()
    record["actions"] = client.claim_offers()
    record["status"] = "claimed"

    if cfg.webhook_url:
        log(f"waiting for promo code email (up to {cfg.webhook_timeout}s, "
            f"poll {cfg.webhook_poll}s) -> webhook")
        msg = mail.wait_for_message(mailbox["address"], mailbox["token"],
                                    exclude_ids=seen_ids, timeout=cfg.webhook_timeout,
                                    interval=cfg.webhook_poll)
        if msg:
            post_webhook(cfg.webhook_url, build_webhook_payload(msg, record))
            record["promo_email"] = {"subject": msg.get("subject"),
                                     "code": extract_promo_code(msg),
                                     "from": msg.get("from")}
            log(f"promo email forwarded to webhook: subject={msg.get('subject')!r}")
        else:
            record["promo_email"] = None
            log(f"warning: no promo email within {cfg.webhook_timeout}s")
    return record


def check_solvers(cfg: Config) -> int:
    rc = 0
    for name in ("nonecap_solve.py", "vanish_solve.py"):
        script = cfg.hcaptcha_script_dir / name
        if not script.is_file():
            log(f"{name}: NOT FOUND at {script}")
            rc = 1
            continue
        proc = subprocess.run([sys.executable, str(script), "--check"],
                              capture_output=True, text=True, timeout=120)
        tail = [ln for ln in (proc.stdout or "").splitlines() if "OK" in ln or "credits" in ln]
        log(f"{name}: rc={proc.returncode} {tail[-1] if tail else (proc.stdout or '')[-200:]}")
        if proc.returncode != 0:
            rc = 1
    return rc


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="Epic Games Discord Nitro promo account generator")
    p.add_argument("--count", type=int, default=1, help="accounts to generate (default 1)")
    p.add_argument("--delay", type=float, default=5.0,
                   help="seconds between accounts (sequential mode only)")
    p.add_argument("--workers", type=int, default=int(os.environ.get("EPIC_WORKERS", "1")),
                   help="create this many accounts in parallel (default 1 = sequential)")
    p.add_argument("--country", default=os.environ.get("EPIC_COUNTRY", "JP"))
    p.add_argument("--locale", default="en-US")
    p.add_argument("--dob", default="2000-01-01", help="date of birth YYYY-MM-DD (adult)")
    p.add_argument("--domain", default=os.environ.get("EPIC_MAIL_DOMAIN", ""),
                   help="temp-mail domain to pin ('' = default: a RANDOM domain from all "
                        "available ones, per account). gmo.cc.cd is HAR-proven if pinning.")
    p.add_argument("--mail-base", default=os.environ.get("TEMPMAIL_BASE", DEFAULT_TEMPMAIL_BASE))
    p.add_argument("--mail-api-key", default=os.environ.get("TEMPMAIL_CREATE_API_KEY", ""))
    p.add_argument("--mail-timeout", type=int, default=180)
    p.add_argument("--manual-code", action="store_true", help="type the mail code instead of polling")
    p.add_argument("--proxy", default=os.environ.get("EPIC_PROXY", ""),
                   help="http(s)/socks proxy for Epic+Talon (+NoneCap solve). Same exit IP for solver is best.")
    p.add_argument("--solver-proxy", default=os.environ.get("EPIC_SOLVER_PROXY", ""),
                   help="proxy used only for the NoneCap solve (overrides --proxy there); "
                        "must exit from the same IP as the Talon session")
    p.add_argument("--solver", choices=["auto", "nonecap", "vanish", "manual"], default="auto")
    p.add_argument("--hcaptcha-script-dir", default=str(DEFAULT_HCAPTCHA_SCRIPT_DIR))
    p.add_argument("--captcha-attempts", type=int, default=2)
    p.add_argument("--captcha-file", default="",
                   help="JSON captured by capture_captcha.py from a REAL browser "
                        "(genuine hCaptcha Enterprise token + Talon session). Required for "
                        "reliable registration; external solver tokens are rejected by Epic.")
    p.add_argument("--offers", default="",
                   help="comma-separated offerIds in dependency order (default: prereq,main from HAR)")
    p.add_argument("--register-only", action="store_true", help="create accounts, skip purchase")
    p.add_argument("--dry-run", action="store_true",
                   help="bootstrap + temp-mail health + Talon init/execute only; no solve/register/purchase")
    p.add_argument("--check-solvers", action="store_true", help="run hcaptcha solver scripts --check and exit")
    p.add_argument("--cf-clearance", default=os.environ.get("CF_CLEARANCE", ""),
                   help="cf_clearance cookie value (browser, same proxy+UA). Or use cfsolve below.")
    p.add_argument("--cfsolve-bin", default=os.environ.get("CFSOLVE_BIN", ""))
    p.add_argument("--cfsolve-profile", default=os.environ.get("CFSOLVE_PROFILE", ""))
    p.add_argument("--cfsolve-dir", default=os.environ.get("CFSOLVE_DIR", ""),
                   help="cfsolve checkout dir (bin=target/release/challenge, profile=profiles/safari-26-ios.json)")
    p.add_argument("--cfsolve-ua", default=os.environ.get("CFSOLVE_UA", ""))
    p.add_argument("--talon-xal-file", default=os.environ.get("TALON_XAL_FILE", ""),
                   help="file with a fresh recorded Talon xal blob (overrides synthesized xal)")
    p.add_argument("--talon-kid", default=os.environ.get("TALON_KID", "Yjqmlr"))
    p.add_argument("--talon-xal-empty", action="store_true",
                   help="send empty Talon xal instead of a synthesized blob (experiment)")
    p.add_argument("--no-rqdata", action="store_true",
                   help="solve hCaptcha without feeding Talon execute data as rqdata (experiment)")
    p.add_argument("--talon-mode", choices=["http", "browser"],
                   default=os.environ.get("EPIC_TALON_MODE", "http"),
                   help="http: pure-HTTP flow with synthesized Talon xal (default, no browser). "
                        "browser: mint a genuine Talon xal/rqdata with Playwright Chromium "
                        "driving the register page (optional).")
    p.add_argument("--webhook", default=os.environ.get("WEBHOOK_URL", ""),
                   help="webhook URL to POST the promo code email to (Discord-compatible "
                        "payload). After the purchase gen polls the mailbox (~5-10 min) "
                        "and forwards the mail. Empty = skip the wait.")
    p.add_argument("--webhook-timeout", type=int,
                   default=int(os.environ.get("WEBHOOK_TIMEOUT", "900")),
                   help="seconds to wait for the promo email before giving up (default 900)")
    p.add_argument("--webhook-poll", type=int,
                   default=int(os.environ.get("WEBHOOK_POLL", "20")),
                   help="seconds between mailbox polls while waiting for the promo email")
    p.add_argument("--output", default="data/accounts.jsonl")
    args = p.parse_args(argv)

    cfg = Config(
        country=args.country,
        locale=args.locale,
        mail_domain=args.domain or None,
        mail_base=args.mail_base,
        mail_api_key=args.mail_api_key,
        mail_timeout=args.mail_timeout,
        proxy=args.proxy,
        solver_proxy=args.solver_proxy,
        solver=args.solver,
        hcaptcha_script_dir=Path(args.hcaptcha_script_dir).expanduser(),
        dob=args.dob,
        offers=[o.strip() for o in args.offers.split(",") if o.strip()] or list(DEFAULT_OFFERS),
        cf_clearance=args.cf_clearance,
        cfsolve_bin=args.cfsolve_bin,
        cfsolve_profile=args.cfsolve_profile,
        cfsolve_dir=args.cfsolve_dir,
        cfsolve_ua=args.cfsolve_ua,
        talon_xal_file=args.talon_xal_file,
        talon_kid=args.talon_kid,
        talon_xal_empty=args.talon_xal_empty,
        use_rqdata=not args.no_rqdata,
        talon_mode=args.talon_mode,
        captcha_attempts=args.captcha_attempts,
        captcha_file=args.captcha_file,
        manual_code=args.manual_code,
        webhook_url=args.webhook,
        webhook_timeout=args.webhook_timeout,
        webhook_poll=args.webhook_poll,
    )

    if args.check_solvers:
        return check_solvers(cfg)

    return run_accounts(cfg, count=args.count, workers=args.workers, delay=args.delay,
                        register_only=args.register_only, dry_run=args.dry_run,
                        output=args.output)


def run_accounts(cfg: Config, *, count: int = 1, workers: int = 1, delay: float = 5.0,
                 register_only: bool = False, dry_run: bool = False,
                 output: str = "data/accounts.jsonl") -> int:
    """Generate `count` accounts (sequentially, or `workers` at a time in parallel
    threads) and append each record to `output`. Returns non-zero if any failed."""
    out = Path(output)
    out_lock = threading.Lock()

    def run_account(i: int):
        log(f"=== account {i}/{count} ===")
        try:
            record = generate_one(cfg, register_only=register_only, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 - report and continue
            log(f"FAILED account {i}: {exc}")
            return None
        if not dry_run:
            with out_lock:
                with out.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            log(f"saved -> {out}: email={mask_email(record['email'])} "
                f"displayName={record['display_name']} status={record['status']} "
                f"actions={[(a['action'], a['offerId']) for a in record['actions']]}")
        return record

    if dry_run:
        return 0 if run_account(1) is not None else 1

    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        log(f"creating {count} accounts in parallel with {workers} workers")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_account, range(1, count + 1)))
        return 1 if any(r is None for r in results) else 0

    failures = 0
    for i in range(1, count + 1):
        if run_account(i) is None:
            failures += 1
        if i < count:
            time.sleep(delay)
    return 1 if failures else 0


# --------------------------------------------------------------------------
# Interactive mode (対話形式) — the default when gen.py runs without flags
# --------------------------------------------------------------------------

def ask_str(question: str, default: str = "") -> str:
    """Prompt for a string; Enter (or EOF) accepts `default`."""
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"  {question}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return ans or default


def ask_int(question: str, default: int) -> int:
    while True:
        ans = ask_str(question, str(default))
        try:
            return int(ans)
        except ValueError:
            print(f"    (entering a whole number; using {default})")
            return default


def ask_yn(question: str, default: bool) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"  {question} {suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not ans:
        return default
    return ans in ("y", "yes")


def interactive_main() -> int:
    """対話形式: read defaults from .env, ask the few run choices, then generate."""
    load_dotenv()
    print("Epic Nitro promo account generator — interactive mode")
    print("Defaults come from .env; press Enter to accept what's shown.\n")

    proxy = os.environ.get("EPIC_PROXY", "")
    webhook = os.environ.get("WEBHOOK_URL", "")
    country = os.environ.get("EPIC_COUNTRY", "JP")
    domain = os.environ.get("EPIC_MAIL_DOMAIN", "")
    print(f"  .env proxy   : {proxy or '(none — direct connection)'}")
    print(f"  .env webhook : {webhook or '(none — webhook disabled)'}")
    print(f"  .env country : {country}")
    print(f"  .env mail    : {domain or 'random domain from all (per account)'}\n")

    count = ask_int("How many accounts?", 1)
    workers = ask_int("Create in parallel (workers)?", int(os.environ.get("EPIC_WORKERS", "1")))
    try:
        delay = float(ask_str("Delay between accounts, sec (sequential only)", "5"))
    except ValueError:
        delay = 5.0
    register_only = ask_yn("Register only, skip purchase?", False)
    dry_run = ask_yn("Dry run (no solve/register/purchase)?", False)
    if ask_yn("Override proxy from .env?", False):
        proxy = ask_str("Proxy URL ('none' = direct, or http://user:pass@host:port)", proxy)
        if proxy.lower() in ("none", "no", "direct"):
            proxy = ""
    if ask_yn("Override webhook from .env?", False):
        webhook = ask_str("Webhook URL", webhook)
    solver = ask_str("Solver (auto/nonecap/vanish/manual)?", "auto")
    captcha_file = ask_str("Captcha JSON from real browser (blank = auto solver)", "")

    cfg = Config(
        solver=solver,
        captcha_file=captcha_file,
        country=country or "JP",
        mail_domain=domain or None,
        mail_base=os.environ.get("TEMPMAIL_BASE", DEFAULT_TEMPMAIL_BASE),
        mail_api_key=os.environ.get("TEMPMAIL_CREATE_API_KEY", ""),
        proxy=proxy,
        solver_proxy=os.environ.get("EPIC_SOLVER_PROXY", ""),
        cf_clearance=os.environ.get("CF_CLEARANCE", ""),
        cfsolve_bin=os.environ.get("CFSOLVE_BIN", ""),cfsolve_profile=os.environ.get("CFSOLVE_PROFILE", ""),
        cfsolve_dir=os.environ.get("CFSOLVE_DIR", ""),
        cfsolve_ua=os.environ.get("CFSOLVE_UA", ""),
        talon_xal_file=os.environ.get("TALON_XAL_FILE", ""),
        talon_kid=os.environ.get("TALON_KID", "Yjqmlr"),
        talon_mode=os.environ.get("EPIC_TALON_MODE", "http"),
        webhook_url=webhook,
        webhook_timeout=int(os.environ.get("WEBHOOK_TIMEOUT", "900")),
        webhook_poll=int(os.environ.get("WEBHOOK_POLL", "20")),
    )
    print(f"\n>>> {count} account(s), {workers} worker(s), "
          f"proxy={'yes' if cfg.proxy else 'no'}, "
          f"webhook={'yes' if cfg.webhook_url else 'no'}\n")
    return run_accounts(cfg, count=count, workers=workers, delay=delay,
                        register_only=register_only, dry_run=dry_run)


if __name__ == "__main__":
    _argv = sys.argv[1:]
    if (not _argv) or any(a in ("-i", "--interactive") for a in _argv):
        raise SystemExit(interactive_main())
    raise SystemExit(main(_argv))
