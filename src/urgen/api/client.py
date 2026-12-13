"""HTTP layer: JSON calls, outbound proxy rotation, error helpers."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import config
from log import console, fail

# Proxy statuses that mean "this outbound proxy is broken" (0 = cannot connect)
PROXY_FAIL_STATUS = (0, 502, 503, 504)


class ProxyPool:
    """Round-robin pool of outbound proxies read from proxies.txt.

    One proxy per account; on connection failure the pool rotates to the
    next one (and stays there for the remaining accounts).
    """

    def __init__(self, urls=None):
        self.urls = list(urls or [])
        self.idx = 0
        self.lock = threading.Lock()

    def current(self):
        if not self.urls:
            return None
        with self.lock:
            return self.urls[self.idx % len(self.urls)]

    def advance(self):
        with self.lock:
            self.idx += 1
        return self.current()


POOL = ProxyPool()


def load_proxies():
    """Read proxies.txt — one proxy per line (# comments, scheme defaults to http)."""
    path = config.ROOT / config.CFG.get("proxies_file", "proxies.txt")
    if not config.CFG.get("use_proxies") or not path.exists():
        return []
    urls = []
    for line in path.read_text().splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith(("socks4://", "socks5://", "socks://")):
            console.warn("Proxies", f"skipping socks (not supported by urllib): {s}")
            continue
        if "://" not in s:
            s = "http://" + s
        urls.append(s)
    return urls


def reset_pool():
    """(Re)load proxies.txt into the global pool."""
    global POOL
    POOL = ProxyPool(load_proxies())
    return POOL


def short_proxy(proxy):
    """host:port part of a proxy URL (credentials hidden)."""
    return (proxy or "-").split("@")[-1]


def _request_once(method, path, body, token, base, timeout, proxy):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": "gen/1.0"}
    if base == config.API_BASE:
        headers["X-Client-Version"] = config.CLIENT_VERSION
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    if proxy:
        # stdlib urllib cannot speak to an HTTPS proxy (TLS to the proxy, then
        # CONNECT); requests/urllib3 can. urgen runs inside promo-nitro, whose
        # requirements include requests.
        try:
            import requests
        except ImportError:
            requests = None
        if requests is not None:
            try:
                resp = requests.request(
                    method, base + path, data=data, headers=headers,
                    proxies={"http": proxy, "https": proxy}, timeout=timeout)
            except Exception as e:  # noqa: BLE001 - network errors become status 0
                return {"error": {"message": "%s: %s" % (type(e).__name__, e)},
                        "_status": 0}
            return _parse_response(resp.content, resp.status_code)
    req = urllib.request.Request(base + path, data=data, method=method)
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        resp_cm = urllib.request.urlopen(req, timeout=timeout)
        with resp_cm as resp:
            return _parse_response(resp.read(), resp.status)
    except urllib.error.HTTPError as e:
        return _parse_response(e.read(), e.code)
    except Exception as e:  # noqa: BLE001
        return {"error": {"message": "%s: %s" % (type(e).__name__, e)}, "_status": 0}


def _parse_response(raw, status):
    try:
        obj = json.loads(raw) if raw else {}
        if not isinstance(obj, dict):
            obj = {"error": {"message": str(obj)}}
    except Exception:  # noqa: BLE001 - non-JSON error body
        obj = {"error": {"message": raw.decode("utf-8", "replace")[:300]}}
    if status and status >= 400:
        obj["_status"] = status
    return obj


def api(method, path, body=None, token=None, base=None, timeout=30):
    """JSON API call. Always returns a dict ({"error": ..., "_status": n}).

    Every call (URnetwork API and the temp-mail worker) goes through POOL's
    outbound proxies when proxies.txt is configured, rotating on proxy
    failures. That keeps account creation off a shared datacenter IP, which
    URnetwork rate-limits ("connecting too frequently from your network
    address").
    """
    base = base or config.API_BASE
    use_pool = bool(POOL.urls)
    tries = len(POOL.urls) if use_pool else 1
    result = None
    for attempt in range(tries):
        proxy = POOL.current() if use_pool else None
        result = _request_once(method, path, body, token, base, timeout, proxy)
        if result.get("_status") in PROXY_FAIL_STATUS and attempt + 1 < tries:
            console.warn(
                "Outbound proxy",
                f"failed {short_proxy(proxy)} → next ({attempt + 2}/{tries})",
            )
            POOL.advance()
            continue
        return result
    return result


def err_of(r):
    """Extract the error message from an API response, if any."""
    if not isinstance(r, dict):
        return None
    if isinstance(r.get("error"), dict):
        return r["error"].get("message") or str(r["error"])
    if isinstance(r.get("error"), str):
        return r["error"]
    if r.get("message") and r.get("_status", 0) >= 400:
        return r.get("message")
    return None


def die_api(step, r):
    """Abort the current operation with a styled API error."""
    fail(f"{step} failed", r)
