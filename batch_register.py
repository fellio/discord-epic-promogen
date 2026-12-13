#!/usr/bin/env python3
"""Batch runner: many accounts with a configurable thread count.

Each account runs the full Mode 4 flow (browser solve -> HTTP finish) in its
own worker thread. Settings come from a JSON file, the CLI, or the prompts.

    python3 batch_register.py --count 10 --threads 3
    python3 batch_register.py --config batch.json
    python3 batch_register.py            # interactive prompts

JSON config (any subset of these keys):

    {
      "count": 10,
      "threads": 3,
      "proxy": "https://user:pass@host:port",
      "mail_domain": "auto",
      "captcha_wait": 300,
      "register_only": false,
      "webhook_timeout": 900,
      "webhook_url": "https://discord.com/api/webhooks/ID/TOKEN"
    }

`webhook_url` is exported as WEBHOOK_URL for the run. Each account opens its
own Chrome window, so keep `threads` at or below what the machine can drive
comfortably (2-4 is typical).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import gen

DEFAULTS = {
    "count": 1,
    "threads": 1,
    "proxy": "",
    "mail_domain": "auto",
    "captcha_wait": 300,
    "register_only": False,
    "webhook_timeout": 900,
    "webhook_url": "",
}


def _ask(prompt: str, default: str) -> str:
    value = input(f"{prompt} [{default}]: ").strip()
    return value or default


def load_settings(config_file: str | None, use_prompts: bool) -> dict:
    settings = dict(DEFAULTS)
    if config_file:
        settings.update(json.loads(Path(config_file).read_text(encoding="utf-8")))
    else:
        env_proxy = os.environ.get("EPIC_PROXY", "")
        if use_prompts:
            settings["proxy"] = _ask("Proxy URL (Enter = .env value; 'none' = direct)", env_proxy)
            settings["mail_domain"] = _ask("Mail domain (Enter = auto, gmo.cc.cd preferred)", "auto")
            settings["count"] = int(_ask("How many accounts", "1"))
            settings["threads"] = int(_ask("Parallel threads", "1"))
            settings["captcha_wait"] = max(30, int(_ask("Captcha wait seconds", "300")))
            settings["webhook_timeout"] = int(_ask("Promo email wait seconds", "900"))
            settings["register_only"] = _ask("Register only, skip purchase? y/n", "n").lower() == "y"
            settings["webhook_url"] = _ask("Webhook URL (Enter = .env value)", os.environ.get("WEBHOOK_URL", ""))
        else:
            settings["proxy"] = env_proxy
            settings["webhook_url"] = os.environ.get("WEBHOOK_URL", "")
    if str(settings["proxy"]).lower() == "none":
        settings["proxy"] = ""
    settings["count"] = max(1, int(settings["count"]))
    settings["threads"] = max(1, int(settings["threads"]))
    return settings


def main(argv: list[str] | None = None) -> int:
    gen.load_dotenv()
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=None, help="JSON settings file")
    p.add_argument("--count", type=int, default=None, help="accounts to create")
    p.add_argument("--threads", type=int, default=None, help="parallel workers")
    p.add_argument("--proxy", default=None, help="Epic proxy URL ('none' = direct)")
    p.add_argument("--domain", default=None, help="mail domain ('auto' = preferred/random)")
    p.add_argument("--captcha-wait", type=int, default=None, help="seconds to wait for a solve")
    p.add_argument("--webhook-timeout", type=int, default=None, help="seconds to wait for promo mail")
    p.add_argument("--webhook", default=None, help="promo code webhook URL")
    p.add_argument("--register-only", action="store_true", help="skip purchase")
    args = p.parse_args(argv)

    interactive = not any(v is not None for v in
                          (args.config, args.count, args.threads, args.proxy,
                           args.domain, args.webhook)) and not args.register_only
    settings = load_settings(args.config, interactive)
    for key, value in (("count", args.count), ("threads", args.threads),
                       ("proxy", args.proxy), ("mail_domain", args.domain),
                       ("captcha_wait", args.captcha_wait),
                       ("webhook_timeout", args.webhook_timeout),
                       ("webhook_url", args.webhook)):
        if value is not None:
            settings[key] = value
    if args.register_only:
        settings["register_only"] = True
    if str(settings["proxy"]).lower() == "none":
        settings["proxy"] = ""
    if settings["webhook_url"]:
        os.environ["WEBHOOK_URL"] = str(settings["webhook_url"])

    import manual_register as mr

    count, threads = int(settings["count"]), int(settings["threads"])
    print(f"batch: {count} account(s), {threads} thread(s), proxy="
          f"{gen.mask_proxy(settings['proxy']) if settings['proxy'] else 'no'}", flush=True)
    started = time.time()
    results: list[dict] = []

    def one(index: int) -> dict:
        t0 = time.time()
        try:
            rc = mr.run_manual(settings["proxy"], str(settings["mail_domain"]),
                               int(settings["captcha_wait"]),
                               register_only=bool(settings["register_only"]),
                               webhook_timeout=int(settings["webhook_timeout"]))
        except SystemExit as exc:
            rc = f"exit {exc.code}"
        except Exception as exc:  # noqa: BLE001
            rc = f"EXC {type(exc).__name__}: {str(exc)[:160]}"
        return {"n": index, "rc": rc, "secs": round(time.time() - t0)}

    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(one, i) for i in range(1, count + 1)]
        for fut in as_completed(futures):
            res = fut.result()
            results.append(res)
            print(f"===== [{len(results)}/{count}] account {res['n']} rc={res['rc']} "
                  f"in {res['secs']}s", flush=True)

    ok = sum(1 for r in results if r["rc"] == 0)
    print(f"\nSUMMARY ok={ok}/{count} in {round(time.time() - started)}s", flush=True)
    for r in sorted(results, key=lambda r: r["n"]):
        print(f"  account {r['n']}: rc={r['rc']} ({r['secs']}s)", flush=True)
    return 0 if ok == count else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
