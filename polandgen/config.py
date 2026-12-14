#!/usr/bin/env python3
"""Settings: hard-coded defaults + optional config.json overrides."""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
STATE_DIR = ROOT / "state"

API_BASE = "https://proxypoland.com"
# Public Turnstile sitekey rendered by the site (from the HAR).
TURNSTILE_SITEKEY = "0x4AAAAAADXYvNJ9GB66Qn7D"
REGISTER_URL = API_BASE + "/auth/register"
DASHBOARD_URL = API_BASE + "/dashboard"

DEFAULTS = {
    # temp-mail HTTP API (same contract as promo-nitro's gen.TempMail)
    "mail_base": os.environ.get("TEMPMAIL_BASE", "https://temp-mail.example.workers.dev"),
    "mail_api_key": os.environ.get("TEMPMAIL_CREATE_API_KEY", ""),
    "mail_domain": "",          # empty = let the server pick
    # browser
    "browser_executable": (os.environ.get("PROXY_POLAND_BROWSER", "")
                           or os.environ.get("EPIC_NONECAP_BROWSER", "")),
    "headless": False,
    # outbound proxy for the browser; proxy_pool passes the current working
    # proxy here so the next account is not created from the same limited IP
    "proxy": os.environ.get("POLAND_OUTBOUND_PROXY", ""),
    # account
    "password": "",             # empty = random
    "name": "John",
    "locale": "en",
    "marketing_consent": True,
    # timeouts (seconds)
    "mail_timeout": 180,
    "turnstile_timeout": 120,
    "page_timeout": 60,
}

CFG = dict(DEFAULTS)


def load_config() -> dict:
    global CFG
    CFG = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except Exception:  # noqa: BLE001 - a broken config falls back to defaults
            data = {}
        for key in list(CFG):
            if key in data:
                CFG[key] = data[key]
    return CFG


def save_config(**updates) -> dict:
    CFG.update(updates)
    data = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except Exception:  # noqa: BLE001
            data = {}
    data.update(updates)
    CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    return CFG


load_config()
