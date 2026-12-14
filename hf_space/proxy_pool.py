#!/usr/bin/env python3
"""Rotating URnetwork proxies for NoneCap's per-IP free credits.

NoneCap's free tier grants 100 credits per exit IP and a solve costs 10, so
one IP lasts ~9-10 solves. Once the API-key credits are exhausted
(capture_captcha signals it), this pool keeps up to ``target_count`` proxies
alive (default: one per parallel account worker), handing each account the
least-used one. A proxy is retired after PROXY_MAX_USES accounts or when a
worker reports a network failure, and replaced with a fresh URnetwork proxy.

Where fresh proxies come from (first that works wins):

1. the promo-proxy-api Cloudflare Worker (``URGEN_WORKER_URL`` +
   ``URGEN_WORKER_SECRET``) - it owns its own URnetwork account registry, so
   its calls run from Cloudflare's addresses instead of the rate-limited
   Space IP. A proxy is only accepted after an exit-IP check through it, and
   only if that IP has not been used before (a proxy may keep the edge IP).
   It reissues only accounts it created itself.
2. local generation via ``urgen/create.py`` (the vendored ur.io acc gen).
   URnetwork rate-limits account creation from shared datacenter IPs
   ("Too many accounts have been created recently from your network
   address"), so this is a last resort.

Failures are reported by the account flow (429, Cloudflare blocks, dead or
slow exits) and retire that worker's proxy immediately.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import capture_captcha

DATA = Path("data")
STATE_FILE = DATA / "proxy_pool.json"
IP_ECHO_URL = "https://api.ipify.org"

# Error text that means the exit IP / proxy is the problem, not the account.
_NETWORK_HINTS = (
    "cloudflare", "challenge", " 429", " 403", " 408", " 502", " 503", " 504",
    "timeout", "timed out", "timed_out", "net::err", "connection", "connect",
    "proxy", "eof", "reset", "tls", "ssl", "bootstrap", "getaddrinfo",
    "unreachable", "navigation",
)


def _urgen_dir() -> Path:
    override = os.environ.get("URGEN_DIR", "").strip()
    return Path(override) if override else Path(__file__).resolve().parent / "urgen"


def _short(proxy: str) -> str:
    """host:port without the auth token embedded in the hostname."""
    parsed = urllib.parse.urlparse(proxy or "")
    host = parsed.hostname or ""
    if host.count(".") >= 2:
        host = host.split(".", 1)[-1]
    return f"{host}:{parsed.port or ''}" if host else "(direct)"


# ---------------------------------------------------------------------------
# promo-proxy-api Worker (Cloudflare) - account registry + proxy issuing
# ---------------------------------------------------------------------------
_WORKER_BLOCKED_UNTIL = 0.0
_WORKER_REJECTS = 0


def _worker_cfg() -> tuple[str, str]:
    return (os.environ.get("URGEN_WORKER_URL", "").strip(),
            os.environ.get("URGEN_WORKER_SECRET", "").strip())


def worker_configured() -> bool:
    url, secret = _worker_cfg()
    return bool(url and secret) and time.monotonic() >= _WORKER_BLOCKED_UNTIL


def _worker_post(path: str, payload: dict | None = None,
                 timeout: float = 60.0) -> dict:
    global _WORKER_BLOCKED_UNTIL
    url, secret = _worker_cfg()
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=json.dumps(payload or {}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {secret}",
                 "content-type": "application/json",
                 "accept": "application/json",
                 # workers.dev sits behind Cloudflare: a browser-like UA avoids
                 # bot filtering of plain python-urllib requests.
                 "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            _WORKER_BLOCKED_UNTIL = time.monotonic() + 600
            print(f"urgen worker blocked (HTTP {exc.code}); skipping it for 10 min",
                  flush=True)
        raise
    return json.loads(raw) if raw else {}


def worker_accounts() -> list[dict]:
    """Accounts known to the Worker (each carries its current proxy)."""
    try:
        return _worker_post("/accounts").get("accounts") or []
    except Exception as exc:  # noqa: BLE001 - worker is best-effort
        print(f"urgen worker /accounts failed: {str(exc)[:160]}", flush=True)
        return []


def worker_reissue(sid: str) -> str:
    """Ask the Worker to issue a new proxy for one of ITS accounts."""
    try:
        data = _worker_post("/reissue", {"sid": sid}, timeout=180.0)
    except Exception as exc:  # noqa: BLE001 - worker is best-effort
        print(f"urgen worker /reissue failed: {str(exc)[:160]}", flush=True)
        return ""
    if not data.get("ok"):
        print(f"urgen worker /reissue error: {str(data.get('error'))[:160]}", flush=True)
        return ""
    return (((data.get("state") or {}).get("proxy") or {})
            .get("https_proxy_url") or "")


def worker_create(timeout: float = 900.0) -> str:
    """Ask the Worker to create a new account; returns its proxy URL.

    /create is asynchronous: the Worker runs the job in a Durable Object
    (waiting for the verification mail) and registers the account when done.
    Poll /accounts for the new registration.
    """
    before = {str(a.get("sid")) for a in worker_accounts()}
    try:
        _worker_post("/create", {}, timeout=60.0)
    except Exception as exc:  # noqa: BLE001 - worker is best-effort
        print(f"urgen worker /create failed: {str(exc)[:160]}", flush=True)
        return ""
    print("urgen worker: account creation started; waiting for its proxy...",
          flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(15)
        for acct in worker_accounts():
            sid = str(acct.get("sid") or "")
            if not sid or sid in before:
                continue
            proxy = str((acct.get("proxy") or {}).get("https_proxy_url") or "")
            if proxy:
                print(f"urgen worker: new account {acct.get('network_name') or sid} ready",
                      flush=True)
                return proxy
    print(f"urgen worker /create: no new proxy after {timeout:.0f}s", flush=True)
    return ""


def proxy_exit_ip(proxy: str, timeout: float = 12.0) -> str:
    """Exit IP seen through `proxy` ('' when the proxy does not work).

    URnetwork issues proxies whose upstream provider is offline: the edge
    completes the CONNECT handshake but no data ever flows. A short timeout is
    enough to tell those apart from working exits (which answer in 2-6s).
    """
    try:
        import requests
    except ImportError:  # pragma: no cover - requests is a project dependency
        return ""
    try:
        r = requests.get(IP_ECHO_URL, proxies={"http": proxy, "https": proxy},
                         timeout=timeout)
        if r.status_code == 200:
            return r.text.strip()
    except Exception:  # noqa: BLE001 - dead / slow exit
        pass
    return ""


# ---------------------------------------------------------------------------
# Local generation (urgen/create.py subprocess)
# ---------------------------------------------------------------------------
def _parse_gen_output(stdout: str) -> dict:
    """Last JSON line with a proxy URL (urgen/polandgen/any generator)."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and (data.get("https") or data.get("http")):
            return data
    return {}


# Consecutive failures of the primary local generator. Once it has failed a
# few times, the fallback generator is tried first.
_LOCAL_FAILURES = 0
# Metadata of the last generated proxy (rotation URL), read by the pool.
LAST_GEN_META: dict = {}


def _run_generator(command: str, outbound: list[str] | None,
                   timeout: float) -> str:
    env = None
    if command and command.lower() != "urgen":
        argv = shlex.split(command)
        cwd = None
        if outbound:
            # Custom generators (e.g. polandgen) read the outbound proxy from
            # the environment: creating the next account through an existing
            # proxy avoids the per-IP registration rate limit.
            env = dict(os.environ)
            env["POLAND_OUTBOUND_PROXY"] = outbound[0]
    else:
        # "" (default) or the literal "urgen": the bundled URnetwork acc gen.
        urgen = _urgen_dir()
        argv = [sys.executable, str(urgen / "create.py")]
        cwd = str(urgen)
        proxies_file = urgen / "proxies.txt"
        try:
            if outbound:
                proxies_file.write_text("\n".join(outbound) + "\n", encoding="utf-8")
            elif proxies_file.exists():
                proxies_file.unlink()
        except OSError as exc:
            print(f"warning: could not write {proxies_file}: {exc}", flush=True)
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"proxy generator failed ({proc.returncode}): "
                           f"{(proc.stderr or proc.stdout).strip()[-300:]}")
    data = _parse_gen_output(proc.stdout)
    url = data.get("https") or data.get("http") or ""
    if not url:
        raise RuntimeError(f"proxy generator produced no proxy URL: {proc.stdout[-300:]}")
    LAST_GEN_META.clear()
    LAST_GEN_META.update(data)
    return url


def generate_local_proxy(outbound: list[str] | None = None,
                         timeout: float = 300.0) -> str:
    """Run the local proxy generators and return the HTTPS proxy URL.

    PROXY_GEN_CMD overrides the primary generator (default urgen/create.py,
    the URnetwork acc gen). PROXY_GEN_FALLBACK_CMD is used when the primary
    failed PROXY_FALLBACK_AFTER times in a row (e.g. a polandgen command when
    URnetwork keeps blocking; the literal "urgen" selects the bundled URnetwork
    generator). `outbound` proxies are handed to the URnetwork generator for
    its own HTTP calls (a shared datacenter IP is rate-limited).
    """
    global _LOCAL_FAILURES
    fallback = os.environ.get("PROXY_GEN_FALLBACK_CMD", "").strip()
    try:
        threshold = int(os.environ.get("PROXY_FALLBACK_AFTER", "3") or 3)
    except ValueError:
        threshold = 3
    prefer_fallback = bool(fallback) and _LOCAL_FAILURES >= threshold
    order = [("fallback", fallback), ("primary", "")] if prefer_fallback \
        else [("primary", ""), ("fallback", fallback)]
    errors: list[str] = []
    for kind, command in order:
        if kind == "fallback" and not command:
            continue
        try:
            url = _run_generator(command, outbound, timeout)
        except Exception as exc:  # noqa: BLE001 - try the other generator
            errors.append(f"{kind}: {str(exc)[:220]}")
            if kind == "primary":
                _LOCAL_FAILURES += 1
            continue
        if kind == "primary":
            _LOCAL_FAILURES = 0
        else:
            print("using the fallback proxy generator (polandgen)", flush=True)
            _LOCAL_FAILURES = max(_LOCAL_FAILURES, threshold)
        return url
    raise RuntimeError("; ".join(errors)[-500:] or "no proxy generator configured")


def _rotate_via_url(url: str, timeout: int = 30) -> bool:
    """Call a proxy's rotation URL (GET, falling back to POST)."""
    try:
        import requests
    except ImportError:  # pragma: no cover
        return False
    for method in ("GET", "POST"):
        try:
            r = requests.request(method, url, timeout=timeout,
                                 headers={"user-agent": "Mozilla/5.0"})
        except Exception as exc:  # noqa: BLE001 - network error
            raise RuntimeError(f"rotation request failed: {type(exc).__name__}: {exc}") from exc
        if r.status_code < 400:
            return True
        if r.status_code not in (404, 405):
            return False
    return False


class ProxyPool:
    """Per-account proxy source; rotates IP on credit exhaustion or failures.

    In API-key mode every account gets ``base_proxy``. In free-tier mode up to
    ``target_count`` proxies are kept alive with per-IP use counters.
    """

    def __init__(self, base_proxy: str, max_uses: int | None = None,
                 state_file: Path | None = None, target_count: int | None = None) -> None:
        self.base = base_proxy
        self.max_uses = max(1, max_uses or int(os.environ.get("PROXY_MAX_USES", "9") or 9))
        self.target_count = max(1, target_count or int(os.environ.get("PROXY_POOL_SIZE", "3") or 3))
        self.state_file = state_file if state_file is not None else STATE_FILE
        self._lock = threading.Lock()
        self._gen_lock = threading.Lock()   # serialises proxy generation only
        self._local = threading.local()
        self.rotate_pending = False
        self._gen_failures = 0
        self._gen_next_try = 0.0
        self._retired: set[str] = set()   # proxies we must not reuse silently
        state = self._load()
        self.key_proxy = state.get("key_proxy") or base_proxy
        self.leases: list[dict] = [
            {"url": str(p.get("url")), "uses": int(p.get("uses") or 0)}
            for p in (state.get("proxies") or []) if p.get("url")]
        self.rotate_urls = {str(k): str(v) for k, v in
                            (state.get("rotate_urls") or {}).items() if v}
        self.rotated_at = {str(k): float(v) for k, v in
                           (state.get("rotated_at") or {}).items()}
        self.used_ips = [str(x) for x in (state.get("used_ips") or []) if x]
        self.account_uses = {str(k): int(v) for k, v in
                             (state.get("account_uses") or {}).items()}
        # Recently issued proxies, newest first: used as outbound connections
        # while generating the next one locally.
        self.known = [p for p in (state.get("known") or []) if p]
        for p in [self.base] + [lease["url"] for lease in self.leases]:
            if p and p not in self.known:
                self.known.append(p)
        self.known = self.known[:5]

    def _load(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except Exception:  # noqa: BLE001 - missing/corrupt state just starts fresh
            return {}

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            # Unique temp name: a second worker process (if one ever runs)
            # must not lose the state on a shared ".json.tmp".
            tmp = self.state_file.with_name(
                f"{self.state_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(json.dumps({
                    "key_proxy": self.key_proxy,
                    "proxies": self.leases,
                    "rotate_urls": self.rotate_urls,
                    "rotated_at": self.rotated_at,
                    "known": self.known,
                    "used_ips": self.used_ips[:50],
                    "account_uses": self.account_uses,
                }))
                os.replace(tmp, self.state_file)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 - persistence is best-effort
            pass

    # -- failure reporting ------------------------------------------------
    def request_rotation(self, reason: str = "") -> None:
        """Retire this worker's current proxy (429 / CF block / dead exit)."""
        with self._lock:
            self.rotate_pending = True
            url = getattr(self._local, "lease", "")
            for lease in self.leases:
                if lease["url"] == url:
                    lease["uses"] = self.max_uses
            if url:
                self._retired.add(url)
            self._save()
        if reason:
            print(f"proxy rotation requested ({reason})", flush=True)

    def rotate_now(self, reason: str = "") -> str:
        """Generate a fresh proxy immediately; returns it ('' when it failed)."""
        with self._lock:
            self.rotate_pending = False
            if time.monotonic() < self._gen_next_try:
                # Generation just failed (urgen rate limit / Worker blocked).
                # Retrying it per account costs a 5-minute subprocess each
                # time; let the caller keep its current exit until the
                # backoff expires.
                wait = self._gen_next_try - time.monotonic()
                print(f"proxy rotation skipped"
                      f"{(' (' + reason + ')') if reason else ''}: "
                      f"retry generation in {wait:.0f}s", flush=True)
                return ""
        with self._gen_lock:   # never hold self._lock across network I/O
            fresh = self._new_proxy(reason)
        if fresh:
            with self._lock:
                self.key_proxy = fresh
                # Replace this worker's lease instead of piling up new ones.
                current = getattr(self._local, "lease", "")
                self.leases = [p for p in self.leases if p["url"] != current]
                self.leases = ([{"url": fresh, "uses": 1}]
                               + [p for p in self.leases if p["url"] != fresh])
                del self.leases[self.target_count:]
                self._local.lease = fresh
                self._save()
        return fresh

    # -- proxy generation -------------------------------------------------
    def _accept_worker_proxy(self, proxy: str) -> str:
        """Return `proxy` when it works and its exit IP has not been used yet."""
        global _WORKER_BLOCKED_UNTIL, _WORKER_REJECTS
        ip = proxy_exit_ip(proxy, timeout=12)
        with self._lock:   # _save() iterates these from other threads
            fresh_ip = bool(ip) and ip not in self.used_ips
            if fresh_ip:
                self.used_ips = ([ip] + [x for x in self.used_ips if x != ip])[:50]
                _WORKER_REJECTS = 0
            else:
                _WORKER_REJECTS += 1
                if _WORKER_REJECTS >= 2:
                    # The Worker keeps issuing proxies that cannot tunnel
                    # (CONNECT 503/504 from the URnetwork edge): stop creating
                    # accounts for a while instead of churning.
                    _WORKER_BLOCKED_UNTIL = time.monotonic() + 600
                    print("urgen worker: issued proxies are unusable; "
                          "skipping it for 10 min", flush=True)
        if fresh_ip:
            print(f"proxy renewed via ur.io worker: {_short(proxy)} (exit {ip})",
                  flush=True)
            return proxy
        print(f"proxy {_short(proxy)} unusable "
              f"(exit {ip or 'no connection'}"
              f"{', already used' if ip in self.used_ips else ''})", flush=True)
        return ""

    def _renew_via_worker(self) -> str:
        if not worker_configured():
            return ""
        accounts = worker_accounts()
        accounts.sort(key=lambda a: self.account_uses.get(str(a.get("sid")), 0))
        # Count the ATTEMPT, not only the acceptance: otherwise the two
        # least-used accounts are checked (and reissued) on every rotation
        # while the remaining known-good proxies are never examined.
        for acct in accounts[:4]:
            sid = str(acct.get("sid") or "")
            if not sid:
                continue
            with self._lock:
                self.account_uses[sid] = self.account_uses.get(sid, 0) + 1
            proxy = str((acct.get("proxy") or {}).get("https_proxy_url") or "")
            ok = self._accept_worker_proxy(proxy) if proxy else ""
            if not ok:
                proxy = worker_reissue(sid)  # safe: this Worker owns the account
                ok = self._accept_worker_proxy(proxy) if proxy else ""
            if ok:
                return ok
        if not worker_configured():
            return ""   # the rejections above just tripped the backoff
        proxy = worker_create(timeout=300)
        return self._accept_worker_proxy(proxy) if proxy else ""

    def _accept_local_proxy(self, proxy: str) -> str:
        """Return `proxy` when it tunnels to a not-yet-used exit IP."""
        ip = proxy_exit_ip(proxy)
        if ip:
            with self._lock:
                if ip not in self.used_ips:
                    self.used_ips = ([ip] + [x for x in self.used_ips if x != ip])[:50]
                    print(f"proxy renewed via local urgen: {_short(proxy)} "
                          f"(exit {ip})", flush=True)
                    return proxy
            print(f"proxy {_short(proxy)} usable but exit {ip} already used; "
                  "discarding", flush=True)
            return ""
        # URnetwork's edge accepts the connection but the upstream provider is
        # offline (CONNECT hangs), so the browser would fail every page load.
        print(f"proxy {_short(proxy)} does not tunnel (no connection); "
              "discarding", flush=True)
        return ""

    def _generate_local(self) -> str:
        # The proxy this worker holds right now is the best outbound choice:
        # the generator then creates the next account from a working IP.
        current = getattr(self._local, "lease", "")
        outbound = ([current] if current else []) + [p for p in self.known if p and p != current]
        try:
            fresh = generate_local_proxy(outbound)
        except Exception as exc:  # noqa: BLE001 - keep the current proxy
            if not outbound:
                print(f"proxy rotation failed: {str(exc)[:200]}", flush=True)
                return ""
            print(f"proxy generation via {len(outbound)} existing proxy(ies) failed: "
                  f"{str(exc)[:180]}; retrying direct", flush=True)
            try:
                fresh = generate_local_proxy([])
            except Exception as exc2:  # noqa: BLE001
                print(f"proxy rotation failed: {str(exc2)[:200]}", flush=True)
                return ""
        # urgen reports the proxy the API issued, not that it tunnels. Verify
        # the exit before the browser gets it: a dead exit otherwise burns 3
        # x 60s of page-load retries plus the HTTP bootstrap per account.
        if fresh and LAST_GEN_META.get("rotation_url"):
            with self._lock:
                self.rotate_urls[fresh] = str(LAST_GEN_META["rotation_url"])
        return self._accept_local_proxy(fresh) if fresh else ""

    def _new_proxy(self, reason: str) -> str:
        """Generate a proxy (slow: network + subprocess). Never holds _lock."""
        prefer_local = os.environ.get("PROXY_PREFER_LOCAL", "").strip().lower() \
            in ("1", "true", "yes", "on")
        if prefer_local:
            # The user picked the local generator (e.g. polandgen): don't let
            # the ur.io Worker path run first and waste minutes on dead proxies.
            fresh = self._generate_local() or self._renew_via_worker()
        else:
            fresh = self._renew_via_worker() or self._generate_local()
        with self._lock:
            if fresh:
                self._gen_failures = 0
                self._gen_next_try = 0.0
                self.known = [fresh] + [p for p in self.known if p != fresh][:4]
            else:
                # Back off instead of retrying a failing generator on every
                # account (30s, 60s, ... capped at 10 min).
                self._gen_failures += 1
                self._gen_next_try = time.monotonic() + min(
                    600.0, 30.0 * (2 ** (self._gen_failures - 1)))
        if fresh:
            print(f"proxy rotated: {_short(fresh)}"
                  f"{(' (' + reason + ')') if reason else ''}", flush=True)
        return fresh

    def _take_lease_locked(self) -> str:
        """Use the least-used live lease (or the base proxy when none is left)."""
        if not self.leases and self.base not in self._retired:
            # Track the base proxy as a lease too, so a failure can retire it.
            self.leases.append({"url": self.base, "uses": 0})
        if not self.leases:
            self._local.lease = self.base
            return self.base
        lease = min(self.leases, key=lambda p: (p["uses"], p["url"]))
        lease["uses"] += 1
        self._local.lease = lease["url"]
        self._save()
        return lease["url"]

    def rotate_current_ip(self, reason: str = "") -> bool:
        """Rotate the exit IP of this worker's rotating proxy (if it has one).

        Used instead of creating a new account when NoneCap's per-IP free
        quota is used up: the proxy service allows one rotation per minute.
        """
        with self._lock:
            url = getattr(self._local, "lease", "") or self.key_proxy
            rotate_url = self.rotate_urls.get(url, "")
            cooldown = float(os.environ.get("PROXY_ROTATE_COOLDOWN", "60") or 60)
            if not rotate_url or time.monotonic() - self.rotated_at.get(url, 0.0) < cooldown:
                return False
            self.rotated_at[url] = time.monotonic()
        old_ip = proxy_exit_ip(url, timeout=12)
        try:
            if not _rotate_via_url(rotate_url):
                print(f"proxy rotation URL rejected for {_short(url)}", flush=True)
                return False
        except Exception as exc:  # noqa: BLE001 - keep the proxy
            print(f"proxy rotation failed: {str(exc)[:160]}", flush=True)
            return False
        for _ in range(6):
            time.sleep(5)
            new_ip = proxy_exit_ip(url, timeout=12)
            if new_ip and new_ip != old_ip:
                print(f"proxy exit IP rotated: {old_ip or '?'} -> {new_ip}"
                      f"{(' (' + reason + ')') if reason else ''}", flush=True)
                with self._lock:
                    for lease in self.leases:
                        if lease["url"] == url:
                            lease["uses"] = 0
                    self._save()
                return True
        print("proxy IP did not change after rotation", flush=True)
        return False

    # -- per-account lease ------------------------------------------------
    def current(self) -> str:
        """Proxy this worker thread holds now, if it is still usable.

        Returns "" when the lease was retired (failure reported): the caller
        should then acquire a replacement.
        """
        with self._lock:
            url = getattr(self._local, "lease", "")
            if url and any(p["url"] == url and p["uses"] < self.max_uses
                           for p in self.leases):
                return url
            return ""

    def acquire(self) -> str:
        """Proxy for the next account (one lease per parallel worker)."""
        rotate = False
        with self._lock:
            if not capture_captcha.nonecap_free_tier_active():
                # API-key mode: connect directly from the HF Space IP - no
                # proxy and no URnetwork generation. Only a reported failure
                # (blocked IP) falls back to generating one.
                rotate = self.rotate_pending
                self.rotate_pending = False
                if not rotate:
                    self._local.lease = ""
                    return ""
            else:
                self.rotate_pending = False   # lease retirement already handled it
                self.leases = [p for p in self.leases if p["uses"] < self.max_uses]
                need_proxy = len(self.leases) < self.target_count
                if not need_proxy or time.monotonic() < self._gen_next_try:
                    return self._take_lease_locked()
        # Generation happens OUTSIDE self._lock (it can take minutes). If
        # another worker is already generating, don't wait: use a lease.
        if not self._gen_lock.acquire(blocking=False):
            with self._lock:
                return self._take_lease_locked()
        try:
            fresh = self._new_proxy("network failure" if rotate else "free-tier pool")
        finally:
            self._gen_lock.release()
        with self._lock:
            if fresh:
                self.leases.append({"url": fresh, "uses": 1})
                self._local.lease = fresh
                self._save()
                return fresh
            return self._take_lease_locked()


# ---------------------------------------------------------------------------
# Process-wide hook so library code (manual_register/gen) can report failures
# without owning a pool (standalone CLI runs have none).
# ---------------------------------------------------------------------------
_ACTIVE_POOL: ProxyPool | None = None


def set_active_pool(pool: ProxyPool | None) -> None:
    global _ACTIVE_POOL
    _ACTIVE_POOL = pool


def is_network_failure(exc: BaseException) -> bool:
    text = f" {str(exc).lower()}"
    return any(hint in text for hint in _NETWORK_HINTS)


def report_failure(reason: str = "") -> None:
    if _ACTIVE_POOL is not None:
        _ACTIVE_POOL.request_rotation(reason)


def report_network_failure(exc: BaseException, where: str = "") -> bool:
    """Request rotation when `exc` looks like an IP/proxy problem."""
    if _ACTIVE_POOL is None or not is_network_failure(exc):
        return False
    _ACTIVE_POOL.request_rotation(f"{where}: {str(exc)[:100]}" if where else str(exc)[:100])
    return True


def rotate_ip_or_fail(reason: str = "") -> bool:
    """Rotate the current proxy's IP; retire it when that is not possible."""
    if _ACTIVE_POOL is None:
        return False
    if _ACTIVE_POOL.rotate_current_ip(reason):
        return True
    _ACTIVE_POOL.request_rotation(reason)
    return False


def fresh_proxy(reason: str = "") -> str:
    """Rotate now and return the new proxy ('' when there is no pool / it failed)."""
    if _ACTIVE_POOL is None:
        return ""
    return _ACTIVE_POOL.rotate_now(reason)
