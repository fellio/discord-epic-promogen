"""Account state files — one JSON per created network under state/."""

from __future__ import annotations

import json
from pathlib import Path

import config
from log import console


def state_path(name):
    return config.STATE_DIR / (name + ".json")


def save_state(st):
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = state_path(st["network_name"])
    p.write_text(json.dumps(st, ensure_ascii=False, indent=2))
    return p


def all_states():
    """Return [(path, state)] sorted by modification time (newest first)."""
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(
        config.STATE_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True
    )
    out = []
    for f in files:
        try:
            out.append((f, json.loads(f.read_text())))
        except Exception as e:
            console.warn("State", f"skipping unreadable {f.name}: {e}")
    return out


def load_state(which=None):
    """Load one state by name/path; None → newest. Returns None when missing."""
    if which:
        p = Path(which)
        if not p.exists() and state_path(which).exists():
            p = state_path(which)
        if not p.exists():
            return None
        return json.loads(p.read_text())
    states = all_states()
    if not states:
        return None
    return states[0][1]


def update_state(st, **kw):
    st.update(kw)
    save_state(st)
    return st


# Fields the Worker owns. Local-only fields (mail inbox token, etc.) are kept.
PANEL_FIELDS = (
    "sid",
    "network_name",
    "network_id",
    "user_name",
    "user_auth",
    "password",
    "time_zone",
    "locales",
    "location",
    "by_jwt",
    "by_client_jwt",
    "client_id",
    "proxy",
    "created_at",
    "reissued_at",
    "notify_message_id",
    "channel_id",
)


def import_states(records):
    """Merge panel accounts into state/*.json (one file per network name).

    Existing files keep their local-only fields (mail inbox, etc.); panel
    fields win because the Worker just used/rotated them.
    """
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    created = updated = skipped = 0
    for rec in records or []:
        name = rec.get("network_name")
        if not name or not rec.get("by_jwt"):
            skipped += 1
            continue
        p = state_path(name)
        current = {}
        if p.exists():
            try:
                current = json.loads(p.read_text())
            except Exception as e:
                console.warn("State", f"replacing unreadable {p.name}: {e}")
        merged = dict(current)
        for key in PANEL_FIELDS:
            if rec.get(key) is not None:
                merged[key] = rec[key]
        merged.setdefault("network_name", name)
        p.write_text(json.dumps(merged, ensure_ascii=False, indent=2))
        if current:
            updated += 1
            console.ok("State", f"updated {name}")
        else:
            created += 1
            console.ok("State", f"imported {name}")
    return {"created": created, "updated": updated, "skipped": skipped}


def delete_state(name):
    p = state_path(name) if not Path(name).exists() else Path(name)
    if not p.exists():
        return None
    p.unlink()
    return p
