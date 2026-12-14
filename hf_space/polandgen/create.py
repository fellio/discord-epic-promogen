#!/usr/bin/env python3
"""Create one proxypoland.com trial account and print its proxy as JSON.

    python3 polandgen/create.py

Signup, e-mail verification and trial activation run in a real browser
(Cloudflare Turnstile); the proxy itself is read from the HTTP API.

Output (stdout, one line):
    {"http": ..., "https": ..., "host": ..., "port": ..., "user": ...,
     "password": ..., "socks": ..., "rotation_url": ..., "expires_at": ...,
     "account": ...}
"""
from __future__ import annotations

import argparse
import json
import secrets
import string
import sys
from datetime import datetime, timezone

import api
import browser
import config
import mail


def rand_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def save_state(line: dict, password: str) -> None:
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    name = (line.get("account") or "proxy").split("@")[0]
    path = config.STATE_DIR / f"{name}.json"
    path.write_text(json.dumps({**line, "password_account": password,
                                "created_at": datetime.now(timezone.utc).isoformat()},
                               ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", default="", help="use this address instead of temp-mail")
    parser.add_argument("--password", default="", help="account password (default: random)")
    parser.add_argument("--domain", default="", help="temp-mail domain")
    parser.add_argument("--proxy", default="", help="outbound proxy for the browser")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args(argv)

    cfg = config.CFG
    password = args.password or cfg.get("password") or rand_password()
    mail_tool = mail.from_config()
    if args.email:
        address, mail_token = args.email, ""
    else:
        mailbox = mail_tool.create(args.domain or cfg.get("mail_domain") or None)
        address, mail_token = mailbox["address"], mailbox["token"]
    print(f"mailbox: {address}", file=sys.stderr, flush=True)

    open_browser = browser.load_open_browser()
    launch: dict = {"headless": bool(args.headless or cfg.get("headless")),
                    "profile": "temp", "window": (1280, 900)}
    executable = cfg.get("browser_executable") or ""
    if executable:
        launch["executable"] = executable
    proxy = args.proxy or cfg.get("proxy") or ""
    if proxy:
        launch["proxy"] = proxy

    with open_browser(**launch) as b:
        if not browser.signup(b, address, password, cfg.get("name") or "John"):
            print("ERROR: signup did not reach the verification step", file=sys.stderr)
            return 1
        if not mail_token:
            print("ERROR: the verification code needs a temp-mail mailbox", file=sys.stderr)
            return 1
        code = mail_tool.wait_code(address, mail_token,
                                   timeout=int(cfg.get("mail_timeout", 180)), digits=4)
        print(f"verification code: {code}", file=sys.stderr, flush=True)
        if not browser.submit_code(b, code):
            print("ERROR: code was not accepted / dashboard never appeared", file=sys.stderr)
            return 1
        if not browser.activate_trial(b):
            print("ERROR: the trial did not activate (cooldown or captcha?)", file=sys.stderr)
            return 1
        entries = browser.read_proxies(b)
        session_cookies = browser.cookies(b)

    entry = entries[0] if entries else {}
    line = api.proxy_line(entry, account=address)
    if not line["http"]:
        print("ERROR: no proxy credentials returned by /api/proxies", file=sys.stderr)
        return 1

    api_session = api.PolandAPI()
    api_session.set_cookies(session_cookies)
    save_state(line, password)
    print(json.dumps(line, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
