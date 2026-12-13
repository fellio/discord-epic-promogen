"""Command line interface: ``python -m browser`` / ``browser``.

There are deliberately no ``--spoof`` / ``--user-agent`` flags: identity is
resolved automatically (see ``browser.resolve``).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from .doctor import run_doctor
from .errors import BrowserError
from .resolve import resolve_engines, resolve_identity
from .smoke import print_result, run_smoke

CHECK_SITES = {
    "ips.al": "https://ips.al/ja/env",
    "convertforge": "https://convertforge.io/browser-info-checker/",
    "browseraudit": "https://browseraudit.com/test",
}


def _identity_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--os", choices=["windows", "macos", "linux"], help="identity OS (cross-OS routes to Firefox)")
    parser.add_argument("--locale", help="locale, e.g. ja-JP (default: host / proxy exit)")
    parser.add_argument("--timezone", help="timezone, e.g. Asia/Tokyo (default: host / proxy exit)")
    parser.add_argument("--proxy", help="proxy URL (http://user:pass@host:port, socks5://...); identity follows its exit IP")
    parser.add_argument("--no-geoip", action="store_true", help="do not match locale/timezone to the proxy exit")


def _launch_args(parser: argparse.ArgumentParser, engines: list[str], default: str) -> None:
    parser.add_argument("--engine", choices=engines, default=default)
    parser.add_argument("--headful", action="store_true", help="show the window (default: headless)")
    parser.add_argument("--profile", help="profile dir (default: ./.browser-profiles/<engine>; 'temp' for a throw-away one)")
    parser.add_argument("--block", help="fast | all | comma list of ads,media,font,image")
    parser.add_argument("--lite", action="store_true", help="fewer processes / smaller caches")
    parser.add_argument("--executable", help="explicit browser binary")
    _identity_args(parser)


def _open_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "headless": not getattr(args, "headful", False),
        "profile": getattr(args, "profile", None),
        "block": getattr(args, "block", None),
        "lite": getattr(args, "lite", False),
        "executable": getattr(args, "executable", None),
        "os": getattr(args, "os", None),
        "locale": getattr(args, "locale", None),
        "timezone": getattr(args, "timezone", None),
        "proxy": getattr(args, "proxy", None),
        "geoip": False if getattr(args, "no_geoip", False) else None,
    }


def _cmd_resolve(args: argparse.Namespace) -> int:
    resolved = resolve_identity(args.engine, os=args.os, locale=args.locale, timezone=args.timezone,
                                proxy=args.proxy, geoip=False if args.no_geoip else None)
    print(json.dumps(resolved.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    kwargs = _open_kwargs(args)
    kwargs["profile"] = kwargs["profile"] or "temp"
    # The probe is documented as offline: no exit-IP lookup unless asked for.
    if not args.geoip:
        kwargs["geoip"] = False
    return run_smoke(resolve_engines(args.engine), json_output=args.json, **kwargs)


def _cmd_open(args: argparse.Namespace) -> int:
    from .launch import open_browser

    with open_browser(args.engine, **_open_kwargs(args)) as browser:
        info = browser.goto(args.url, timeout=args.timeout)
        if args.wait:
            browser.wait(args.wait)
        print(json.dumps({"page": info, "browser": browser.summary()}, ensure_ascii=False, indent=2, default=str))
        if args.screenshot:
            browser.screenshot(args.screenshot, full_page=args.full_page)
            print(f"screenshot: {Path(args.screenshot).resolve()}")
        if args.snapshot:
            print(browser.snapshot_text())
        elif args.text:
            print(browser.text()[:20000])
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    """Visit public fingerprint/audit pages and save screenshots + text for review."""

    from .launch import open_browser

    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    sites = {k: v for k, v in CHECK_SITES.items() if not args.sites or k in args.sites}
    summary: list[dict[str, Any]] = []
    failures = 0
    try:
        for engine in resolve_engines(args.engine):
            kwargs = _open_kwargs(args)
            kwargs["profile"] = kwargs["profile"] or "temp"
            try:
                with open_browser(engine, **kwargs) as browser:
                    print_result(browser.probe())
                    for name, url in sites.items():
                        started = time.perf_counter()
                        info: dict[str, Any]
                        try:
                            info = browser.goto(url, wait_until="load", timeout=60)
                        except Exception as exc:
                            info = {"error": str(exc)}
                        browser.wait(args.settle)
                        if name == "browseraudit":
                            info["audit"] = _wait_browseraudit(browser, args.audit_timeout)
                        stem = out / f"{engine}-{name}"
                        try:
                            browser.screenshot(f"{stem}.png", full_page=True)
                            Path(f"{stem}.txt").write_text(browser.text(), encoding="utf-8")
                        except Exception as exc:
                            info["capture_error"] = str(exc)
                        summary.append({"engine": engine, "site": name, "url": url, "info": info,
                                        "seconds": round(time.perf_counter() - started, 1),
                                        "screenshot": f"{stem}.png", "text": f"{stem}.txt"})
                        print(f"[{engine}] {name}: {info.get('status', info.get('error'))} -> {stem}.png")
            except Exception as exc:
                failures += 1
                summary.append({"engine": engine, "error": str(exc)})
                print(f"[{engine}] failed: {exc}", file=sys.stderr)
    finally:
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"saved to {out}")
    return 0 if not failures else 1


def _wait_browseraudit(browser: Any, timeout: float) -> dict[str, Any]:
    """BrowserAudit runs ~400 security tests one by one; wait for the final tally."""

    deadline = time.monotonic() + timeout
    tally: dict[str, Any] = {}
    while True:
        text = browser.text()
        match = re.search(r"Passed\s*(\d+)\s*Warning\s*(\d+)\s*Critical\s*(\d+)\s*Skipped\s*(\d+)", text)
        if match:
            tally = dict(zip(("passed", "warning", "critical", "skipped"), map(int, match.groups())))
        running = "currently running" in text or "being prepared" in text
        if (not running and sum(tally.values() or [0]) > 0) or time.monotonic() >= deadline:
            tally["finished"] = not running
            return tally
        time.sleep(10)


def _process_tree_rss_mb(root_pid: int) -> float:
    try:
        rows = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True, timeout=10).stdout.split("\n")
    except Exception:
        return 0.0
    children: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    for row in rows:
        parts = row.split()
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            pid, ppid, kb = map(int, parts)
            children.setdefault(ppid, []).append(pid)
            rss[pid] = kb
    total, stack = 0, [root_pid]
    while stack:
        pid = stack.pop()
        total += rss.get(pid, 0)
        stack.extend(children.get(pid, []))
    return round(total / 1024, 1)


def _cmd_bench(args: argparse.Namespace) -> int:
    """Launch time, first navigation and RSS of the whole browser process tree."""

    from .launch import open_browser
    from .smoke import local_http_server

    results = []
    with local_http_server() as (url, _server):
        for engine in resolve_engines(args.engine):
            launches, navs, rss = [], [], []
            for _ in range(args.runs):
                kwargs = _open_kwargs(args)
                kwargs["profile"] = kwargs["profile"] or "temp"
                started = time.perf_counter()
                with open_browser(engine, **kwargs) as browser:
                    launches.append((time.perf_counter() - started) * 1000)
                    nav_started = time.perf_counter()
                    browser.goto(args.url or url, wait_until="load")
                    navs.append((time.perf_counter() - nav_started) * 1000)
                    browser.wait(args.settle)
                    rss.append(_process_tree_rss_mb(browser.raw.process.pid))
            results.append({"engine": engine, "launch_ms": round(statistics.median(launches)), "first_load_ms": round(statistics.median(navs)),
                            "rss_mb": round(statistics.median(rss), 1), "runs": args.runs, "url": args.url or "local"})
    print(json.dumps(results, indent=2))
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    """Open the native macOS app (builds it on first use)."""

    import os
    import subprocess

    from . import serve

    root = Path(__file__).resolve().parent.parent
    app = root / "ui" / "macos" / "build" / "Browser.app"
    binary = app / "Contents" / "MacOS" / "Browser"
    if args.build or not binary.exists():
        print("building Browser.app ...", file=sys.stderr)
        subprocess.run(["bash", str(root / "scripts" / "build_ui.sh")], check=True)
    if not binary.exists():
        raise BrowserError("Browser.app is missing; run scripts/build_ui.sh")
    kwargs: dict[str, Any] = {
        "profile": args.profile or "temp",
        "headless": not args.headful,
        "geoip": False if args.no_geoip else None,
        "verify": True,
    }
    with serve.start(engine=args.engine, **kwargs) as api:
        print(f"endpoint: {api.url}", file=sys.stderr)
        env = dict(os.environ)
        env.update({
            "BROWSER_UI_URL": api.url,
            "BROWSER_UI_TOKEN": api.token,
            "BROWSER_PYTHON": sys.executable,
            "BROWSER_PROJECT": str(root),
        })
        subprocess.run([str(binary)], env=env)
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from . import serve

    return serve.main([
        "--engine", args.engine,
        "--profile", args.profile or "temp",
        *(["--headful"] if args.headful else []),
        *(["--no-geoip"] if args.no_geoip else []),
    ])


def _cmd_install(args: argparse.Namespace) -> int:
    from .browsers import install_chromium, install_firefox

    binary = install_firefox(lang=args.lang, force=args.force) if args.engine == "firefox" else install_chromium()
    print(f"{binary.engine}: {binary.path} ({binary.version})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="browser", description="Lightweight stealth browser for AI agents (Chromium + Firefox, no Playwright)")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="check the environment")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=lambda a: run_doctor(json_output=a.json))

    resolve = sub.add_parser("resolve", help="show the identity that would be used (no launch)")
    resolve.add_argument("--engine", choices=["auto", "chromium", "firefox"], default="auto")
    _identity_args(resolve)
    resolve.set_defaults(func=_cmd_resolve)

    probe = sub.add_parser("probe", aliases=["smoke"], help="local leak/consistency probe (no external network)")
    _launch_args(probe, ["auto", "chromium", "firefox", "both"], "both")
    probe.add_argument("--json", action="store_true")
    probe.add_argument("--geoip", action="store_true", help="also match the identity to the exit IP (network)")
    probe.set_defaults(func=_cmd_probe)

    open_parser = sub.add_parser("open", help="open a URL; print info, text or an agent snapshot")
    open_parser.add_argument("url")
    _launch_args(open_parser, ["auto", "chromium", "firefox"], "auto")
    open_parser.add_argument("--screenshot", help="write a screenshot")
    open_parser.add_argument("--full-page", action="store_true")
    open_parser.add_argument("--text", action="store_true", help="print page text")
    open_parser.add_argument("--snapshot", action="store_true", help="print the agent snapshot (refs)")
    open_parser.add_argument("--wait", type=float, default=0.0, help="seconds to wait after load")
    open_parser.add_argument("--timeout", type=float, default=30.0)
    open_parser.set_defaults(func=_cmd_open)

    check = sub.add_parser("check", help="visit public fingerprint/audit sites and save screenshots + text")
    _launch_args(check, ["auto", "chromium", "firefox", "both"], "both")
    check.add_argument("--sites", nargs="*", choices=sorted(CHECK_SITES), help="subset of sites")
    check.add_argument("--out", default="check-results")
    check.add_argument("--settle", type=float, default=8.0, help="seconds to let the page finish its tests")
    check.add_argument("--audit-timeout", type=float, default=900.0, help="max seconds to wait for BrowserAudit's full suite")
    check.set_defaults(func=_cmd_check)

    bench = sub.add_parser("bench", help="launch time / first load / RSS of the process tree")
    _launch_args(bench, ["auto", "chromium", "firefox", "both"], "both")
    bench.add_argument("--runs", type=int, default=3, choices=range(1, 21), metavar="N")
    bench.add_argument("--url", help="page to load (default: local test page)")
    bench.add_argument("--settle", type=float, default=1.0)
    bench.set_defaults(func=_cmd_bench)

    ui = sub.add_parser("ui", help="open the native macOS app (macOS 14+)")
    ui.add_argument("--engine", choices=["auto", "chromium", "firefox"], default="auto")
    ui.add_argument("--headful", action="store_true", help="show the browser window instead of streaming headless")
    ui.add_argument("--profile", help="profile dir (default: temp)")
    ui.add_argument("--no-geoip", action="store_true")
    ui.add_argument("--build", action="store_true", help="rebuild Browser.app before opening")
    ui.set_defaults(func=_cmd_ui)

    serve_parser = sub.add_parser("serve", help="loopback control server (used by the UI)")
    serve_parser.add_argument("--engine", choices=["auto", "chromium", "firefox"], default="auto")
    serve_parser.add_argument("--headful", action="store_true")
    serve_parser.add_argument("--profile")
    serve_parser.add_argument("--no-geoip", action="store_true")
    serve_parser.set_defaults(func=_cmd_serve)

    install = sub.add_parser("install", help="download a browser into the browser cache")
    install.add_argument("engine", choices=["chromium", "firefox"])
    install.add_argument("--lang", help="Firefox build language (default: host)")
    install.add_argument("--force", action="store_true")
    install.set_defaults(func=_cmd_install)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (BrowserError, ValueError) as exc:
        print(f"browser: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
