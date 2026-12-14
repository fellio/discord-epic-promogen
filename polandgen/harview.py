"""Read-only HAR inventory (used by ``create.py --inventory``).

Prints the request/response *shapes* only: method, path, status, content types
and JSON key names.  Query values, cookies, tokens, emails and bodies are
never printed, so an inventory of a real session is safe to share.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

STATIC_SUFFIXES = (
    ".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".avif", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".map",
)
NOISE_HOSTS = (
    "google-analytics.com", "googletagmanager.com", "facebook.net", "facebook.com",
    "cloudflareinsights.com", "challenges.cloudflare.com", "google.com",
)

# Endpoints that matter for the account/trial/proxy flow, in reading order.
FLOW = [
    ("GET", "/api/auth/session", "who am I (null when signed out)"),
    ("POST", "/api/auth/register", "create the account (JSON body)"),
    ("GET", "/api/auth/providers", "NextAuth providers (credentials/guest/google)"),
    ("GET", "/api/auth/csrf", "NextAuth CSRF token (cookie-backed)"),
    ("POST", "/api/auth/callback/credentials", "email+password sign-in"),
    ("POST", "/api/auth/verify-code", "verify the 4-digit email code"),
    ("POST", "/api/auth/resend-code", "send a new 4-digit code"),
    ("GET", "/api/trial", "trial eligibility (allowed / reason / queue)"),
    ("POST", "/api/turnstile/cdata", "signed cData blob for Turnstile actions"),
    ("POST", "/api/trial", "activate trial -> proxy credentials"),
    ("GET", "/api/proxies", "proxy list + rotation limits"),
    ("POST", "/api/proxies/{id}/rotate", "rotate the exit IP"),
    ("GET", "/api/proxies/{id}/console", "modem/VLESS/Xray details"),
    ("GET", "/api/proxies/ws-ticket", "ticket for wss://.../ws/proxies"),
    ("GET", "/api/api-keys", "API keys (entitled=false on trial)"),
]


def _shape(value, depth: int = 0) -> str:
    """Key-name-only shape of a JSON value."""
    if isinstance(value, dict):
        if depth >= 2:
            return "{...}"
        keys = ", ".join(sorted(value)[:24])
        return "{" + keys + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[" + _shape(value[0], depth + 1) + f" x{len(value)}]"
    if isinstance(value, str):
        return f"str({len(value)})"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if value is None:
        return "null"
    return type(value).__name__


def _redact_url(url: str) -> str:
    p = urlparse(url)
    path = re.sub(r"/[a-z0-9]{20,}(?=/|$)", "/{id}", p.path)
    path = re.sub(r"/api/rotate/[^/]+", "/api/rotate/{signed}", path)
    query = ",".join(sorted({k for k in p.query.split("&") if k})) if p.query else ""
    q = "?" + re.sub(r"=[^,&]*", "=*", query) if query else ""
    return f"{p.scheme}://{p.netloc}{path}{q}"


def _body_shape(text: str, mime: str) -> str:
    if not text:
        return ""
    if "json" in (mime or "") or text.lstrip().startswith(("{", "[")):
        try:
            return _shape(json.loads(text))
        except Exception:  # noqa: BLE001
            return "json(unparsed)"
    if "x-www-form-urlencoded" in (mime or ""):
        return "form{" + ", ".join(sorted({p.split("=")[0] for p in text.split("&")})) + "}"
    return f"{mime or 'text'}({len(text)})"


def _is_static(url: str) -> bool:
    p = urlparse(url)
    if any(h in p.netloc for h in NOISE_HOSTS):
        return True
    if p.path.startswith(("/_next/static/", "/cdn-cgi/", "/fonts/", "/logo/", "/icon")):
        return True
    return p.path.lower().endswith(STATIC_SUFFIXES)


def inventory(path: str) -> int:
    with open(path, "r", encoding="utf-8") as fh:
        har = json.load(fh)
    entries = (har.get("log") or {}).get("entries") or []
    rows = []
    for entry in entries:
        req = entry.get("request") or {}
        resp = entry.get("response") or {}
        url = req.get("url") or ""
        if not url.startswith(("http://", "https://", "wss://")):
            continue
        if _is_static(url):
            continue
        req_mime = ""
        for h in req.get("headers") or []:
            if h.get("name", "").lower() == "content-type":
                req_mime = h.get("value", "")
        resp_mime = ((resp.get("content") or {}).get("mimeType") or "")
        req_body = (req.get("postData") or {}).get("text") or ""
        resp_body = (resp.get("content") or {}).get("text") or ""
        rows.append({
            "method": req.get("method", "?"),
            "url": _redact_url(url),
            "status": resp.get("status", 0),
            "req": _body_shape(req_body, req_mime),
            "resp": _body_shape(resp_body, resp_mime),
            "resp_mime": resp_mime,
        })

    width = max([len(r["method"]) for r in rows] + [6])
    print(f"# {len(rows)} non-static requests in {path}\n")
    for r in rows:
        req = f"  req={r['req']}" if r["req"] else ""
        resp = f"  resp={r['resp']}" if r["resp"] else ""
        print(f"{r['method']:<{width}} {r['status']:>3}  {r['url']}{req}{resp}")

    print("\n# discovered flow")
    paths = {(r["method"], _template(r["url"])) for r in rows}
    for method, endpoint, purpose in FLOW:
        if (method, endpoint) in paths:
            print(f"  {method:<5} {endpoint:<42} {purpose}")
    return 0


def _template(url: str) -> str:
    """'/api/proxies/<cuid>/rotate' -> '/api/proxies/{id}/rotate'."""
    path = urlparse(url).path
    parts = [("{id}" if re.fullmatch(r"[a-z0-9]{20,}", seg) else seg)
             for seg in path.split("/")]
    return "/".join(parts)
