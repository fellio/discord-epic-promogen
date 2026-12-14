#!/usr/bin/env python3
"""proxypoland.com HTTP API client (NextAuth session + JSON endpoints)."""
from __future__ import annotations

import json as jsonlib

import config


class PolandError(RuntimeError):
    pass


def _requests():
    import requests
    return requests


class PolandAPI:
    def __init__(self, base: str = config.API_BASE, session=None, timeout: int = 30):
        self.base = base.rstrip("/")
        self.http = session or _requests().Session()
        self.timeout = timeout

    # -- plumbing ---------------------------------------------------------
    def set_cookies(self, cookies: list[dict]) -> int:
        """Import cookies exported from the browser (name/value/domain/path)."""
        count = 0
        for c in cookies or []:
            name = (c or {}).get("name")
            if not name:
                continue
            try:
                self.http.cookies.set(name, c.get("value", ""),
                                      domain=c.get("domain") or None,
                                      path=c.get("path") or "/")
                count += 1
            except Exception:  # noqa: BLE001 - cookie shape differences
                pass
        return count

    def _call(self, method: str, path: str, *, form: bool = False,
              allow_redirects: bool = True, **kw) -> dict:
        url = path if path.startswith("http") else self.base + path
        headers = kw.pop("headers", {}) or {}
        if form:
            headers.setdefault("content-type", "application/x-www-form-urlencoded")
        else:
            headers.setdefault("accept", "application/json")
            headers.setdefault("origin", self.base)
            headers.setdefault("referer", self.base + "/")
        try:
            r = self.http.request(method, url, headers=headers, timeout=self.timeout,
                                  allow_redirects=allow_redirects, **kw)
        except Exception as exc:  # noqa: BLE001 - network errors become status 0
            return {"_status": 0, "error": f"{type(exc).__name__}: {exc}"}
        try:
            data = r.json()
        except Exception:  # noqa: BLE001 - empty / non-JSON body
            data = {}
        if not isinstance(data, dict):
            data = {"data": data}
        data["_status"] = r.status_code
        if r.status_code >= 400:
            error = data.get("error") or data.get("message") or r.text[:200]
            if isinstance(error, dict):
                error = error.get("message") or error.get("code") or jsonlib.dumps(error)
            data["error"] = str(error)[:300]
        return data

    # -- auth -------------------------------------------------------------
    def register(self, email: str, password: str, turnstile_token: str = "",
                 name: str = "", locale: str = "en", marketing: bool = True,
                 fingerprint: str | None = None,
                 legacy_fingerprint: str | None = None,
                 client_signals: dict | None = None,
                 website: str = "") -> dict:
        body = {"email": email, "password": password, "name": name or None,
                "locale": locale, "website": website,
                "marketingConsent": bool(marketing),
                "fingerprint": fingerprint,
                "legacyFingerprint": legacy_fingerprint,
                "clientSignals": client_signals or None,
                "turnstileToken": turnstile_token or None}
        return self._call("POST", "/api/auth/register", json=body)

    def csrf(self) -> str:
        return str(self._call("GET", "/api/auth/csrf").get("csrfToken") or "")

    def login(self, email: str, password: str,
              callback_url: str | None = None) -> dict:
        token = self.csrf()
        if not token:
            raise PolandError("could not get a CSRF token")
        data = {"email": email, "password": password, "csrfToken": token,
                "callbackUrl": callback_url or self.base + "/auth/register",
                "json": "true"}
        return self._call("POST", "/api/auth/callback/credentials", form=True,
                          data=data, allow_redirects=False)

    def session(self) -> dict:
        return self._call("GET", "/api/auth/session")

    # -- account / trial ---------------------------------------------------
    def verify_code(self, code: str) -> dict:
        return self._call("POST", "/api/auth/verify-code", json={"code": str(code)})

    def trial_status(self) -> dict:
        return self._call("GET", "/api/trial")

    def activate_trial(self, turnstile_token: str = "",
                       fingerprint: str | None = None,
                       client_signals: dict | None = None) -> dict:
        body = {"fingerprint": fingerprint,
                "clientSignals": client_signals or None,
                "turnstileToken": turnstile_token or None}
        return self._call("POST", "/api/trial", json=body)

    def proxies(self) -> list[dict]:
        data = self._call("GET", "/api/proxies")
        if isinstance(data.get("data"), list):
            return data["data"]
        return data.get("proxies") or []

    def rotate(self, proxy_id: str) -> dict:
        return self._call("POST", f"/api/proxies/{proxy_id}/rotate")

    def api_keys(self) -> list[dict]:
        data = self._call("GET", "/api/api-keys")
        return data.get("keys") or data.get("data") or []


def rotate_via_url(url: str, timeout: int = 30) -> bool:
    """Call a proxy's rotation URL (GET, falling back to POST).

    Both the dashboard link (/api/rotate/<id>.<token>) and the modem reset
    URL (/apix/reset_ip_secure?hash=...) are plain HTTP endpoints.
    """
    requests = _requests()
    for method in ("GET", "POST"):
        try:
            r = requests.request(method, url, timeout=timeout,
                                 headers={"user-agent": "Mozilla/5.0"})
        except Exception as exc:  # noqa: BLE001 - network error
            raise PolandError(f"rotation request failed: {type(exc).__name__}: {exc}")
        if r.status_code < 400:
            return True
        if r.status_code not in (404, 405):
            return False
    return False


def proxy_line(entry: dict, account: str = "") -> dict:
    """Normalize a /api/proxies entry into the generator's JSON line."""
    host = entry.get("host") or ""
    port = entry.get("httpPort") or entry.get("port") or 0
    login = entry.get("login") or entry.get("user") or ""
    password = entry.get("password") or ""
    auth = f"{login}:{password}@" if login else ""
    http = f"http://{auth}{host}:{port}" if host and port else ""
    return {
        "http": http,
        "https": http,
        "host": host,
        "port": port,
        "user": login,
        "password": password,
        "socks": (f"socks5://{auth}{host}:{entry['socksPort']}"
                  if host and entry.get("socksPort") else ""),
        "rotation_url": entry.get("rotationUrl") or "",
        "expires_at": entry.get("expiresAt") or "",
        "account": account,
    }
