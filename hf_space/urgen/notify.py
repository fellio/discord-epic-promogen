"""Discord notification (Components V2, flags: 32768).

Deliberately minimal: plain facts, no emoji, no marketing copy.
IS_COMPONENTS_V2 forbids content/embeds — components only.

Two delivery paths:
  bot      — POST /channels/{id}/messages with a Discord application token.
             Bot messages are the only ones whose "Reissue" button actually
             fires an interaction, so this path is used when configured.
  webhook  — the original incoming webhook. Link buttons only, because a
             plain webhook cannot receive button presses.

Message bookkeeping:
  send()     → create the message, remember its id in the account state
  edit()     → PATCH it in place
  replace()  → delete it and post a fresh one (used after a CLI reissue)
  register() → tell the interactions Worker which state belongs to it
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

import config
from log import console

WEBHOOK_FLAGS_V2 = 32768  # 1 << 15
DISCORD_API = "https://discord.com/api/v10"


def resolve_webhook(explicit=None):
    """explicit > env DISCORD_WEBHOOK_URL > CFG["webhook_url"]."""
    if explicit:
        return explicit
    env = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if env:
        return env
    return (config.CFG.get("webhook_url") or "").strip() or None


def resolve_bot():
    """(bot_token, channel_id) — either may be None."""
    token = (
        os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        or (config.CFG.get("bot_token") or "").strip()
    )
    channel = (
        os.environ.get("DISCORD_CHANNEL_ID", "").strip()
        or str(config.CFG.get("channel_id") or "").strip()
    )
    return (token or None), (channel or None)


def resolve_worker(explicit=None):
    """URL of the interactions Worker (button presses), if configured."""
    if explicit:
        return explicit
    env = os.environ.get("GEN_WORKER_URL", "").strip()
    if env:
        return env
    return (config.CFG.get("worker_url") or "").strip() or None


def parse_webhook(url):
    """https://discord.com/api/webhooks/<id>/<token> → (id, token) or None."""
    try:
        parts = urllib.parse.urlparse(url or "")
        seg = [s for s in parts.path.split("/") if s]
        if len(seg) >= 3 and seg[-3] == "webhooks":
            return seg[-2], seg[-1]
    except Exception:
        pass
    return None


# ------------------------------------------------------------------ payload

def components(st, kind="create", interactive=True):
    """Components V2 body: the original layout (Container + separators +
    section + link buttons), plain wording.

    interactive=True adds the Reissue button — only valid on bot messages,
    since a plain webhook can never receive the press.
    """
    pc = st.get("proxy") or {}
    created = (st.get("reissued_at") if kind == "reissue" else None) or st.get(
        "created_at", ""
    )
    proxy_lines = (
        "**HTTP**\n`%s`\n**HTTPS**\n`%s`\n**auth_token**\n`%s`"
        % (
            pc.get("http_proxy_url") or "-",
            pc.get("https_proxy_url") or "-",
            pc.get("auth_token") or "-",
        )
    )
    meta = "host `%s` · http:%s https:%s · session `%s` · %s" % (
        pc.get("proxy_host") or "-",
        pc.get("http_proxy_port") or "-",
        pc.get("https_proxy_port") or "-",
        st.get("sid") or "-",
        created,
    )

    buttons = []
    if interactive:
        buttons.append(
            {"type": 2, "style": 2, "label": "Reissue", "custom_id": "reissue"}
        )
    buttons += [
        {"type": 2, "style": 5, "label": "Proxy settings", "url": "https://ur.io/app/proxies"},
        {"type": 2, "style": 5, "label": "URnetwork", "url": "https://ur.io/"},
    ]

    return [
        {
            "type": 17,  # Container
            "accent_color": 0x57F287,
            "components": [
                {"type": 10, "content": "# %s" % (st.get("network_name") or "-")},
                {"type": 14, "divider": True, "spacing": 1},
                {   # Section + link-button accessory
                    "type": 9,
                    "components": [
                        {
                            "type": 10,
                            "content": "**Mail used for creation**\n`%s`"
                            % (st.get("user_auth") or "-"),
                        }
                    ],
                    "accessory": {
                        "type": 2,
                        "style": 5,
                        "label": "ur.io/app",
                        "url": "https://ur.io/app",
                    },
                },
                {"type": 14, "divider": True, "spacing": 1},
                {"type": 10, "content": proxy_lines},
                {"type": 14, "divider": True, "spacing": 1},
                {"type": 10, "content": meta},
                {"type": 1, "components": buttons},
            ],
        }
    ]


def payload(st, kind="create", interactive=True):
    return {
        "flags": WEBHOOK_FLAGS_V2,
        "username": "gen",
        "allowed_mentions": {"parse": []},
        "components": components(st, kind, interactive),
    }


# ------------------------------------------------------------------ http

def _call(url, data, method="POST", headers=None, timeout=20):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8") if data is not None else None,
        method=method,
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "gen/1.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def _http_error_message(e):
    try:
        body = e.read().decode("utf-8", "replace")[:300]
    except Exception:
        body = ""
    return f"HTTP {e.code} {body}".strip()


# ------------------------------------------------------------------ actions

def send(st, kind="create", webhook=None):
    """Create the notification message. Returns its id, or None."""
    token, channel = resolve_bot()
    interactive = bool(token and channel)
    try:
        if interactive:
            data = _call(
                f"{DISCORD_API}/channels/{channel}/messages",
                payload(st, kind, interactive=True),
                headers={"Authorization": f"Bot {token}"},
            )
            mid = data.get("id")
            console.sent("Discord", f"message posted via bot ({kind}) id={mid}")
            register(st, mid, channel_id=channel)
            return mid

        url = resolve_webhook(webhook)
        if not url:
            console.warn(
                "Discord",
                "no bot token/channel and no webhook — notification skipped",
            )
            return None
        sep = "&" if "?" in url else "?"
        data = _call(
            url + sep + "with_components=true",
            payload(st, kind, interactive=False),
        )
        mid = data.get("id")
        console.sent("Discord", f"message sent via webhook ({kind}) id={mid}")
        register(st, mid)
        return mid
    except urllib.error.HTTPError as e:
        console.err("Discord", _http_error_message(e))
        return None
    except Exception as e:
        console.err("Discord", f"{type(e).__name__}: {e}")
        return None


def edit(st, message_id, kind="reissue", webhook=None):
    """Update an existing message in place. Returns True on success."""
    if not message_id:
        return False
    token, channel = resolve_bot()
    try:
        if token and channel:
            _call(
                f"{DISCORD_API}/channels/{channel}/messages/{message_id}",
                payload(st, kind, interactive=True),
                method="PATCH",
                headers={"Authorization": f"Bot {token}"},
            )
            console.sent("Discord", f"message updated ({kind}) id={message_id}")
            register(st, message_id, channel_id=channel)
            return True

        parsed = parse_webhook(resolve_webhook(webhook) or "")
        if not parsed:
            return False
        wh_id, wh_token = parsed
        _call(
            f"https://discord.com/api/webhooks/{wh_id}/{wh_token}"
            f"/messages/{message_id}?with_components=true",
            payload(st, kind, interactive=False),
            method="PATCH",
        )
        console.sent("Discord", f"message updated ({kind}) id={message_id}")
        register(st, message_id)
        return True
    except urllib.error.HTTPError as e:
        console.warn("Discord", f"edit failed: {_http_error_message(e)}")
        return False
    except Exception as e:
        console.warn("Discord", f"edit failed: {type(e).__name__}: {e}")
        return False


def replace(st, kind="reissue", webhook=None):
    """Delete the old message and post a fresh one. Returns the new id."""
    old = st.get("notify_message_id")
    token, channel = resolve_bot()
    # best effort: drop the stale message first so nothing lingers
    if old:
        try:
            if token and channel:
                _call(
                    f"{DISCORD_API}/channels/{channel}/messages/{old}",
                    None,
                    method="DELETE",
                    headers={"Authorization": f"Bot {token}"},
                )
            else:
                parsed = parse_webhook(resolve_webhook(webhook) or "")
                if parsed:
                    wh_id, wh_token = parsed
                    _call(
                        f"https://discord.com/api/webhooks/{wh_id}/{wh_token}/messages/{old}",
                        None,
                        method="DELETE",
                    )
            console.info(f"old message deleted id={old}")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                console.warn("Discord", f"delete failed: {_http_error_message(e)}")
        except Exception as e:
            console.warn("Discord", f"delete failed: {type(e).__name__}: {e}")

    return send(st, kind=kind, webhook=webhook)


def register(st, message_id, webhook=None, worker=None, channel_id=None):
    """Tell the interactions Worker which state belongs to this message.

    Best effort — the Reissue button simply won't work if this fails.
    """
    base = resolve_worker(worker)
    if not base or not message_id:
        return False
    _, cfg_channel = resolve_bot()
    body = {
        "message_id": str(message_id),
        "channel_id": str(channel_id or cfg_channel or ""),
        "sid": st.get("sid"),
        "network_name": st.get("network_name"),
        "network_id": st.get("network_id"),
        "user_auth": st.get("user_auth"),
        "password": st.get("password"),
        "user_name": st.get("user_name"),
        "proxy": st.get("proxy"),
        "by_jwt": st.get("by_jwt"),
        "by_client_jwt": st.get("by_client_jwt"),
        "client_id": st.get("client_id"),
        "location": st.get("location"),
        "time_zone": st.get("time_zone") or config.DEFAULT_TZ,
        "locales": st.get("locales") or config.DEFAULT_LOCALES,
        "notify_message_id": str(message_id),
        "created_at": st.get("created_at"),
        "reissued_at": st.get("reissued_at"),
    }
    if not body["by_jwt"]:
        return False
    secret = (
        os.environ.get("GEN_WORKER_SECRET", "").strip()
        or (config.CFG.get("worker_secret") or "").strip()
    )
    try:
        _call(
            base.rstrip("/") + "/register",
            body,
            headers={"Authorization": "Bearer " + secret} if secret else None,
            timeout=15,
        )
        console.ok("Worker", f"registered message {message_id}")
        return True
    except Exception as e:
        console.warn("Worker", f"register failed: {type(e).__name__}: {e}")
        return False


def send_panel(worker=None):
    """(Re)post the control panel in the Worker's PANEL_CHANNEL.

    The Worker owns the panel message and its message id, so repeated calls
    replace the previous panel instead of piling up copies. Returns the new
    message id, or None.
    """
    base = resolve_worker(worker)
    if not base:
        console.warn("Worker", "worker_url is not set — cannot post the panel")
        return None
    secret = (
        os.environ.get("GEN_WORKER_SECRET", "").strip()
        or (config.CFG.get("worker_secret") or "").strip()
    )
    try:
        data = _call(
            base.rstrip("/") + "/panel",
            {},
            headers={"Authorization": "Bearer " + secret} if secret else None,
            timeout=30,
        )
        mid = data.get("message_id")
        console.ok("Worker", f"panel posted id={mid}")
        return mid
    except Exception as e:
        console.warn("Worker", f"panel failed: {type(e).__name__}: {e}")
        return None


def fetch_accounts(worker=None):
    """Fetch the Worker's account registry (for importing panel accounts)."""
    base = resolve_worker(worker)
    if not base:
        console.warn("Worker", "worker_url is not set — cannot fetch accounts")
        return []
    secret = (
        os.environ.get("GEN_WORKER_SECRET", "").strip()
        or (config.CFG.get("worker_secret") or "").strip()
    )
    try:
        data = _call(
            base.rstrip("/") + "/accounts",
            {},
            headers={"Authorization": "Bearer " + secret} if secret else None,
            timeout=30,
        )
        return data.get("accounts") or []
    except Exception as e:
        console.warn("Worker", f"accounts failed: {type(e).__name__}: {e}")
        return []
