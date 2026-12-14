#!/usr/bin/env python3
"""Temp-mail client for the small HTTP contract used by promo-nitro.

    GET  {base}/health                          -> {"addressDomains": [...]}  (optional)
    POST {base}/create  {"domain": optional}    -> {"address", "token"}
    GET  {base}/messages?address=&token=        -> {"messages": [{id, subject, text, html, from}]}

Any service implementing that works; common field names are normalized.
"""
from __future__ import annotations

import re
import time

import config


class MailError(RuntimeError):
    pass


class TempMail:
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
            raise MailError(f"temp-mail /create failed: {r.status_code} {r.text[:300]}")
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        address = data.get("address") or data.get("email") or ""
        token = data.get("token") or data.get("password") or data.get("auth_token") or ""
        if not address or not token:
            raise MailError(f"temp-mail /create unexpected response: {str(data)[:200]}")
        return {**data, "address": address, "token": token}

    def messages(self, address: str, token: str) -> list[dict]:
        r = self.http.get(f"{self.base}/messages",
                          params={"address": address, "token": token,
                                  "limit": 20, "include": "text,html"},
                          headers=self._headers(), timeout=self.timeout)
        if r.status_code >= 400:
            raise MailError(f"temp-mail /messages failed: {r.status_code} {r.text[:200]}")
        payload = r.json()
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = (payload.get("messages") or payload.get("data")
                     or payload.get("items") or [])
        else:
            items = []
        out = []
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
                  digits: int = 4, interval: float = 3.0) -> str:
        """Poll until a verification code with `digits` digits arrives."""
        pattern = re.compile(rf"\b(\d{{{digits}}})\b")
        deadline = time.time() + timeout
        seen: set = set()
        while time.time() < deadline:
            try:
                msgs = self.messages(address, token)
            except Exception:  # noqa: BLE001 - transient mail/network errors retry
                msgs = []
            for msg in msgs:
                if msg.get("id") in seen:
                    continue
                seen.add(msg.get("id"))
                blob = "\n".join(str(msg.get(k) or "") for k in ("subject", "text", "html"))
                match = pattern.search(re.sub(r"<[^>]+>", " ", blob))
                if match:
                    return match.group(1)
            time.sleep(interval)
        raise MailError(f"no {digits}-digit code arrived for the mailbox within {timeout}s")


def from_config() -> TempMail:
    return TempMail(config.CFG["mail_base"], config.CFG.get("mail_api_key", ""))
