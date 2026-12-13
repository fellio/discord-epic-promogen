"""Local end-to-end probe: loopback page, real request headers, JS signals.

No external network is needed.  ``probe_browser`` opens a throw-away tab on
a ``127.0.0.1`` server (a secure context, so client hints are exposed),
records the headers the browser really sent and runs :data:`JS_PROBE` in the
page's main world.
"""

from __future__ import annotations

import argparse
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Optional

from .probes import JS_PROBE, analyze
from .resolve import resolve_engines

HTML = """<!doctype html>
<html>
  <head><meta charset="utf-8"><title>browser probe</title></head>
  <body>
    <h1>browser</h1>
    <button id="btn" onclick="this.dataset.clicks = (+this.dataset.clicks || 0) + 1; window.__trusted = event.isTrusted">Click</button>
    <input id="name" autocomplete="off">
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if self.path == "/":
            setattr(self.server, "captured_headers", {key.lower(): value for key, value in self.headers.items()})
        body = HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    captured_headers: dict[str, str]


@contextmanager
def local_http_server() -> Iterator[tuple[str, _Server]]:
    """Yield ``(url, server)`` for a loopback HTTP server (``127.0.0.1`` is a secure context)."""

    server = _Server(("127.0.0.1", 0), _Handler)
    setattr(server, "captured_headers", {})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", server
    finally:
        server.shutdown()
        server.server_close()


def _header_checks(headers: dict[str, str], engine: str, raw: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, severity: str, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "severity": severity, "detail": detail})

    ua = headers.get("user-agent", "")
    check("header.user_agent", bool(ua) and "Headless" not in ua, "critical", f"user-agent={ua!r}")
    check("header.accept_language", bool(headers.get("accept-language")), "critical", f"accept-language={headers.get('accept-language')!r}")
    if raw:
        check("header.ua_matches_js", ua == raw.get("userAgent"), "critical", "header UA == navigator.userAgent")
        first = (headers.get("accept-language", "").split(",")[0].split(";")[0]).strip()
        langs = raw.get("languages") or []
        check("header.languages_match_js", bool(langs) and first == langs[0], "critical", f"Accept-Language[0]={first!r} navigator.languages[0]={langs[:1]!r}")
    if engine == "chromium":
        check("header.sec_ch_ua", bool(headers.get("sec-ch-ua")) and "Headless" not in headers.get("sec-ch-ua", ""), "critical",
              f"sec-ch-ua={headers.get('sec-ch-ua')!r}")
        check("header.sec_ch_ua_platform", bool(headers.get("sec-ch-ua-platform")), "critical", f"sec-ch-ua-platform={headers.get('sec-ch-ua-platform')!r}")
    else:
        check("header.firefox_ua", "Firefox/" in ua, "critical", "Firefox UA expected")
        check("header.no_client_hints", "sec-ch-ua" not in headers, "warn", "Firefox does not send User-Agent Client Hints")
    return checks


def _recompute(analysis: dict[str, Any]) -> None:
    analysis["failed"] = [item for item in analysis["checks"] if item["severity"] == "critical" and not item["ok"]]
    analysis["ok"] = not analysis["failed"]


async def probe_browser(browser: Any) -> dict[str, Any]:
    """Probe a running :class:`~browser.engine.AsyncBrowser` in a temporary tab."""

    previous = browser._active
    with local_http_server() as (url, server):
        page = await browser.new_page()
        try:
            await page.goto(url, wait_until="load")
            raw = await page.evaluate(JS_PROBE, world="main")
            await page.click("#btn")
            trusted = await page.evaluate("() => window.__trusted === true", world="main")
            isolated_leak = await page.evaluate("() => typeof window.__browser !== 'undefined'", world="main")
        finally:
            await page.close()
            if previous is not None and not previous.closed:
                browser._active = previous
    analysis = analyze(raw, engine=browser.engine, identity=browser.identity)
    analysis["checks"].append({"name": "input.trusted", "ok": bool(trusted), "severity": "critical", "detail": f"click event isTrusted={trusted}"})
    analysis["checks"].append({"name": "isolated_world", "ok": not isolated_leak, "severity": "critical", "detail": "helpers invisible to the page" if not isolated_leak else "browser helpers leaked into the page"})
    headers = dict(getattr(server, "captured_headers", {}))
    analysis["headers"] = headers
    analysis["checks"].extend(_header_checks(headers, browser.engine, raw))
    _recompute(analysis)
    analysis["browser"] = browser.summary()
    return analysis


def print_result(analysis: dict[str, Any]) -> None:
    summary = analysis.get("browser") or {}
    print(f"=== {analysis.get('engine')} {summary.get('version') or ''} ({'headless' if summary.get('headless') else 'headful'}) ===")
    raw = analysis.get("raw") or {}
    print(f"UA:        {raw.get('userAgent')}")
    print(f"platform:  {raw.get('platform')}   languages: {raw.get('languages')}   tz: {raw.get('timezone')}   locale: {raw.get('locale')}")
    webgl = raw.get("webgl") or {}
    print(f"webgl:     {webgl.get('vendor')!r} / {webgl.get('renderer')!r}")
    scr, win = raw.get("screen") or {}, raw.get("window") or {}
    print(f"screen:    {scr.get('width')}x{scr.get('height')} avail {scr.get('availWidth')}x{scr.get('availHeight')} depth {scr.get('colorDepth')}  "
          f"window outer {win.get('outerWidth')}x{win.get('outerHeight')} inner {win.get('innerWidth')}x{win.get('innerHeight')} dpr {win.get('devicePixelRatio')}")
    headers = analysis.get("headers") or {}
    for key in ("user-agent", "accept-language", "sec-ch-ua", "sec-ch-ua-platform"):
        if key in headers:
            print(f"  {key}: {headers[key]}")
    for item in analysis.get("checks", []):
        label = "OK  " if item["ok"] else ("FAIL" if item["severity"] == "critical" else ("WARN" if item["severity"] == "warn" else "INFO"))
        if not item["ok"] or item["severity"] == "critical":
            print(f"  [{label}] {item['name']}: {item['detail']}")
    print(f"Result: {'PASS' if analysis.get('ok') else 'FAIL'}   launch {summary.get('launch_ms')} ms\n")


def run_smoke(engines: list[str], *, headless: bool = True, json_output: bool = False, **launch_kwargs: Any) -> int:
    from .launch import open_browser

    results: list[dict[str, Any]] = []
    profile = launch_kwargs.pop("profile", None) or "temp"
    for engine in engines:
        try:
            with open_browser(engine, headless=headless, profile=profile, **launch_kwargs) as browser:
                results.append(browser.probe())
        except Exception as exc:
            results.append({"ok": False, "engine": engine, "checks": [], "failed": [{"name": "launch", "ok": False, "severity": "critical", "detail": str(exc)}], "error": str(exc)})
    if json_output:
        print(json.dumps({"ok": all(r["ok"] for r in results), "results": results}, ensure_ascii=False, indent=2, default=str))
    else:
        for result in results:
            if result.get("error"):
                print(f"=== {result['engine']} ===\nERROR: {result['error']}\nResult: FAIL\n")
            else:
                print_result(result)
    return 0 if all(r["ok"] for r in results) else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local leak/consistency probe for browser engines")
    parser.add_argument("--engine", choices=["chromium", "firefox", "both"], default="both")
    parser.add_argument("--headful", action="store_true", help="show the browser window")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    return run_smoke(resolve_engines(args.engine), headless=not args.headful, json_output=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
