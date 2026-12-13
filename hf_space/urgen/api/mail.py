"""Temp-mail client (own Cloudflare Email Routing Worker).

  POST {MAIL_BASE}/create                   → {address, token}
  GET  {MAIL_BASE}/messages?address=&token= → {messages:[{id,subject,text,html,...}]}
"""

from __future__ import annotations

import html as html_lib
import re
import time
import urllib.parse

import config
from api import client
from log import console, fail


def create():
    """Return (address, password, token, provider_name).

    The Worker has no password field, so the token is stored there for
    compatibility with the saved state format.
    """
    r = client.api("POST", "/create", {}, base=config.MAIL_BASE)
    if not r.get("address") or (r.get("_status") not in (None, 200, 201)):
        fail("temp-mail /create failed", r)
    return r["address"], "", r["token"], "temp-mail"


def list_messages(token, base, address):
    r = client.api(
        "GET",
        "/messages?address=%s&token=%s&limit=20"
        % (urllib.parse.quote(address, safe=""), token),
        base=base,
    )
    if client.err_of(r):
        return []
    return r.get("messages") or []


def get_message(token, base, msg_id, address):
    # The Worker returns every message on /messages (there is no /messages/:id)
    for m in list_messages(token, base, address):
        if m.get("id") == msg_id:
            return m
    return {}


def message_text(msg):
    text = msg.get("text") or ""
    if text:
        return text
    html = msg.get("html") or ""
    if isinstance(html, list):
        html = "\n".join(html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h[1-6]>|</li>", "\n", html)
    html = re.sub(r"<[^>]+>", " ", html)
    return html_lib.unescape(html)


def extract_code(text):
    """Pull the verification code out of a mail body."""
    if not text:
        return None
    # 1) tokens containing digits on a line mentioning code/pin
    for line in text.splitlines():
        if re.search(r"\b(code|pin)\b", line, re.I):
            for tok in re.findall(r"[A-Za-z0-9]{4,16}", line):
                if any(c.isdigit() for c in tok) and re.search(r"[A-Za-z]", tok):
                    return tok
                if re.fullmatch(r"\d{6,10}", tok):
                    return tok
    # 2) 8-char hex (real HAR verify_code looks like 72c59622)
    m = re.search(r"(?=[0-9a-f]*\d)[0-9a-f]{8}\b", text, re.I)
    if m:
        return m.group(0)
    # 3) 6-10 digit number
    m = re.search(r"\b(\d{6,10})\b", text)
    if m:
        return m.group(1)
    return None


def wait_code(address, token, base, timeout=180, on_tick=None):
    """Poll the inbox until a verification code arrives."""
    seen = set()
    deadline = time.time() + timeout
    while time.time() < deadline:
        for m in list_messages(token, base, address):
            mid = m.get("id")
            if mid is None or mid in seen:
                continue
            seen.add(mid)
            text = message_text(m)
            code = extract_code(text)
            if code:
                return code, text
        if on_tick:
            on_tick()
        time.sleep(3)
    return None, None
