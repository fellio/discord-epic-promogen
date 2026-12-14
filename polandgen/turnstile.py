"""Turnstile solving hook for proxypoland.com.

The site renders Cloudflare Turnstile with action ``signup`` on the register
page and action ``trial`` on the dashboard, and passes a ``cData`` blob from
POST /api/turnstile/cdata?action=... .  Whether the server hard-requires a
token is unverified (we never hit the live service); the generator therefore
sends a token only when one can be obtained.

Providers (config: turnstile_provider / TURNSTILE_PROVIDER):
  "" or "none"   no solver - send no token, let the server decide
  "manual"       reuse TURNSTILE_TOKEN / config["turnstile_token"]
  "2captcha"     2captcha.com turnstile task
  "capsolver"    capsolver.com AntiTurnstileTaskProxyLess

Solvers are third-party paid services.  No key is stored here.
"""

from __future__ import annotations

import time

import config

TWO_CAPTCHA_IN = "https://2captcha.com/in.php"
TWO_CAPTCHA_RES = "https://2captcha.com/res.php"
CAPSOLVER_CREATE = "https://api.capsolver.com/createTask"
CAPSOLVER_RESULT = "https://api.capsolver.com/getTaskResult"


class TurnstileError(RuntimeError):
    pass


def solve(action: str, cdata: str = "", cfg: dict | None = None,
          page_url: str | None = None) -> str | None:
    """Return a Turnstile token for ``action`` or None when no solver is set."""
    cfg = dict(cfg or config.CFG)
    provider = str(cfg.get("turnstile_provider") or "").strip().lower()
    sitekey = str(cfg.get("turnstile_sitekey") or config.TURNSTILE_SITEKEY)
    api_key = str(cfg.get("turnstile_api_key") or "").strip()
    timeout = int(cfg.get("turnstile_timeout") or 120)
    base = (cfg.get("api_base") or config.API_BASE).rstrip("/")
    page = page_url or f"{base}/auth/register"

    if provider in ("", "none", "off", "manual"):
        token = str(cfg.get("turnstile_token") or "").strip()
        return token or None
    if not api_key:
        raise TurnstileError(
            f"turnstile_provider={provider!r} needs turnstile_api_key / "
            "TURNSTILE_API_KEY"
        )
    if provider == "2captcha":
        return _two_captcha(api_key, sitekey, page, action, cdata, timeout)
    if provider == "capsolver":
        return _capsolver(api_key, sitekey, page, action, cdata, timeout)
    raise TurnstileError(f"unknown turnstile_provider: {provider!r}")


def _http():
    try:
        import requests

        return requests
    except ImportError as exc:  # pragma: no cover
        raise TurnstileError("requests is required for captcha solvers") from exc


def _two_captcha(key: str, sitekey: str, page: str, action: str, cdata: str,
                 timeout: int) -> str:
    requests = _http()
    payload = {
        "key": key,
        "method": "turnstile",
        "sitekey": sitekey,
        "pageurl": page,
        "action": action,
        "json": 1,
    }
    if cdata:
        payload["data"] = cdata
    r = requests.post(TWO_CAPTCHA_IN, data=payload, timeout=30)
    body = r.json()
    if int(body.get("status", 0)) != 1:
        raise TurnstileError(f"2captcha create failed: {body.get('request')}")
    task_id = body["request"]

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        r = requests.get(TWO_CAPTCHA_RES, params={
            "key": key, "action": "get", "id": task_id, "json": 1,
        }, timeout=30)
        body = r.json()
        status = int(body.get("status", 0))
        if status == 1:
            return str(body["request"])
        request = str(body.get("request") or "")
        if request and request not in ("CAPCHA_NOT_READY", "CAPTCHA_NOT_READY"):
            raise TurnstileError(f"2captcha solve failed: {request}")
    raise TurnstileError(f"2captcha timed out after {timeout}s")


def _capsolver(key: str, sitekey: str, page: str, action: str, cdata: str,
               timeout: int) -> str:
    requests = _http()
    task = {
        "type": "AntiTurnstileTaskProxyLess",
        "websiteURL": page,
        "websiteKey": sitekey,
        "metadata": {"action": action},
    }
    if cdata:
        task["metadata"]["cdata"] = cdata
    r = requests.post(CAPSOLVER_CREATE, json={"clientKey": key, "task": task},
                      timeout=30)
    body = r.json()
    if int(body.get("errorId", 1)) != 0:
        raise TurnstileError(f"capsolver create failed: {body.get('errorDescription')}")
    task_id = body.get("taskId")

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        r = requests.post(CAPSOLVER_RESULT,
                          json={"clientKey": key, "taskId": task_id}, timeout=30)
        body = r.json()
        if int(body.get("errorId", 0)) != 0:
            raise TurnstileError(f"capsolver solve failed: {body.get('errorDescription')}")
        if body.get("status") == "ready":
            token = (body.get("solution") or {}).get("token")
            if not token:
                raise TurnstileError("capsolver returned no token")
            return str(token)
    raise TurnstileError(f"capsolver timed out after {timeout}s")
