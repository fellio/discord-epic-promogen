#!/usr/bin/env python3
"""Hard-coded defaults + config.json overrides.

The dictionary below is the single source of truth for settings.
Anything written to config.json (Settings menu) overrides these defaults.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
CONFIG_FILE = ROOT / "config.json"
PROXIES_FILE = ROOT / "proxies.txt"

# ---- URnetwork API (reverse-engineered from HAR) ----
API_BASE = "https://api.bringyour.com"
CLIENT_VERSION = "1.0.0-ur"

# ---- Own temp-mail Worker (Cloudflare Email Routing) ----
MAIL_BASE = "https://temp-mail.example.workers.dev"

DEFAULT_TZ = "Asia/Tokyo"
DEFAULT_LOCALES = ["en-US", "en"]
PROXY_LISTEN = "127.0.0.1"
PROXY_PORT = 18080

# ---------------------------------------------------------------------------
# Hard-coded defaults — edit these, or change them at runtime (Settings menu,
# persisted to config.json which always wins over the values below).
# ---------------------------------------------------------------------------
DEFAULTS = {
    # ---- creation ----
    "count": 1,                 # how many accounts to create
    "tz": "Asia/Tokyo",         # time_zone
    "country": "us",            # exit country ("" / None → best_available)
    "location_id": "",          # provider-locations location_id (wins over country)
    "delay": 3,                 # seconds to wait between accounts
    "verify_timeout": 180,      # max seconds to wait for the verification mail

    # ---- outbound proxies (source IP used while creating accounts) ----
    "use_proxies": True,        # True → route ur.io API calls through proxies.txt
    "proxies_file": "proxies.txt",  # path relative to ROOT, one proxy per line
    # e.g. http://user:pass@host:port / http://host:port / host:port

    # ---- Discord notification ----
    "webhook_url": "",          # empty → no notification (automation default)

    # ---- Discord application (bot) — required for the Reissue button ----
    # bot messages are the only ones whose buttons fire interactions
    "bot_token": "",            # env DISCORD_BOT_TOKEN
    "channel_id": "",           # env DISCORD_CHANNEL_ID — where messages are posted

    # ---- Interactions Worker (the "Reissue" button) ----
    "worker_url": "",           # e.g. https://gen-interactions.<account>.workers.dev
    "worker_secret": "",        # shared secret for the /register endpoint
}
# ---------------------------------------------------------------------------

CFG = dict(DEFAULTS)


def load_config():
    """Apply config.json overrides on top of DEFAULTS."""
    global CFG
    CFG = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text()) or {}
        except Exception:
            data = {}
        for key in list(CFG):
            if key in data:
                CFG[key] = data[key]
    return CFG


def save_config(**updates):
    """Persist updates into config.json and refresh CFG."""
    CFG.update(updates)
    data = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text()) or {}
        except Exception:
            data = {}
    data.update(updates)
    CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    return CFG


load_config()
