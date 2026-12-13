"""Firefox engine: an unmodified Firefox driven over WebDriver BiDi.

* Talks BiDi directly (no geckodriver, no Marionette, no Juggler build).
* ``navigator.webdriver`` stays ``false``: Firefox only reports automation
  through a shared-data flag, which browser clears from the privileged side
  right after connecting — no page-visible patching.  The result is verified
  before the first page is handed out.
* Firefox's "recommended automation prefs" (popup blocker off, tracking
  protection off, focus test mode...) are *not* applied, so the profile
  behaves like a normal user's.
* Identity is native: ``TZ`` for the timezone, ``intl.accept_languages``
  for languages/header, BiDi emulation for the Intl locale and geolocation,
  real screen geometry/DPR in headless mode, and — for cross-OS requests —
  the UA/platform/WebGL prefs a localized build would expose.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from .engine import IS_POSIX, AsyncBrowser, BrowserProcess, LaunchConfig, ProfileLock, describe_exit
from .errors import BrowserError, ConnectionClosed, IdentityError, NavigationError, ProtocolError, WaitTimeout
from .page import AsyncPage
from .protocol import BiDiConnection, WebSocketTransport
from .resolve import host_os, host_screen, intl_locale

log = logging.getLogger("browser.firefox")

SANDBOX = "browser"

# Cross-OS identity: what a real Firefox on that OS reports.
_OS_IDENTITY = {
    "windows": {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{version}) Gecko/20100101 Firefox/{version}",
        "platform": "Win32",
        "oscpu": "Windows NT 10.0; Win64; x64",
        "webgl": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    "macos": {
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:{version}) Gecko/20100101 Firefox/{version}",
        "platform": "MacIntel",
        "oscpu": "Intel Mac OS X 10.15",
        "webgl": ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"),
    },
    "linux": {
        "ua": "Mozilla/5.0 (X11; Linux x86_64; rv:{version}) Gecko/20100101 Firefox/{version}",
        "platform": "Linux x86_64",
        "oscpu": "Linux x86_64",
        "webgl": ("Mozilla", "Mesa Intel(R) UHD Graphics 630 (CFL GT2)"),
    },
}

_BASE_PREFS: dict[str, Any] = {
    # automation prefs that real users never have (popup blocker off, etc.)
    "remote.prefs.recommended": False,
    # first-run / UI noise
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.page": 0,
    "browser.startup.homepage": "about:blank",
    "browser.startup.homepage_override.mstone": "ignore",
    "startup.homepage_welcome_url": "",
    "startup.homepage_welcome_url.additional": "",
    "browser.aboutwelcome.enabled": False,
    "browser.preonboarding.enabled": False,
    "termsofuse.bypassNotification": True,
    "browser.newtabpage.enabled": False,
    "browser.newtab.preload": False,
    "browser.sessionstore.resume_from_crash": False,
    "browser.tabs.warnOnClose": False,
    "browser.warnOnQuit": False,
    "browser.download.panel.shown": True,
    "browser.download.alwaysOpenPanel": False,
    "browser.download.always_ask_before_handling_new_types": False,
    "browser.download.useDownloadDir": True,
    "browser.download.folderList": 2,
    "signon.rememberSignons": False,
    "browser.translations.enable": False,
    "browser.ml.enable": False,
    # background traffic / CPU nobody looks at (not observable from pages)
    "app.update.disabledForTesting": True,
    "app.update.auto": False,
    "app.normandy.enabled": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "datareporting.usage.uploadEnabled": False,
    "toolkit.telemetry.enabled": False,
    "toolkit.telemetry.unified": False,
    "toolkit.telemetry.archive.enabled": False,
    "browser.discovery.enabled": False,
    "extensions.pocket.enabled": False,
    "extensions.update.enabled": False,
    "extensions.getAddons.cache.enabled": False,
    "browser.search.update": False,
    "browser.safebrowsing.malware.enabled": False,
    "browser.safebrowsing.phishing.enabled": False,
    "browser.safebrowsing.downloads.enabled": False,
    "browser.safebrowsing.blockedURIs.enabled": False,
    "network.captive-portal-service.enabled": False,
    "network.connectivity-service.enabled": False,
    "browser.region.network.url": "",
    "browser.region.update.enabled": False,
    "browser.newtabpage.activity-stream.feeds.telemetry": False,
    "browser.newtabpage.activity-stream.telemetry": False,
    "browser.urlbar.suggest.searches": False,
    "browser.topsites.contile.enabled": False,
    "services.sync.engine.addons": False,
    "browser.pagethumbnails.capturing_disabled": True,
    "media.gmp-manager.updateEnabled": True,
}

_LITE_PREFS: dict[str, Any] = {
    "dom.ipc.processCount": 2,
    "dom.ipc.processCount.webIsolated": 1,
    "fission.autostart": False,
    "dom.ipc.processPrelaunch.enabled": False,
    "browser.sessionhistory.max_total_viewers": 0,
    "browser.cache.memory.capacity": 32768,
    "browser.tabs.unloadOnLowMemory": True,
    "media.memory_cache_max_size": 16384,
}

# BiDi/WebDriver key values for non-printable keys
_BIDI_KEYS: dict[str, str] = {
    "Enter": "\ue007", "Tab": "\ue004", "Backspace": "\ue003", "Delete": "\ue017", "Escape": "\ue00c",
    "ArrowUp": "\ue013", "ArrowDown": "\ue015", "ArrowLeft": "\ue012", "ArrowRight": "\ue014",
    "Home": "\ue011", "End": "\ue010", "PageUp": "\ue00e", "PageDown": "\ue00f",
    "Shift": "\ue008", "Control": "\ue009", "Alt": "\ue00a", "Meta": "\ue03d", " ": " ",
    "Insert": "\ue016", "F1": "\ue031", "F2": "\ue032", "F3": "\ue033", "F4": "\ue034", "F5": "\ue035",
    "F6": "\ue036", "F7": "\ue037", "F8": "\ue038", "F9": "\ue039", "F10": "\ue03a", "F11": "\ue03b", "F12": "\ue03c",
}

_DISABLE_WEBDRIVER_FLAG = (
    "Services.ppmm.sharedData.set('RemoteAgent:IsBrowserAutomationRunning', false);"
    "Services.ppmm.sharedData.flush(); true"
)


def _pref_line(name: str, value: Any) -> str:
    return f"user_pref({json.dumps(name)}, {json.dumps(value)});"


def firefox_prefs(config: LaunchConfig) -> dict[str, Any]:
    identity = config.identity
    prefs = dict(_BASE_PREFS)
    if config.downloads:
        prefs["browser.download.dir"] = str(config.downloads)
    if identity.locale_overridden:
        prefs["intl.accept_languages"] = ",".join(identity.languages)
    if identity.os != host_os():
        version = str(config.binary.version or "162.0").split(".")[0]
        os_identity = _OS_IDENTITY.get(identity.os)
        if os_identity is None:
            raise BrowserError(f"unsupported cross-OS identity {identity.os!r}")
        prefs.update({
            "general.useragent.override": os_identity["ua"].format(version=version),
            "general.platform.override": os_identity["platform"],
            "general.oscpu.override": os_identity["oscpu"],
            "general.appversion.override": f"5.0 ({os_identity['oscpu']})",
            "webgl.force-enabled": True,
            "webgl.disabled": False,
            "webgl.enable-debug-renderer-info": True,
            "webgl.override-unmasked-renderer": os_identity["webgl"][1],
            "webgl.override-unmasked-vendor": os_identity["webgl"][0],
        })
    geo = identity.geo or {}
    if geo.get("lat") is not None and geo.get("lon") is not None:
        payload = json.dumps({"location": {"lat": float(geo["lat"]), "lng": float(geo["lon"])}, "accuracy": 30.0})
        prefs.update({
            "geo.provider.network.url": "data:application/json," + payload,
            "geo.provider.use_corelocation": False,
            "geo.provider.use_geoclue": False,
            "geo.provider.use_gpsd": False,
            "geo.provider.ms-windows-location": False,
        })
    if config.proxy:
        prefs.update(_proxy_prefs(config.proxy))
        prefs.update({
            "media.peerconnection.ice.default_address_only": True,
            "media.peerconnection.ice.no_host": True,
            "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
        })
    if "image" in config.block:
        prefs["permissions.default.image"] = 2
    if "font" in config.block:
        prefs["browser.display.use_document_fonts"] = 0
        prefs["gfx.downloadable_fonts.enabled"] = False
    if "media" in config.block:
        prefs["media.autoplay.default"] = 5
    if "ads" in config.block:
        prefs["browser.contentblocking.category"] = "strict"
        prefs["privacy.trackingprotection.enabled"] = True
        prefs["privacy.trackingprotection.socialtracking.enabled"] = True
    if config.lite:
        prefs.update(_LITE_PREFS)
    if config.headless:
        prefs["layout.css.devPixelsPerPx"] = str(host_screen().dpr)
    return prefs


def _proxy_prefs(proxy: str) -> dict[str, Any]:
    from urllib.parse import urlsplit

    parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    host, port = parts.hostname or "127.0.0.1", parts.port or (1080 if parts.scheme.startswith("socks") else 8080)
    prefs: dict[str, Any] = {"network.proxy.type": 1, "network.proxy.no_proxies_on": "", "network.proxy.allow_hijacking_localhost": False}
    if parts.scheme.startswith("socks"):
        prefs.update({"network.proxy.socks": host, "network.proxy.socks_port": port,
                      "network.proxy.socks_version": 4 if parts.scheme == "socks4" else 5, "network.proxy.socks_remote_dns": True})
    else:
        prefs.update({"network.proxy.http": host, "network.proxy.http_port": port, "network.proxy.ssl": host, "network.proxy.ssl_port": port})
    return prefs


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class FirefoxBrowser(AsyncBrowser):
    engine = "firefox"

    def __init__(self, config: LaunchConfig, process: BrowserProcess, conn: BiDiConnection, lock: Optional[ProfileLock] = None) -> None:
        super().__init__(config, process, lock)
        self.conn = conn
        self._contexts: dict[str, "FirefoxPage"] = {}
        self._waiters: dict[str, asyncio.Future["FirefoxPage"]] = {}
        self._chrome_context: Optional[str] = None

    @classmethod
    async def launch(cls, config: LaunchConfig) -> "FirefoxBrowser":
        started = time.perf_counter()
        profile = config.profile
        profile.mkdir(parents=True, exist_ok=True)
        lock = ProfileLock(profile).acquire()  # before user.js / the BiDi server file are touched
        conn: Optional[BiDiConnection] = None
        process: Optional[BrowserProcess] = None
        log_path = profile / "browser-browser.log"
        try:
            prefs = firefox_prefs(config)  # validates cross-OS before touching the profile
            _write_atomic(profile / "user.js", "\n".join(_pref_line(k, v) for k, v in prefs.items()) + "\n")
            server_file = profile / "WebDriverBiDiServer.json"
            try:
                server_file.unlink()
            except OSError:
                pass
            env = dict(os.environ)
            env.update({"MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1", "MOZ_CRASHREPORTER_DISABLE": "1", "MOZ_CRASHREPORTER_SHUTDOWN": "1"})
            if config.identity.timezone_overridden and IS_POSIX:
                env["TZ"] = config.identity.timezone
            args = [str(config.binary.path), "-no-remote", "-new-instance", "-profile", str(profile), "--remote-debugging-port", "0"]
            if config.headless:
                # Headless Firefox sizes its virtual screen from these (device pixels).
                screen = host_screen()
                env["MOZ_HEADLESS_WIDTH"] = str(round(screen.width * screen.dpr))
                env["MOZ_HEADLESS_HEIGHT"] = str(round(screen.height * screen.dpr))
                args.append("-headless")
            if config.window:
                args += ["-width", str(config.window[0]), "-height", str(config.window[1])]
            args.extend(config.extra_args)
            with open(log_path, "wb") as log:
                popen = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                         start_new_session=IS_POSIX)
            process = BrowserProcess(popen.pid, popen, group=IS_POSIX)
            url = await _wait_server(server_file, process, log_path, config.timeout)
            conn = BiDiConnection(await WebSocketTransport.connect(url))
            conn.start()
            browser = cls(config, process, conn, lock)
            await browser._setup()
        except BaseException as exc:
            if conn is not None:
                await conn.close()
            if process is not None:
                await process.terminate(1.0)
            lock.release()
            if isinstance(exc, ConnectionClosed) and process is not None:
                raise BrowserError(describe_exit(process, log_path)) from None
            raise
        browser.launch_ms = round((time.perf_counter() - started) * 1000)
        return browser

    async def _setup(self) -> None:
        send = self.conn.send
        session = await send("session.new", {"capabilities": {"alwaysMatch": {"acceptInsecureCerts": False, "unhandledPromptBehavior": {"default": "ignore"}}}})
        caps = session.get("capabilities") or {}
        self.version = {"product": f"Firefox/{caps.get('browserVersion', '')}", "browserVersion": caps.get("browserVersion"), "userAgent": caps.get("userAgent")}
        await self._clear_webdriver_flag()
        on = self.conn.on
        on("browsingContext.contextCreated", self._on_created)
        on("browsingContext.contextDestroyed", self._on_destroyed)
        on("browsingContext.domContentLoaded", lambda p: self._lifecycle(p, "DOMContentLoaded"))
        on("browsingContext.load", lambda p: self._lifecycle(p, "load"))
        on("browsingContext.navigationStarted", self._on_navigation_started)
        on("browsingContext.fragmentNavigated", self._on_fragment)
        on("browsingContext.historyUpdated", self._on_fragment)
        on("browsingContext.userPromptOpened", self._on_prompt)
        await send("session.subscribe", {"events": [
            "browsingContext.contextCreated", "browsingContext.contextDestroyed", "browsingContext.domContentLoaded",
            "browsingContext.load", "browsingContext.navigationStarted", "browsingContext.fragmentNavigated",
            "browsingContext.historyUpdated", "browsingContext.userPromptOpened",
        ]})
        await self._apply_emulation()
        tree = await send("browsingContext.getTree", {"maxDepth": 0})
        for info in tree.get("contexts") or []:
            self._adopt(info)
        if not self.pages:
            created = await send("browsingContext.create", {"type": "tab"})
            self._adopt({"context": created["context"], "url": "about:blank"})
        self._active = self.pages[0]
        await self._verify_webdriver_flag(self._active)

    async def _chrome_eval(self, expression: str, *, refresh: bool = False) -> Any:
        """Evaluate in the privileged browser window (needs MOZ_REMOTE_ALLOW_SYSTEM_ACCESS)."""

        if refresh:
            self._chrome_context = None
        if not self._chrome_context:
            tree = await self.conn.send("browsingContext.getTree", {"moz:scope": "chrome", "maxDepth": 0})
            contexts = tree.get("contexts") or []
            if not contexts:
                raise IdentityError("Firefox exposed no privileged context")
            self._chrome_context = contexts[0]["context"]
        result = await self.conn.send("script.evaluate", {"expression": expression, "target": {"context": self._chrome_context}, "awaitPromise": True})
        if result.get("type") == "exception":
            details = result.get("exceptionDetails") or {}
            text = str(details.get("text") or "exception")
            if "no such frame" in text.lower() or "not found" in text.lower():
                self._chrome_context = None
            raise IdentityError(f"privileged evaluation failed: {text}")
        return (result.get("result") or {}).get("value")

    async def _clear_webdriver_flag(self) -> None:
        await self._chrome_eval(_DISABLE_WEBDRIVER_FLAG)

    async def _verify_webdriver_flag(self, page: AsyncPage) -> None:
        value = await page.evaluate("() => navigator.webdriver", world="main")
        if value is not False:
            raise IdentityError(
                f"navigator.webdriver is {value!r} after clearing Firefox's automation flag; refusing to run un-spoofed"
            )

    async def _apply_emulation(self) -> None:
        identity = self.identity
        send = self.conn.send
        scope = {"userContexts": ["default"]}
        app_locale = str(await self._chrome_eval("Services.locale.appLocaleAsBCP47") or "en-US")
        self.version["appLocale"] = app_locale
        # A localized build matching the identity needs nothing; otherwise the
        # BiDi override sets Intl, navigator.languages and Accept-Language together.
        commands: list[tuple[str, dict[str, Any]]] = []
        if identity.locale_overridden or app_locale.split("-")[0].lower() != identity.locale.split("-")[0].lower():
            commands.append(("emulation.setLocaleOverride", {"locale": intl_locale(identity.locale), **scope}))
        if identity.timezone_overridden and not IS_POSIX:
            commands.append(("emulation.setTimezoneOverride", {"timezone": identity.timezone, **scope}))
        failures: list[str] = []
        for method, params in commands:
            try:
                await send(method, params)
            except ProtocolError as exc:
                failures.append(f"{method}: {exc.message}")
        if failures:
            raise IdentityError(
                "Firefox could not apply the locale/timezone override (needs Firefox 128+): " + "; ".join(failures)
            )

    # ---- contexts ---------------------------------------------------------
    def _adopt(self, info: dict[str, Any]) -> Optional["FirefoxPage"]:
        if info.get("parent"):
            return None
        context = info["context"]
        page = self._contexts.get(context)
        if page is None:
            page = FirefoxPage(self, context, info.get("url") or "about:blank")
            self._contexts[context] = page
            self.pages.append(page)
        waiter = self._waiters.pop(context, None)
        if waiter and not waiter.done():
            waiter.set_result(page)
        return page

    def _on_created(self, params: dict[str, Any]) -> None:
        page = self._adopt(params)
        opener = params.get("originalOpener")
        if page is not None and opener and isinstance(self._active, FirefoxPage) and self._active.context == opener:
            self._active = page

    def _on_destroyed(self, params: dict[str, Any]) -> None:
        page = self._contexts.pop(params.get("context") or "", None)
        if page is not None:
            page._closed = True
            page._wake()
            self._forget(page)

    def _lifecycle(self, params: dict[str, Any], name: str) -> None:
        page = self._contexts.get(params.get("context") or "")
        if page is not None:
            page._on_lifecycle(params.get("navigation"), name, params.get("url"))

    def _on_navigation_started(self, params: dict[str, Any]) -> None:
        page = self._contexts.get(params.get("context") or "")
        if page is not None:
            page._on_started(params.get("navigation"), params.get("url"))

    def _on_fragment(self, params: dict[str, Any]) -> None:
        page = self._contexts.get(params.get("context") or "")
        if page is not None and params.get("url"):
            page._url = params["url"]
            page._wake()

    async def _on_prompt(self, params: dict[str, Any]) -> None:
        page = self._contexts.get(params.get("context") or "")
        kind = params.get("type")
        accept = self.config.dialogs != "dismiss" or kind in ("alert", "beforeunload")
        if page is not None:
            page.dialogs.append({"type": kind, "message": params.get("message"), "accepted": accept})
        try:
            await self.conn.send("browsingContext.handleUserPrompt", {"context": params["context"], "accept": accept, "userText": params.get("defaultValue") or ""})
        except ProtocolError:
            pass

    # ---- public -----------------------------------------------------------
    async def new_page(self, url: Optional[str] = None) -> "FirefoxPage":
        created = await self.conn.send("browsingContext.create", {"type": "tab"})
        page = self._contexts.get(created["context"]) or self._adopt({"context": created["context"], "url": "about:blank"})
        assert page is not None
        self._active = page
        if url:
            await page.goto(url)
        return page

    async def cookies(self) -> list[dict[str, Any]]:
        result = await self.conn.send("storage.getCookies", {})
        out = []
        for cookie in result.get("cookies") or []:
            item = dict(cookie)
            value = item.get("value")
            if isinstance(value, dict):
                item["value"] = base64.b64decode(value["value"]).decode("utf-8", "replace") if value.get("type") == "base64" else value.get("value")
            # Normalize to the CDP shape so both engines hand back the same dict.
            if "expiry" in item:
                item["expires"] = float(item.pop("expiry") or -1)
            if "sameSite" in item and item["sameSite"]:
                item["sameSite"] = {"lax": "Lax", "strict": "Strict", "none": "None"}.get(str(item["sameSite"]).lower(), item["sameSite"])
            out.append(item)
        return out

    async def set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        for cookie in cookies:
            item = {k: v for k, v in cookie.items() if k in ("name", "domain", "path", "httpOnly", "secure", "sameSite")}
            item["value"] = {"type": "string", "value": str(cookie.get("value", ""))}
            expires = cookie.get("expires", cookie.get("expiry"))
            try:
                expires = float(expires) if expires is not None else -1
            except (TypeError, ValueError):
                expires = -1
            if expires > 0:  # -1/0 is a session cookie; BiDi has no "expires in 1970"
                item["expiry"] = int(expires)
            if item.get("sameSite"):
                item["sameSite"] = str(item["sameSite"]).lower()
            await self.conn.send("storage.setCookie", {"cookie": item})

    async def clear_cookies(self) -> None:
        await self.conn.send("storage.deleteCookies", {})

    async def _shutdown(self) -> None:
        try:
            await self.conn.send("browser.close", {}, timeout=5)
        except Exception:
            pass
        await self.process.wait(5.0)
        await self.conn.close()


async def _wait_server(server_file: Path, process: BrowserProcess, log_path: Path, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise BrowserError(describe_exit(process, log_path))
        try:
            data = json.loads(server_file.read_text())
            host = data.get("ws_host") or "127.0.0.1"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            return f"ws://{host}:{data['ws_port']}/session"
        except (OSError, ValueError, KeyError):
            await asyncio.sleep(0.03)
    raise BrowserError("Firefox did not start WebDriver BiDi in time")


class FirefoxPage(AsyncPage):
    engine = "firefox"

    def __init__(self, browser: FirefoxBrowser, context: str, url: str) -> None:
        super().__init__(browser)
        self._b = browser
        self._conn = browser.conn
        self.context = context
        self._url = url
        self._navigation: Optional[str] = None
        self._events: dict[Optional[str], set[str]] = {}
        self._waiters: list[asyncio.Future[None]] = []

    async def _send(self, method: str, params: dict[str, Any], timeout: Optional[float] = 60.0) -> dict[str, Any]:
        if self._closed:
            raise BrowserError("page is closed")
        return await self._conn.send(method, params, timeout=timeout)

    def _wake(self) -> None:
        waiters, self._waiters = self._waiters, []
        for future in waiters:
            if not future.done():
                future.set_result(None)

    def _on_started(self, navigation: Optional[str], url: Optional[str]) -> None:
        self._navigation = navigation
        self._events.setdefault(navigation, set())
        self._wake()

    def _on_lifecycle(self, navigation: Optional[str], name: str, url: Optional[str]) -> None:
        if url:
            self._url = url
        self._events.setdefault(navigation, set()).add(name)
        if len(self._events) > 20:
            for key in list(self._events)[:-10]:
                self._events.pop(key, None)
        self._wake()

    async def _wait_event(self, navigation: Optional[str], name: str, deadline: float) -> bool:
        loop = asyncio.get_running_loop()
        while True:
            current = self._navigation if navigation is None else navigation
            if name in self._events.get(current, ()):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            future: asyncio.Future[None] = loop.create_future()
            self._waiters.append(future)
            try:
                await asyncio.wait_for(future, remaining)
            except asyncio.TimeoutError:
                return name in self._events.get(current, ())
            finally:
                if future in self._waiters:
                    self._waiters.remove(future)

    async def _after_navigation(self, navigation: Optional[str], wait_until: str, timeout: float) -> None:
        until = wait_until.lower()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if until == "auto":
            await self._wait_event(navigation, "load", min(deadline, loop.time() + 2.0))
        elif until in ("networkidle", "networkalmostidle"):
            if not await self._wait_event(navigation, "load", deadline):
                raise WaitTimeout(f"load not reached within {timeout}s ({self._url})")
            await asyncio.sleep(0.5)
        elif until in ("domcontentloaded", "load"):
            name = "DOMContentLoaded" if until == "domcontentloaded" else "load"
            if not await self._wait_event(navigation, name, deadline):
                raise WaitTimeout(f"{until} not reached within {timeout}s ({self._url})")

    @property
    def url(self) -> str:
        return self._url

    async def _p_navigate(self, url: str, wait_until: str, timeout: float) -> None:
        until = wait_until.lower()
        wait = {"commit": "none", "domcontentloaded": "interactive", "auto": "interactive"}.get(until, "complete")
        try:
            result = await self._send("browsingContext.navigate", {"context": self.context, "url": url, "wait": wait}, timeout=timeout)
        except ProtocolError as exc:
            if isinstance(exc, ConnectionClosed):
                raise
            if "timeout" in exc.message.lower():
                raise WaitTimeout(f"{url}: {exc.message}") from None
            raise NavigationError(f"{url}: {exc.message}") from None
        self._url = result.get("url") or url
        self._navigation = result.get("navigation") or self._navigation
        await self._after_navigation(self._navigation, until, timeout)

    async def _p_reload(self, wait_until: str, timeout: float) -> None:
        until = wait_until.lower()
        wait = {"commit": "none", "domcontentloaded": "interactive", "auto": "interactive"}.get(until, "complete")
        result = await self._send("browsingContext.reload", {"context": self.context, "wait": wait}, timeout=timeout)
        self._navigation = result.get("navigation") or self._navigation
        await self._after_navigation(self._navigation, until, timeout)

    async def _p_history(self, delta: int, wait_until: str, timeout: float) -> None:
        previous = self._navigation
        try:
            await self._send("browsingContext.traverseHistory", {"context": self.context, "delta": delta}, timeout=timeout)
        except ProtocolError as exc:
            raise NavigationError(f"history: {exc.message}") from None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout, 5.0)
        while self._navigation == previous and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if self._navigation != previous:
            await self._after_navigation(self._navigation, wait_until, timeout)

    async def _p_eval(self, function: str, args: list[Any], *, world: str) -> Any:
        wrapper = f"(json) => Promise.resolve(({function})(...JSON.parse(json))).then((v) => JSON.stringify(v === undefined ? null : v))"
        target: dict[str, Any] = {"context": self.context}
        if world != "main":
            target["sandbox"] = SANDBOX
        params = {
            "functionDeclaration": wrapper,
            "arguments": [{"type": "string", "value": json.dumps(args, ensure_ascii=False)}],
            "target": target,
            "awaitPromise": True,
            "resultOwnership": "none",
        }
        for attempt in range(4):
            try:
                result = await self._send("script.callFunction", params)
            except ProtocolError as exc:
                if not isinstance(exc, ConnectionClosed) and ("no such frame" in exc.message or "realm" in exc.message.lower()) and attempt < 3:
                    await asyncio.sleep(0.05 * (attempt + 1))
                    continue
                raise
            if result.get("type") == "exception":
                details = result.get("exceptionDetails") or {}
                text = details.get("text") or "error"
                if ("dead object" in text or "can't access dead" in text) and attempt < 3:
                    await asyncio.sleep(0.05)
                    continue
                raise BrowserError(f"JavaScript error: {text}")
            value = (result.get("result") or {}).get("value")
            return json.loads(value) if isinstance(value, str) else value
        raise BrowserError("page kept navigating while evaluating")

    async def _actions(self, actions: list[dict[str, Any]]) -> None:
        await self._send("input.performActions", {"context": self.context, "actions": actions})

    async def _p_mouse(self, kind: str, x: float, y: float, *, button: str = "left", clicks: int = 1) -> None:
        index = {"left": 0, "middle": 1, "right": 2}.get(button, 0)
        # BiDi rejects out-of-viewport coordinates, so clamp here too.
        x = max(0.0, min(self._viewport[0] - 1, float(x)))
        y = max(0.0, min(self._viewport[1] - 1, float(y)))
        if kind == "move":
            steps = [{"type": "pointerMove", "x": int(round(x)), "y": int(round(y)), "origin": "viewport", "duration": 0}]
        else:
            steps = [{"type": "pointerDown" if kind == "down" else "pointerUp", "button": index}]
        await self._actions([{"type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"}, "actions": steps}])

    async def _p_wheel(self, x: float, y: float, dx: float, dy: float) -> None:
        await self._actions([{"type": "wheel", "id": "wheel", "actions": [
            {"type": "scroll", "x": int(round(x)), "y": int(round(y)), "deltaX": int(dx), "deltaY": int(dy), "origin": "viewport", "duration": 0}
        ]}])

    async def _p_key(self, kind: str, key: dict[str, Any], modifiers: int) -> None:
        # BiDi key actions carry no modifier bits; `press()` sends the modifier
        # keys themselves as real keyDown/keyUp actions, which is what a user does.
        value: str = _BIDI_KEYS.get(str(key["key"]), str(key["key"]))
        if len(value) != 1:
            value = _BIDI_KEYS.get(str(key["code"]), value)
        if len(value) != 1:
            # WebDriver has no code point for CapsLock/NumLock/PrintScreen/...
            raise ValueError(f"Firefox cannot synthesize the {key['key']!r} key (no WebDriver key code)")
        await self._actions([{"type": "key", "id": "keyboard", "actions": [{"type": "keyDown" if kind == "down" else "keyUp", "value": value}]}])

    async def _p_insert_text(self, text: str) -> None:
        steps = []
        for char in text:
            steps += [{"type": "keyDown", "value": char}, {"type": "keyUp", "value": char}]
        await self._actions([{"type": "key", "id": "keyboard", "actions": steps}])

    async def _p_screenshot(self, full_page: bool, fmt: str, quality: Optional[int]) -> bytes:
        mime = {"jpeg": "image/jpeg", "webp": "image/webp"}.get(fmt, "image/png")
        image: dict[str, Any] = {"type": mime}
        if quality is not None and mime != "image/png":
            image["quality"] = max(0.0, min(1.0, quality / 100.0))
        result = await self._send("browsingContext.captureScreenshot", {"context": self.context, "origin": "document" if full_page else "viewport", "format": image}, timeout=90)
        return base64.b64decode(result["data"])

    async def _p_bring_to_front(self) -> None:
        await self._send("browsingContext.activate", {"context": self.context})

    async def _p_resize_window(self, width: int, height: int) -> None:
        await self._b._chrome_eval(f"Services.wm.getMostRecentWindow('navigator:browser').resizeTo({int(width)}, {int(height)})")

    async def _p_wait_load(self, state: str, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        until = state.lower()
        name = "DOMContentLoaded" if until in ("domcontentloaded", "auto") else "load"
        if not await self._wait_event(None, name, loop.time() + timeout) and until != "auto":
            raise WaitTimeout(f"{state} not reached within {timeout}s ({self._url})")
        if until == "auto":
            await self._wait_event(None, "load", loop.time() + 2.0)

    async def _p_close(self) -> None:
        try:
            await self._conn.send("browsingContext.close", {"context": self.context})
        except ProtocolError:
            pass
        self._b._on_destroyed({"context": self.context})
