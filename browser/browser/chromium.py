"""Chromium engine: an unmodified Chrome driven over browser's private CDP pipe.

What makes it quiet (the good parts of patched drivers, without patching):

* ``--remote-debugging-pipe``: no TCP port to discover from page JS.
* ``Runtime.enable`` is never sent, so the classic console/``Error.stack``
  CDP probes have nothing to observe.  Scripts run in an isolated world.
* ``navigator.webdriver`` is off via ``AutomationControlled``.
* Every target (popups, cross-site iframes, workers) is auto-attached
  *paused* and only resumed after the identity is applied, so no frame or
  worker ever sees the un-spoofed values.  If applying it fails, the target
  is never resumed un-spoofed: the page is failed loudly instead.
* Identity is applied natively, never by patching JS prototypes:
  ``TZ`` (timezone, also inside workers), ``--accept-lang`` (header +
  ``navigator.languages``), CDP locale/geolocation overrides, and in
  headless mode the real headful UA + full client-hint metadata plus the
  host's real screen geometry (``--screen-info``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .browsers import cache_dir
from .engine import IS_MAC, IS_POSIX, AsyncBrowser, BrowserProcess, LaunchConfig, ProfileLock, describe_exit
from .errors import BrowserError, ConnectionClosed, IdentityError, NavigationError, ProtocolError, WaitTimeout
from .page import AsyncPage
from .protocol import CDPConnection, PipeTransport, WebSocketTransport
from .resolve import host_screen, intl_locale

log = logging.getLogger("browser.chromium")

WORLD_NAME = "browser"

# Background services an agent never needs.  None of them is observable from
# a web page (unlike --disable-extensions/--disable-component-update, which
# change chrome.* / Widevine and are therefore NOT used).
_DISABLED_FEATURES = (
    "Translate",
    "OptimizationHints",
    "OptimizationGuideModelDownloading",
    "OptimizationHintsFetching",
    "OptimizationTargetPrediction",
    "MediaRouter",
    "DialMediaRouteProvider",
    "GlobalMediaControls",
    "InterestFeedContentSuggestions",
    "AutofillServerCommunication",
    "CertificateTransparencyComponentUpdater",
    "LensOverlay",
    "HistoryEmbeddings",
    "PrivacySandboxSettings4",
)
# lite=True: fewer processes and caches.  Trades some isolation/back-nav speed for RAM.
_LITE_DISABLED_FEATURES = (
    "IsolateOrigins",
    "site-per-process",
    "BackForwardCache",
    "SpareRendererForSitePerProcess",
    "Prerender2",
)
_LITE_ARGS = ("--process-per-site", "--disable-site-isolation-trials", "--renderer-process-limit=4")

AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com", "google-analytics.com",
    "googletagmanager.com", "googletagservices.com", "adservice.google.com", "amazon-adsystem.com",
    "adnxs.com", "criteo.com", "criteo.net", "taboola.com", "outbrain.com", "scorecardresearch.com",
    "hotjar.com", "facebook.net", "connect.facebook.net", "ads-twitter.com", "analytics.twitter.com",
    "bat.bing.com", "clarity.ms", "quantserve.com", "pubmatic.com", "rubiconproject.com", "openx.net",
    "moatads.com", "adsrvr.org", "yieldmo.com", "smartadserver.com", "casalemedia.com", "teads.tv",
    "doubleverify.com", "adsafeprotected.com", "branch.io", "mixpanel.com", "segment.io", "fullstory.com",
)
_FETCH_TYPES = {"media": "Media", "font": "Font", "stylesheet": "Stylesheet", "image": "Image"}

_JS_HIGH_ENTROPY = r"""navigator.userAgentData.getHighEntropyValues(
  ["architecture","bitness","brands","formFactors","fullVersionList","mobile","model","platform","platformVersion","wow64"]
).then((v) => ({brands: v.brands, fullVersionList: v.fullVersionList, platform: v.platform,
  platformVersion: v.platformVersion, architecture: v.architecture, model: v.model, mobile: v.mobile,
  bitness: v.bitness, wow64: v.wow64, formFactors: v.formFactors}))"""


def chromium_args(config: LaunchConfig, *, pipe: bool = True) -> list[str]:
    identity = config.identity
    disabled: list[str] = list(_DISABLED_FEATURES)
    args = [
        "--remote-debugging-pipe" if pipe else "--remote-debugging-port=0",
        f"--user-data-dir={config.profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--password-store=basic",
        "--hide-crash-restore-bubble",
        "--disable-search-engine-choice-screen",
        "--no-service-autorun",
        "--disable-sync",
        "--metrics-recording-only",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-hang-monitor",
        "--disable-prompt-on-repost",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--mute-audio",
    ]
    if IS_MAC:
        args.append("--use-mock-keychain")
    if os.name == "posix" and not IS_MAC:
        args.append("--disable-dev-shm-usage")
    if identity.locale_overridden:
        args.append("--accept-lang=" + ",".join(identity.languages))
        if not IS_MAC:
            args.append("--lang=" + intl_locale(identity.locale))
    if config.proxy:
        args.append(f"--proxy-server={config.proxy}")
        args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    if "image" in config.block:
        args.append("--blink-settings=imagesEnabled=false")
    if config.lite:
        args.extend(_LITE_ARGS)
        disabled.extend(_LITE_DISABLED_FEATURES)
    if config.headless:
        screen = host_screen()
        top, right, bottom, left = screen.avail_insets
        dpr = screen.dpr

        def px(value: int) -> int:
            return int(round(value * dpr))

        args += [
            "--headless",
            "--screen-info={0,0 %dx%d devicePixelRatio=%s colorDepth=%d workAreaTop=%d workAreaRight=%d workAreaBottom=%d workAreaLeft=%d isInternal=true}"
            % (px(screen.width), px(screen.height), _num(dpr), screen.color_depth, px(top), px(right), px(bottom), px(left)),
        ]
        width, height = config.window or (screen.avail_width, screen.avail_height)
        args += [f"--window-size={width},{height}", f"--window-position={screen.avail_left},{screen.avail_top}"]
    elif config.window:
        args.append(f"--window-size={config.window[0]},{config.window[1]}")
    args.append("--disable-features=" + ",".join(disabled))
    args.extend(config.extra_args)
    args.append("about:blank")
    return args


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _check_profile_lock(profile: Path) -> None:
    lock = profile / "SingletonLock"
    try:
        target = os.readlink(lock)
    except OSError:
        return
    host, _, pid = target.rpartition("-")
    alive = False
    if pid.isdigit():
        try:
            os.kill(int(pid), 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
    if alive and host == socket.gethostname():
        raise BrowserError(f"profile {profile} is already open in another browser (pid {pid}); close it or pass another profile")
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (profile / name).unlink()
        except OSError:
            pass


def _spawn_pipe(executable: str, args: list[str], env: dict[str, str], log_path: Optional[Path]) -> tuple[BrowserProcess, int, int]:
    import fcntl

    cmd_r, cmd_w = os.pipe()  # browser reads commands on fd 3
    res_r, res_w = os.pipe()  # browser writes replies on fd 4
    # Keep the child ends above fd 4 so dup2 onto 3/4 is never a no-op.
    child_r = fcntl.fcntl(cmd_r, fcntl.F_DUPFD_CLOEXEC, 10)
    child_w = fcntl.fcntl(res_w, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(cmd_r)
    os.close(res_w)
    devnull = os.open(os.devnull, os.O_RDWR)
    out = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600) if log_path else devnull
    actions = [
        (os.POSIX_SPAWN_DUP2, devnull, 0),
        (os.POSIX_SPAWN_DUP2, out, 1),
        (os.POSIX_SPAWN_DUP2, out, 2),
        (os.POSIX_SPAWN_DUP2, child_r, 3),
        (os.POSIX_SPAWN_DUP2, child_w, 4),
    ]
    try:
        pid = os.posix_spawn(executable, [executable, *args], env, file_actions=actions, setpgroup=0)
    finally:
        for fd in {child_r, child_w, devnull, out}:
            os.close(fd)
    return BrowserProcess(pid, group=True), res_r, cmd_w


def _read_devtools_port(profile: Path) -> Optional[tuple[int, str]]:
    try:
        lines = (profile / "DevToolsActivePort").read_text().splitlines()
    except OSError:
        return None
    if len(lines) < 2 or not lines[0].strip().isdigit():
        return None
    return int(lines[0].strip()), lines[1].strip()


async def _spawn_ws(
    executable: str, args: list[str], env: dict[str, str], profile: Path, log_path: Optional[Path], timeout: float
) -> tuple[BrowserProcess, WebSocketTransport]:
    try:
        (profile / "DevToolsActivePort").unlink()
    except OSError:
        pass
    log = open(log_path, "wb") if log_path else subprocess.DEVNULL
    try:
        popen = subprocess.Popen([executable, *args], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=IS_POSIX)
    finally:
        if log_path:
            log.close()  # type: ignore[union-attr]
    proc = BrowserProcess(popen.pid, popen, group=IS_POSIX)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise BrowserError(describe_exit(proc, log_path))
        endpoint = _read_devtools_port(profile)
        if endpoint is not None:
            port, path = endpoint
            try:
                return proc, await WebSocketTransport.connect(f"ws://127.0.0.1:{port}{path}")
            except (OSError, ConnectionError, asyncio.TimeoutError):
                await asyncio.sleep(0.05)
                continue
        await asyncio.sleep(0.05)
    await proc.terminate(1.0)
    raise BrowserError("Chromium did not open its DevTools endpoint in time")


class ChromiumBrowser(AsyncBrowser):
    engine = "chromium"

    def __init__(self, config: LaunchConfig, process: BrowserProcess, conn: CDPConnection, lock: Optional[ProfileLock] = None) -> None:
        super().__init__(config, process, lock)
        self.conn = conn
        self._targets: dict[str, "ChromiumPage"] = {}
        self._page_waiters: dict[str, asyncio.Future["ChromiumPage"]] = {}
        self._first_page: asyncio.Future["ChromiumPage"] = asyncio.get_running_loop().create_future()
        self._frame_emulation: list[tuple[str, dict[str, Any]]] = []
        self._worker_emulation: list[tuple[str, dict[str, Any]]] = []
        self._fetch_patterns: list[dict[str, Any]] = []

    # ---- launch -----------------------------------------------------------
    @classmethod
    async def launch(cls, config: LaunchConfig) -> "ChromiumBrowser":
        started = time.perf_counter()
        config.profile.mkdir(parents=True, exist_ok=True)
        lock = ProfileLock(config.profile).acquire()  # before any file in the profile is touched
        env = dict(os.environ)
        if config.identity.timezone_overridden and IS_POSIX:
            env["TZ"] = config.identity.timezone  # native, also covers workers
        log_path = config.profile / "browser-browser.log"
        executable = str(config.binary.path)
        conn: Optional[CDPConnection] = None
        process: Optional[BrowserProcess] = None
        try:
            _check_profile_lock(config.profile)
            if IS_POSIX:
                process, read_fd, write_fd = _spawn_pipe(executable, chromium_args(config), env, log_path)
                transport: Any = await PipeTransport(read_fd, write_fd).start()
            else:
                process, transport = await _spawn_ws(executable, chromium_args(config, pipe=False), env, config.profile, log_path, config.timeout)
            conn = CDPConnection(transport)
            conn.start()
            browser = cls(config, process, conn, lock)
            browser.version = await conn.send("Browser.getVersion", timeout=config.timeout)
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
        identity = self.identity
        ua_override = None
        if "HeadlessChrome" in self.version.get("userAgent", ""):
            ua_override = await self._headful_user_agent()
        if ua_override:
            self._frame_emulation.append(("Emulation.setUserAgentOverride", ua_override))
            self._worker_emulation.append(("Network.setUserAgentOverride", ua_override))
        if identity.locale_overridden:
            self._frame_emulation.append(("Emulation.setLocaleOverride", {"locale": intl_locale(identity.locale)}))
        if identity.timezone_overridden and not IS_POSIX:
            self._frame_emulation.append(("Emulation.setTimezoneOverride", {"timezoneId": identity.timezone}))
        geo = identity.geo or {}
        if geo.get("lat") is not None and geo.get("lon") is not None:
            self._frame_emulation.append(
                ("Emulation.setGeolocationOverride", {"latitude": float(geo["lat"]), "longitude": float(geo["lon"]), "accuracy": 30.0})
            )
        block = self.config.block
        self._fetch_patterns = [{"resourceType": _FETCH_TYPES[t], "requestStage": "Request"} for t in ("media", "font", "stylesheet") if t in block]
        if "ads" in block:
            for host in AD_HOSTS:
                self._fetch_patterns += [{"urlPattern": f"*://*.{host}/*"}, {"urlPattern": f"*://{host}/*"}]

        on = self.conn.on
        on("Target.attachedToTarget", self._on_attached)
        on("Target.detachedFromTarget", self._on_detached)
        on("Target.targetDestroyed", self._on_destroyed)
        downloads = self.config.downloads
        await asyncio.gather(
            self.conn.send("Target.setDiscoverTargets", {"discover": True}),
            *(
                [self.conn.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(downloads), "eventsEnabled": True})]
                if downloads
                else []
            ),
        )
        await self.conn.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True})
        try:
            page = await asyncio.wait_for(asyncio.shield(self._first_page), self.config.timeout)
        except asyncio.TimeoutError:
            raise BrowserError("Chromium opened no page target in time") from None
        self._active = page

    async def _headful_user_agent(self) -> dict[str, Any]:
        """Headless only changes the UA *string*; rebuild it with the real client-hint metadata."""

        product = self.version.get("product", "")
        key = f"{self.config.binary.path}|{product}"
        store = cache_dir() / "ua-metadata.json"
        try:
            cached = json.loads(store.read_text())
        except (OSError, ValueError):
            cached = {}
        metadata = cached.get(key) if isinstance(cached, dict) else None
        if not metadata:
            metadata = await self._capture_metadata()
            if metadata:
                cached = cached if isinstance(cached, dict) else {}
                cached[key] = metadata
                _write_cache(store, cached)
        override: dict[str, Any] = {"userAgent": self.version["userAgent"].replace("HeadlessChrome/", "Chrome/")}
        if metadata:
            metadata = dict(metadata)
            metadata["fullVersion"] = product.split("/")[-1]
            override["userAgentMetadata"] = metadata
        return override

    async def _capture_metadata(self) -> Optional[dict[str, Any]]:
        conn = self.conn
        target_id = (await conn.send("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]
        loaded: Optional[asyncio.Future[Any]] = None
        try:
            sid = (await conn.send("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
            await conn.send("Page.enable", session=sid)
            loaded = asyncio.ensure_future(conn.wait_for("Page.loadEventFired", session=sid, timeout=10))
            await conn.send("Page.navigate", {"url": "chrome://version/"}, session=sid)
            await loaded
            res = await conn.send("Runtime.evaluate", {"expression": _JS_HIGH_ENTROPY, "awaitPromise": True, "returnByValue": True}, session=sid)
            return res.get("result", {}).get("value")
        except Exception:
            return None
        finally:
            if loaded is not None and not loaded.done():
                loaded.cancel()
            try:
                await conn.send("Target.closeTarget", {"targetId": target_id})
            except Exception:
                pass

    # ---- targets ----------------------------------------------------------
    async def _on_attached(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo") or {}
        sid = params["sessionId"]
        if info.get("type") == "page":
            page = ChromiumPage(self, info["targetId"], sid, info.get("url") or "about:blank")
            self._targets[info["targetId"]] = page
            self.pages.append(page)
            try:
                await page._init(params.get("waitingForDebugger", False))
            except Exception as exc:
                self._fail_target(info["targetId"], page, exc)
                return
            opener = info.get("openerId")
            if opener and self._active is not None and getattr(self._active, "target_id", None) == opener:
                self._active = page  # follow the tab a click opened, like a person would
            waiter = self._page_waiters.pop(info["targetId"], None)
            if waiter and not waiter.done():
                waiter.set_result(page)
            if not self._first_page.done():
                self._first_page.set_result(page)
            return
        await self._init_child(params)

    def _fail_target(self, target_id: str, page: Optional["ChromiumPage"], exc: BaseException) -> None:
        message = f"identity could not be applied to {target_id}: {exc}"
        log.warning(message)
        self.note_identity_error(message)
        if page is not None:
            page._closed = True
            page._wake()
            self._targets.pop(target_id, None)
            self._forget(page)
        waiter = self._page_waiters.pop(target_id, None)
        if waiter and not waiter.done():
            waiter.set_exception(IdentityError(message) if isinstance(exc, Exception) else exc)
        if not self._first_page.done():
            self._first_page.set_exception(IdentityError(message))
            self._first_page.exception()  # mark retrieved

    async def _init_child(self, params: dict[str, Any]) -> None:
        """Paused iframe/worker target: apply identity first, then let it run."""

        info = params.get("targetInfo") or {}
        sid = params["sessionId"]
        kind = info.get("type")
        send = self.conn.send
        commands: list[tuple[str, dict[str, Any], bool]] = []
        if kind == "iframe":
            self.watch_children(sid)
            commands += [(m, p, True) for m, p in self._frame_emulation]
            commands.append(("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, True))
            if self._fetch_patterns:
                self.watch_fetch(sid)
                commands.append(("Fetch.enable", {"patterns": self._fetch_patterns}, True))
        elif kind in ("worker", "shared_worker", "service_worker"):
            commands += [(m, p, True) for m, p in self._worker_emulation]
        failures: list[str] = []
        for method, params_, essential in commands:
            try:
                await send(method, params_, session=sid)
            except ConnectionClosed:
                return  # short-lived worker (service workers finish and detach); nothing left to spoof
            except ProtocolError as exc:
                if essential:
                    failures.append(f"{method}: {exc.message}")
                else:
                    log.debug("optional %s failed for %s: %s", method, kind, exc.message)
        if failures:
            message = f"identity could not be applied to {kind} {info.get('targetId')}: {'; '.join(failures)}"
            log.warning(message)
            self.note_identity_error(message)
            try:  # detaching a worker terminates it; better than running it un-spoofed
                await send("Target.detachFromTarget", {"sessionId": sid})
            except ProtocolError:
                pass
            return
        if params.get("waitingForDebugger"):
            try:
                await send("Runtime.runIfWaitingForDebugger", session=sid)
            except ProtocolError as exc:
                log.warning("could not resume %s %s: %s", kind, info.get("targetId"), exc.message)

    def watch_children(self, sid: str) -> None:
        self.conn.on("Target.attachedToTarget", self._init_child, session=sid)

    def watch_fetch(self, sid: str) -> None:
        async def paused(params: dict[str, Any]) -> None:
            try:
                await self.conn.send("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"}, session=sid)
            except ProtocolError:
                pass

        self.conn.on("Fetch.requestPaused", paused, session=sid)

    def _on_detached(self, params: dict[str, Any]) -> None:
        page = self._targets.get(params.get("targetId") or "")
        if page is not None and page.session_id == params.get("sessionId"):
            self._drop(page)

    def _on_destroyed(self, params: dict[str, Any]) -> None:
        page = self._targets.get(params.get("targetId") or "")
        if page is not None:
            self._drop(page)

    def _drop(self, page: "ChromiumPage") -> None:
        page._closed = True
        page._wake()
        self._targets.pop(page.target_id, None)
        self._forget(page)

    @property
    def frame_emulation(self) -> list[tuple[str, dict[str, Any]]]:
        return self._frame_emulation

    @property
    def fetch_patterns(self) -> list[dict[str, Any]]:
        return self._fetch_patterns

    # ---- public -----------------------------------------------------------
    async def new_page(self, url: Optional[str] = None) -> "ChromiumPage":
        target_id = (await self.conn.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
        page = self._targets.get(target_id)
        if page is None:
            future: asyncio.Future["ChromiumPage"] = asyncio.get_running_loop().create_future()
            self._page_waiters[target_id] = future
            try:
                page = await asyncio.wait_for(future, self.config.timeout)
            except BaseException:
                self._page_waiters.pop(target_id, None)
                raise
        self._active = page
        if url:
            await page.goto(url)
        return page

    async def cookies(self) -> list[dict[str, Any]]:
        return list((await self.conn.send("Storage.getCookies")).get("cookies") or [])

    async def set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        normalized = []
        for cookie in cookies:
            item = dict(cookie)
            expires = item.get("expires", item.get("expiry"))
            if expires is not None:
                try:
                    expires = float(expires)
                except (TypeError, ValueError):
                    expires = None
                # CDP wants -1 for a session cookie; Firefox's -1/0 must not become epoch 1970.
                item["expires"] = -1.0 if expires is None or expires <= 0 else expires
            item.pop("expiry", None)
            if "sameSite" in item and item["sameSite"]:
                item["sameSite"] = {"lax": "Lax", "strict": "Strict", "none": "None"}.get(str(item["sameSite"]).lower(), item["sameSite"])
            normalized.append(item)
        await self.conn.send("Storage.setCookies", {"cookies": normalized})

    async def clear_cookies(self) -> None:
        await self.conn.send("Storage.clearCookies")

    async def _shutdown(self) -> None:
        try:
            await self.conn.send("Browser.close", timeout=5)
        except Exception:
            pass
        await self.process.wait(5.0)
        await self.conn.close()


_LIFECYCLE = {"domcontentloaded": "DOMContentLoaded", "load": "load", "networkidle": "networkIdle", "networkalmostidle": "networkAlmostIdle"}


def _write_cache(path: Path, payload: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=1))
        os.replace(tmp, path)
    except OSError:
        pass


class ChromiumPage(AsyncPage):
    engine = "chromium"

    def __init__(self, browser: ChromiumBrowser, target_id: str, session_id: str, url: str) -> None:
        super().__init__(browser)
        self._b = browser
        self._conn = browser.conn
        self.target_id = target_id
        self.session_id = session_id
        self._url = url
        self._world: Optional[int] = None
        self._loader: Optional[str] = None
        self._lifecycle: dict[str, set[str]] = {}
        self._waiters: list[asyncio.Future[None]] = []
        self._unsubscribe: list[Callable[[], None]] = []

    async def _send(self, method: str, params: Optional[dict[str, Any]] = None, timeout: Optional[float] = 60.0) -> dict[str, Any]:
        if self._closed:
            raise BrowserError("page is closed")
        return await self._conn.send(method, params, session=self.session_id, timeout=timeout)

    async def _init(self, waiting: bool) -> None:
        sid = self.session_id
        for event, handler in (
            ("Page.lifecycleEvent", self._on_lifecycle),
            ("Page.frameNavigated", self._on_navigated),
            ("Page.navigatedWithinDocument", self._on_same_document),
            ("Page.javascriptDialogOpening", self._on_dialog),
        ):
            self._unsubscribe.append(self._conn.on(event, handler, sid))
        self._b.watch_children(sid)
        send = self._conn.send
        essential = [
            ("Page.enable", {}),
            ("Page.setLifecycleEventsEnabled", {"enabled": True}),
            *self._b.frame_emulation,
            ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}),
        ]
        optional = [("Emulation.setFocusEmulationEnabled", {"enabled": True})]
        if self._b.fetch_patterns:
            self._b.watch_fetch(sid)
            essential.append(("Fetch.enable", {"patterns": self._b.fetch_patterns}))
        failures: list[str] = []
        for method, params in essential:
            try:
                await send(method, params, session=sid)
            except ConnectionClosed:
                raise
            except ProtocolError as exc:
                failures.append(f"{method}: {exc.message}")
        for method, params in optional:
            try:
                await send(method, params, session=sid)
            except ProtocolError:
                pass
        if failures:
            try:
                await self._conn.send("Target.closeTarget", {"targetId": self.target_id})
            except ProtocolError:
                pass
            raise IdentityError(f"identity could not be applied to page {self.target_id}: {'; '.join(failures)}")
        if waiting:
            await send("Runtime.runIfWaitingForDebugger", session=sid)

    # ---- events -----------------------------------------------------------
    def _wake(self) -> None:
        waiters, self._waiters = self._waiters, []
        for future in waiters:
            if not future.done():
                future.set_result(None)

    def _on_lifecycle(self, params: dict[str, Any]) -> None:
        if params.get("frameId") != self.target_id:
            return
        loader = params.get("loaderId") or ""
        if params.get("name") == "init":
            self._lifecycle = {loader: set()}
            self._loader = loader
        self._lifecycle.setdefault(loader, set()).add(str(params.get("name")))
        self._wake()

    def _on_navigated(self, params: dict[str, Any]) -> None:
        frame = params.get("frame") or {}
        if frame.get("parentId"):
            return
        self._url = str(frame.get("url", "")) + str(frame.get("urlFragment", ""))
        self._loader = frame.get("loaderId")
        self._world = None
        if params.get("type") == "BackForwardCacheRestore" and self._loader:
            self._lifecycle.setdefault(self._loader, set()).update({"DOMContentLoaded", "load"})
        self._wake()

    def _on_same_document(self, params: dict[str, Any]) -> None:
        if params.get("frameId") == self.target_id:
            self._url = str(params.get("url", self._url))
            self._wake()

    async def _on_dialog(self, params: dict[str, Any]) -> None:
        kind = params.get("type")
        accept = self._b.config.dialogs != "dismiss" or kind in ("alert", "beforeunload")
        self.dialogs.append({"type": kind, "message": params.get("message"), "url": params.get("url"), "accepted": accept})
        try:
            await self._send("Page.handleJavaScriptDialog", {"accept": accept, "promptText": params.get("defaultPrompt") or ""})
        except ProtocolError:
            pass

    # ---- waiting ----------------------------------------------------------
    async def _wait_event(self, name: str, deadline: float) -> bool:
        loop = asyncio.get_running_loop()
        while True:
            if self._closed:
                raise BrowserError("page closed while waiting")
            if name in self._lifecycle.get(self._loader or "", ()):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            future: asyncio.Future[None] = loop.create_future()
            self._waiters.append(future)
            try:
                await asyncio.wait_for(future, remaining)
            except asyncio.TimeoutError:
                return name in self._lifecycle.get(self._loader or "", ())
            finally:
                if future in self._waiters:
                    self._waiters.remove(future)

    async def _wait_load(self, wait_until: str, timeout: float) -> None:
        until = wait_until.lower()
        if until == "commit":
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if until == "auto":
            if not await self._wait_event("DOMContentLoaded", deadline):
                raise WaitTimeout(f"DOMContentLoaded not reached within {timeout}s ({self._url})")
            await self._wait_event("load", min(deadline, loop.time() + 2.0))
            return
        name = _LIFECYCLE.get(until)
        if name is None:
            raise ValueError(f"unknown wait_until {wait_until!r}")
        if not await self._wait_event(name, deadline):
            raise WaitTimeout(f"{wait_until} not reached within {timeout}s ({self._url})")

    async def _wait_new_document(self, previous: Optional[str], wait_until: str, timeout: float, *, same_doc_ok: bool = True) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        url = self._url
        while self._loader == previous and not (same_doc_ok and self._url != url):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            future: asyncio.Future[None] = loop.create_future()
            self._waiters.append(future)
            try:
                await asyncio.wait_for(future, remaining)
            except asyncio.TimeoutError:
                return
            finally:
                if future in self._waiters:
                    self._waiters.remove(future)
        if self._loader != previous:
            await self._wait_load(wait_until, max(0.1, deadline - loop.time()))

    # ---- primitives -------------------------------------------------------
    @property
    def url(self) -> str:
        return self._url

    async def _p_navigate(self, url: str, wait_until: str, timeout: float) -> None:
        result = await self._send("Page.navigate", {"url": url}, timeout=timeout)
        if result.get("errorText"):
            hint = " (blocked inside the browser: OS content filter such as macOS Screen Time, a policy, or browser's block=)" \
                if "BLOCKED_BY_CLIENT" in result["errorText"] else ""
            raise NavigationError(f"{url}: {result['errorText']}{hint}")
        loader = result.get("loaderId")
        if loader:
            self._loader = loader
            await self._wait_load(wait_until, timeout)

    async def _p_reload(self, wait_until: str, timeout: float) -> None:
        previous = self._loader
        await self._send("Page.reload")
        await self._wait_new_document(previous, wait_until, timeout, same_doc_ok=False)

    async def _p_history(self, delta: int, wait_until: str, timeout: float) -> None:
        history = await self._send("Page.getNavigationHistory")
        index = history["currentIndex"] + delta
        entries = history["entries"]
        if not 0 <= index < len(entries):
            raise NavigationError("no history entry in that direction")
        previous = self._loader
        await self._send("Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
        await self._wait_new_document(previous, wait_until, timeout)

    async def _isolated(self) -> int:
        if self._world is None:
            result = await self._send("Page.createIsolatedWorld", {"frameId": self.target_id, "worldName": WORLD_NAME, "grantUniveralAccess": True})
            self._world = int(result["executionContextId"])
        return self._world

    async def _p_eval(self, function: str, args: list[Any], *, world: str) -> Any:
        expression = f"({function})(...{json.dumps(args, ensure_ascii=False)})"
        for attempt in range(4):
            params: dict[str, Any] = {"expression": expression, "awaitPromise": True, "returnByValue": True}
            if world != "main":
                params["contextId"] = await self._isolated()
            try:
                result = await self._send("Runtime.evaluate", params)
            except ProtocolError as exc:
                if not isinstance(exc, ConnectionClosed) and "context" in exc.message.lower() and attempt < 3:
                    self._world = None
                    await asyncio.sleep(0.05 * (attempt + 1))
                    continue
                raise
            details = result.get("exceptionDetails")
            if details:
                exception = details.get("exception") or {}
                text = exception.get("description") or details.get("text") or "error"
                if "context" in text.lower() and "destroyed" in text.lower() and attempt < 3:
                    self._world = None
                    continue
                raise BrowserError(f"JavaScript error: {text}")
            return (result.get("result") or {}).get("value")
        raise BrowserError("page kept navigating while evaluating")

    async def _p_mouse(self, kind: str, x: float, y: float, *, button: str = "left", clicks: int = 1) -> None:
        params: dict[str, Any] = {"x": x, "y": y, "pointerType": "mouse"}
        if kind == "move":
            params.update(type="mouseMoved", button="none")
        else:
            params.update(type="mousePressed" if kind == "down" else "mouseReleased", button=button, clickCount=clicks,
                          buttons=1 if kind == "down" else 0)
        await self._send("Input.dispatchMouseEvent", params)

    async def _p_wheel(self, x: float, y: float, dx: float, dy: float) -> None:
        await self._send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy, "pointerType": "mouse"})

    async def _p_key(self, kind: str, key: dict[str, Any], modifiers: int) -> None:
        location = 1 if key["code"].endswith(("Left", "Right")) and key["code"] not in ("ArrowLeft", "ArrowRight") else 0
        params: dict[str, Any] = {
            "modifiers": modifiers,
            "key": key["key"],
            "code": key["code"],
            "location": location,
            "windowsVirtualKeyCode": key["keyCode"],
            "nativeVirtualKeyCode": key["keyCode"],
        }
        if kind == "down":
            text = key["text"] if not modifiers & 0b0111 else ""
            params["type"] = "keyDown" if text else "rawKeyDown"
            if text:
                params.update(text=text, unmodifiedText=text)
            if IS_MAC and modifiers & 4:
                command = {"a": "selectAll", "c": "copy", "x": "cut", "v": "paste", "z": "undo"}.get(str(key["key"]).lower())
                if command:
                    params["commands"] = [command]
        else:
            params["type"] = "keyUp"
        await self._send("Input.dispatchKeyEvent", params)

    async def _p_insert_text(self, text: str) -> None:
        await self._send("Input.insertText", {"text": text})

    async def _p_screenshot(self, full_page: bool, fmt: str, quality: Optional[int]) -> bytes:
        metrics = await self._send("Page.getLayoutMetrics")
        dpr = float(await self._p_eval("() => devicePixelRatio", [], world="isolated") or 1)
        if full_page:
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            clip = {"x": 0, "y": 0, "width": size.get("width", 0), "height": size.get("height", 0)}
        else:
            view = metrics.get("cssVisualViewport") or {}
            clip = {"x": view.get("pageX", 0), "y": view.get("pageY", 0), "width": view.get("clientWidth", 0), "height": view.get("clientHeight", 0)}
        clip["scale"] = 1.0 / dpr  # CSS-pixel sized image: 4x fewer pixels on Retina, cheaper for LLMs
        params: dict[str, Any] = {"format": fmt if fmt in ("png", "jpeg", "webp") else "png", "clip": clip,
                                  "captureBeyondViewport": full_page, "optimizeForSpeed": True}
        if quality is not None and params["format"] != "png":
            params["quality"] = int(quality)
        result = await self._send("Page.captureScreenshot", params, timeout=90)
        return base64.b64decode(result["data"])

    async def _p_bring_to_front(self) -> None:
        await self._send("Page.bringToFront")

    async def _p_resize_window(self, width: int, height: int) -> None:
        window = await self._conn.send("Browser.getWindowForTarget", {"targetId": self.target_id})
        if (window.get("bounds") or {}).get("windowState", "normal") != "normal":
            await self._conn.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": "normal"}})
        await self._conn.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"width": width, "height": height}})

    async def _p_wait_load(self, state: str, timeout: float) -> None:
        await self._wait_load(state, timeout)

    async def _p_close(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        try:
            await self._conn.send("Target.closeTarget", {"targetId": self.target_id})
        except ProtocolError:
            pass
        self._b._drop(self)
