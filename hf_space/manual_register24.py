#!/usr/bin/env python3
"""manual_register24.py - unlimited accounts, fully hardcoded settings.

Same flow as manual_register.py (mode 4: browser solve -> HTTP finish), but it
keeps creating accounts forever (Ctrl+C to stop) and every setting is
hardcoded below - no .env, no prompts, no CLI flags. PARALLEL accounts run at
the same time, each in its own browser.

On top of the normal webhook + accounts.jsonl / accounts.txt / promo.txt
saving, each new promo link is also POSTed to PROMO_WEBHOOK_URL as a plain
Discord embed (no Components V2) from the background promo-mail waiter.

manual_register.py is NOT modified by this script; it only imports it.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# HARDCODED SETTINGS (no .env)
# ---------------------------------------------------------------------------
PROXY = "http://USER:PASSWORD@HOST:PORT"  # <-- SET YOUR PROXY HERE
# Optional: extra proxy URLs rotated per account. Each proxy token pins a
# different exit IP, and NoneCap's free quota is per exit IP ("Out of free
# solves") — rotating fresh tokens restores free solves. Empty = always PROXY.
PROXY_LIST: list[str] = []
# NoneCap free tier: 100 credits per exit IP, 10 per solve (~9-10 solves).
# Once the API-key credits are exhausted, a fresh URnetwork proxy is generated
# (urgen/ = ur.io acc gen) every PROXY_MAX_USES accounts to get a new IP's
# free quota. Ignored while PROXY_LIST is non-empty.
PROXY_MAX_USES = 9
# Local proxy generators: polandgen (proxypoland.com mobile proxies) first;
# after this many consecutive failures fall back to urgen (URnetwork).
PROXY_SOURCE = "polandgen"   # "polandgen" | "urgen" | "ask" (ask only on a TTY)
PROXY_FALLBACK_AFTER = 2
POLANDGEN_CMD = f"{sys.executable} polandgen/create.py"
URGEN_FALLBACK_CMD = "urgen"
# Temp-mail API also used by polandgen (same contract as gen.TempMail).
MAIL_BASE = "https://temp-mail.example.workers.dev"
# ur.io Worker (Cloudflare) - owns the URnetwork account registry, so proxy
# renewal runs from Cloudflare's addresses instead of the rate-limited Space
# IP. Each renewed proxy is exit-IP checked before use. Empty = local urgen.
URGEN_WORKER_URL = ""  # e.g. https://promo-proxy-api.<account>.workers.dev
URGEN_WORKER_SECRET = ""
# Optional NoneCap API key from dashboard.nonecap.com (paid credits; bypasses
# the per-IP free quota). Empty = anonymous free tier.
NONECAP_USER_KEY = ""
# Fallback keys: when the primary key's credits run out (hCaptcha solve times
# out), the next browser launch is provisioned with the next key here.
NONECAP_FALLBACK_KEYS: list[str] = []
MAIL_DOMAIN = "auto"
CAPTCHA_WAIT = 300
REGISTER_ONLY = False
COUNTRY = 'US'
# Accounts created at the same time (each opens its own browser window).
PARALLEL = 3

# Normal webhook: Components V2 (Email / Epic account / promo link) - same as
# manual_register.py.
WEBHOOK_URL = 'https://discord.com/api/webhooks/YOUR_WEBHOOK_ID/YOUR_WEBHOOK_TOKEN'
WEBHOOK_TIMEOUT = 900
WEBHOOK_POLL = 20

# Extra webhook that receives ONLY the promo link (plain embed, no V2).
# Fill this in with the second webhook URL.
PROMO_WEBHOOK_URL = "https://discord.com/api/webhooks/YOUR_WEBHOOK_ID/YOUR_WEBHOOK_TOKEN"

RESTART_DELAY = 5.0          # seconds between accounts per worker (promo-mail wait runs in the background)
# Rotate the proxypoland exit IP after this many accounts (a "cycle": one per
# parallel worker). The proxy service allows one rotation per minute, and each
# fresh IP brings a fresh NoneCap free quota (100 credits = ~9 solves).
PROXY_ROTATE_EVERY = 3


def _export_env() -> None:
    """Feed the hardcoded values to manual_register/gen (they read os.environ)."""
    os.environ["WEBHOOK_URL"] = WEBHOOK_URL
    os.environ["WEBHOOK_TIMEOUT"] = str(WEBHOOK_TIMEOUT)
    os.environ["WEBHOOK_POLL"] = str(WEBHOOK_POLL)
    os.environ["EPIC_COUNTRY"] = COUNTRY
    os.environ.pop("EPIC_PROXY", None)   # PROXY is passed explicitly
    if MAIL_BASE:
        os.environ.setdefault("TEMPMAIL_BASE", MAIL_BASE)
    if NONECAP_USER_KEY:
        os.environ["NONECAP_USER_KEY"] = NONECAP_USER_KEY
    # else: leave any ambient NONECAP_USER_KEY (Space secret / .env) intact
    if NONECAP_FALLBACK_KEYS:
        os.environ["NONECAP_FALLBACK_KEYS"] = ",".join(NONECAP_FALLBACK_KEYS)
    if URGEN_WORKER_URL and URGEN_WORKER_SECRET:
        os.environ["URGEN_WORKER_URL"] = URGEN_WORKER_URL
        os.environ["URGEN_WORKER_SECRET"] = URGEN_WORKER_SECRET


def main() -> int:
    os.chdir(ROOT)   # run_manual writes data/ and logs/ relative to the project
    _export_env()
    import manual_register as mr
    import proxy_pool

    source = PROXY_SOURCE
    if source == "ask" and sys.stdin.isatty():
        source = (input("proxy source [polandgen/urgen] (polandgen): ").strip().lower()
                  or "polandgen")
    if source == "urgen":
        os.environ.pop("PROXY_GEN_CMD", None)
        os.environ.pop("PROXY_GEN_FALLBACK_CMD", None)
        os.environ.pop("PROXY_PREFER_LOCAL", None)
        pool_target = PARALLEL
    else:
        os.environ["PROXY_GEN_CMD"] = POLANDGEN_CMD
        os.environ["PROXY_GEN_FALLBACK_CMD"] = URGEN_FALLBACK_CMD
        os.environ["PROXY_FALLBACK_AFTER"] = str(PROXY_FALLBACK_AFTER)
        os.environ["PROXY_PREFER_LOCAL"] = "1"   # polandgen before the Worker
        # Keep one proxy per parallel worker in reserve: the mobile IP can
        # only be rotated once a minute, so a spare must already exist.
        pool_target = PARALLEL
    print(f"proxy source: {source}", flush=True)
    pool = proxy_pool.ProxyPool(PROXY, max_uses=PROXY_MAX_USES,
                                target_count=pool_target)
    proxy_pool.set_active_pool(pool)

    counter = 0
    counter_lock = threading.Lock()
    stop = threading.Event()
    activity: dict[str, float] = {}
    activity_lock = threading.Lock()

    def worker() -> None:
        nonlocal counter
        failures = 0
        name = threading.current_thread().name
        while not stop.is_set():
            with activity_lock:
                activity[name] = time.monotonic()
            try:
                with counter_lock:
                    counter += 1
                    created = counter
                proxy = (PROXY_LIST[(created - 1) % len(PROXY_LIST)]
                         if PROXY_LIST else pool.acquire())
                print(f"\n=== manual_register24: account #{created} "
                      f"({time.strftime('%H:%M:%S')}) ===", flush=True)
                _phost = urllib.parse.urlparse(proxy).hostname or ""
                _phost = _phost.split(".", 1)[-1] if _phost.count(".") >= 2 else _phost
                _plabel = f"{_phost}:{urllib.parse.urlparse(proxy).port or ''}" if proxy else "(direct)"
                print(f"proxy: {_plabel} "
                      f"({'rotated ' + str((created - 1) % len(PROXY_LIST) + 1) + '/' + str(len(PROXY_LIST)) if PROXY_LIST else 'PROXY'})",
                      flush=True)
                rc = None
                try:
                    rc = mr.run_manual(proxy, MAIL_DOMAIN, CAPTCHA_WAIT,
                                       register_only=REGISTER_ONLY,
                                       webhook_timeout=WEBHOOK_TIMEOUT,
                                       promo_wait_async=True,
                                       promo_webhook_url=PROMO_WEBHOOK_URL)
                    if rc in (2, 3):  # register page never loaded / Epic blocked the IP
                        # rc 3: run_manual already rotated (blocked exit) or only
                        # requested a rotation (NoneCap cannot solve here) -
                        # reuse the proxy this worker holds instead of asking
                        # the pool for (and possibly generating) another one.
                        # rc 2: rotate now (dead/slow proxy).
                        retry_proxy = ((pool.current() or pool.acquire()) if rc == 3
                                       else pool.rotate_now("register page load failed"))
                        if retry_proxy and retry_proxy != proxy:
                            print(f"account #{created}: retrying with a fresh proxy",
                                  flush=True)
                            rc = mr.run_manual(retry_proxy, MAIL_DOMAIN, CAPTCHA_WAIT,
                                               register_only=REGISTER_ONLY,
                                               webhook_timeout=WEBHOOK_TIMEOUT,
                                               promo_wait_async=True,
                                               promo_webhook_url=PROMO_WEBHOOK_URL)
                except Exception as exc:  # noqa: BLE001 - keep going
                    print(f"account #{created} failed: {type(exc).__name__}: {exc}",
                          file=sys.stderr, flush=True)
                print(f"=== account #{created} done (rc={rc}) ===", flush=True)
                if PROXY_ROTATE_EVERY and created % PROXY_ROTATE_EVERY == 0:
                    pool.rotate_current_ip(f"cycle of {PROXY_ROTATE_EVERY} accounts done")
                failures = 0 if rc == 0 else failures + 1
            except Exception as exc:  # noqa: BLE001 - a worker must never die
                failures += 1
                print(f"worker thread error: {type(exc).__name__}: {exc}; continuing",
                      file=sys.stderr, flush=True)
            with activity_lock:
                activity[name] = time.monotonic()
            # Back off when things keep failing (temp-mail down, dead proxy...)
            # instead of hammering every 5 seconds.
            delay = (RESTART_DELAY if failures == 0
                     else min(300.0, RESTART_DELAY * (2 ** min(failures, 6))))
            time.sleep(delay)

    threads = [threading.Thread(target=worker, name=f"account-{i + 1}", daemon=True)
               for i in range(max(1, PARALLEL))]
    for thread in threads:
        thread.start()
    last_warn: dict[str, float] = {}
    try:
        while not stop.is_set():
            time.sleep(5)
            for i, thread in enumerate(threads):
                if not thread.is_alive():   # belt and braces: bring it back
                    threads[i] = threading.Thread(target=worker, name=f"account-{i + 1}",
                                                  daemon=True)
                    threads[i].start()
                    print(f"restarted worker thread account-{i + 1}", flush=True)
                else:
                    # A thread wedged inside a browser call can't be killed;
                    # at least surface it (CDP calls time out after 60s, so a
                    # many-minutes gap means a real problem).
                    with activity_lock:
                        idle = time.monotonic() - activity.get(thread.name, 0.0)
                    if idle > 7200 and time.monotonic() - last_warn.get(thread.name, 0) > 600:
                        last_warn[thread.name] = time.monotonic()
                        print(f"warning: worker thread {thread.name} has made no progress "
                              f"for {idle / 60:.0f} min", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        stop.set()
        print(f"\nStopped after {counter} account(s) started.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
