"""Local control server for the macOS app (and anything else that speaks HTTP).

Loopback only, one random port, one bearer token; no CORS headers, and the
``Host`` header must be a loopback name, so a web page cannot reach it
(DNS-rebinding protection).

    with start(engine="chromium", token="…") as api:
        GET  /state      -> browser summary + page info + identity + viewport
        POST /navigate   {"url": "https://…"}
        POST /click      {"ref": "e12"} | {"selector": "#x"} | {"x": 1, "y": 2}
        POST /type       {"text": "…"}
        POST /key        {"key": "Enter"}
        POST /scroll     {"dy": 600}
        POST /viewport   {"width": 1016, "height": 734} (resizes the browser window)
        POST /launch     {"engine": "firefox", "headless": true, …}
        POST /close      -> stops the browser; the server keeps running
        GET  /snapshot   -> agent snapshot (refs)
        GET  /frame      -> JPEG screenshot of the viewport
        POST /probe      -> local leak/consistency probe
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Optional
from urllib.parse import parse_qs, urlsplit

from .errors import BrowserError

log = logging.getLogger("browser.serve")

MAX_BODY = 8 << 20


class _Handler(BaseHTTPRequestHandler):
    server_version = "browser"
    sys_version = ""

    def log_message(self, *args: Any) -> None:  # keep the console clean
        pass

    # ---- helpers ----------------------------------------------------------
    @property
    def app(self) -> "UIServer":
        return self.server.app  # type: ignore[attr-defined]

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _authorized(self) -> bool:
        token = self.headers.get("X-Browser-Token") or ""
        return secrets.compare_digest(token, self.app.token)

    def _send(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        if not length:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _guard(self) -> bool:
        if not self._host_ok():
            self._json(403, {"error": "host not allowed"})
            return False
        if not self._authorized():
            self._json(401, {"error": "bad token"})
            return False
        return True

    # ---- routes -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._guard():
            return
        url = urlsplit(self.path)
        try:
            if url.path == "/state":
                self._json(200, self.app.state())
            elif url.path == "/snapshot":
                query = parse_qs(url.query)
                max_text = int(query.get("max_text", ["4000"])[0])
                self._json(200, self.app.call(lambda b: b.page.snapshot(max_text=max_text)))
            elif url.path == "/text":
                self._json(200, {"text": self.app.call(lambda b: b.page.text())})
            elif url.path == "/frame":
                quality = int(parse_qs(url.query).get("quality", ["60"])[0])
                self._send(200, self.app.frame(quality), "image/jpeg")
            else:
                self._json(404, {"error": "not found"})
        except BrowserError as exc:
            self._json(409, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - the UI shows the message
            log.warning("GET %s failed: %s", url.path, exc)
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._guard():
            return
        path = urlsplit(self.path).path
        try:
            body = self._body()
            result = self.app.dispatch(path, body)
            self._json(200, result if result is not None else {"ok": True})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except BrowserError as exc:
            self._json(409, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log.warning("POST %s failed: %s", path, exc)
            self._json(500, {"error": str(exc)})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class UIServer:
    """Owns one sync :class:`~browser.launch.Browser` and exposes it over HTTP."""

    def __init__(self, token: str, launch_kwargs: dict[str, Any], *, autolaunch: bool = True) -> None:
        self.token = token
        self.launch_kwargs = launch_kwargs
        self.autolaunch = autolaunch
        self._lock = threading.RLock()
        self._browser: Any = None
        self._httpd: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self.port = 0

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> "UIServer":
        from .launch import open_browser

        if self.autolaunch:
            with self._lock:
                self._browser = open_browser(self.launch_kwargs.pop("engine", "auto"), **self.launch_kwargs)
        self._httpd = _Server(("127.0.0.1", 0), _Handler)
        self._httpd.app = self  # type: ignore[attr-defined]
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="browser-serve", daemon=True)
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self.stop_browser()

    def stop_browser(self) -> None:
        with self._lock:
            if self._browser is not None:
                try:
                    self._browser.close()
                finally:
                    self._browser = None

    # ---- operations -------------------------------------------------------
    def call(self, fn: Any) -> Any:
        with self._lock:
            if self._browser is None:
                raise BrowserError("browser is not running")
            return fn(self._browser)

    def frame(self, quality: int = 60) -> bytes:
        return self.call(lambda b: b.page.screenshot(format="jpeg", quality=max(10, min(90, quality))))

    def state(self) -> dict[str, Any]:
        with self._lock:
            browser = self._browser
            if browser is None:
                return {"running": False}
            summary = browser.summary()
            pages = []
            for index, page in enumerate(browser.pages):
                try:
                    info = page.info()
                except Exception:
                    info = {"url": page.url, "title": ""}
                pages.append({"index": index, "url": info.get("url") or page.url, "title": info.get("title") or "", "active": page.raw is browser.page.raw})
            try:
                width, height = browser.page.evaluate("() => [innerWidth, innerHeight]")
                viewport: Optional[dict[str, int]] = {"width": int(width), "height": int(height)}
            except Exception:
                viewport = None
            return {"running": True, "browser": summary, "pages": pages, "probe": browser.raw.probe_result, "viewport": viewport}

    def _relaunch(self, body: dict[str, Any]) -> dict[str, Any]:
        from .launch import open_browser

        kwargs = dict(self.launch_kwargs)
        for key in ("headless", "proxy", "block", "lite", "locale", "timezone", "os", "humanize"):
            if key in body:
                kwargs[key] = body[key]
        engine = body.get("engine") or kwargs.pop("engine", "auto")
        with self._lock:
            if self._browser is not None:
                try:
                    self._browser.close()
                finally:
                    self._browser = None
            self._browser = open_browser(engine, **kwargs)
        return self.state()

    def dispatch(self, path: str, body: dict[str, Any]) -> Any:
        if path == "/navigate":
            url = str(body.get("url") or "").strip()
            if not url:
                raise ValueError("url is required")
            return self.call(lambda b: {"ok": True, "page": b.goto(url, timeout=float(body.get("timeout", 45)))})
        if path == "/back":
            return self.call(lambda b: b.back())
        if path == "/forward":
            return self.call(lambda b: b.forward())
        if path == "/reload":
            return self.call(lambda b: b.reload())
        if path == "/click":
            target = body.get("ref") or body.get("selector")
            if target:
                return self.call(lambda b: {"ok": True, "point": b.click(str(target))})
            if body.get("x") is None or body.get("y") is None:
                raise ValueError("click needs ref, selector or x/y")
            return self.call(lambda b: {"ok": True, "point": b.click(x=float(body["x"]), y=float(body["y"]))})
        if path == "/type":
            text = str(body.get("text") or "")
            return self.call(lambda b: (b.type(text), {"ok": True})[1])
        if path == "/key":
            key = str(body.get("key") or "")
            if not key:
                raise ValueError("key is required")
            return self.call(lambda b: (b.press(key), {"ok": True})[1])
        if path == "/scroll":
            return self.call(lambda b: b.scroll(float(body.get("dy", 0)), float(body.get("dx", 0))))
        if path == "/viewport":
            width, height = int(body.get("width") or 0), int(body.get("height") or 0)
            return self.call(lambda b: b.page.set_viewport_size(width, height))
        if path == "/evaluate":
            script = str(body.get("script") or "")
            if not script:
                raise ValueError("script is required")
            return {"value": self.call(lambda b: b.evaluate(script, world=str(body.get("world", "isolated"))))}
        if path == "/probe":
            return self.call(lambda b: b.probe())
        if path == "/snapshot":
            return self.call(lambda b: b.page.snapshot(max_text=int(body.get("max_text", 4000))))
        if path == "/tabs":
            return self._tabs(body)
        if path == "/launch":
            return self._relaunch(body)
        if path == "/close":
            self.stop_browser()
            return {"ok": True}
        raise ValueError(f"unknown endpoint {path!r}")

    def _tabs(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "")
        with self._lock:
            browser = self._browser
            if browser is None:
                raise BrowserError("browser is not running")
            if action == "new":
                browser.new_page(body.get("url") or None)
            elif action == "close":
                index = int(body.get("index", len(browser.pages) - 1))
                if 0 <= index < len(browser.pages):
                    browser.pages[index].close()
                if browser.pages:
                    browser.page.bring_to_front()
            elif action == "activate":
                index = int(body.get("index", 0))
                if not 0 <= index < len(browser.pages):
                    raise ValueError("no such tab")
                # Bring it to the front too: background tabs are rendered off-screen.
                browser.pages[index].bring_to_front()
            else:
                raise ValueError("action must be new, close or activate")
            return self.state()


@contextmanager
def start(token: Optional[str] = None, *, autolaunch: bool = True, **launch_kwargs: Any) -> Iterator[UIServer]:
    """Start a UI server (browser included unless ``autolaunch=False``) and stop both on exit."""

    server = UIServer(token or secrets.token_urlsafe(24), launch_kwargs, autolaunch=autolaunch).start()
    try:
        yield server
    finally:
        server.close()


def main(argv: Optional[list[str]] = None) -> int:
    """``python -m browser.serve``: print the endpoint on stdout, run until killed."""

    parser = argparse.ArgumentParser(description="Loopback control server for the browser UI")
    parser.add_argument("--engine", default="auto")
    parser.add_argument("--headful", action="store_true")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--no-geoip", action="store_true")
    args = parser.parse_args(argv)
    kwargs: dict[str, Any] = {"profile": args.profile or "temp", "headless": not args.headful, "geoip": False if args.no_geoip else None}
    try:
        with start(token=args.token, engine=args.engine, **kwargs) as api:
            print(json.dumps({"url": api.url, "token": api.token, "pid": os.getpid()}), flush=True)
            threading.Event().wait()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
