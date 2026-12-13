"""Public entry points: :func:`open_browser` (sync) and :func:`aopen_browser` (async).

::

    from browser import open_browser

    with open_browser() as b:              # engine, binary, identity: all automatic
        b.goto("https://example.com")
        print(b.snapshot_text())           # [e1] link "More information..." ...
        b.click("e1")

Nothing has to be configured by hand.  The engine is picked (Chrome unless a
cross-OS identity is asked for), the locale/timezone come from the host — or
from the proxy's exit IP when a proxy is given — and headers, client hints,
``navigator.*`` and the Intl APIs are kept consistent natively.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import os as os_module
import shutil
import sys
import tempfile
import threading
import weakref
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from .browsers import BrowserBinary, find_chromium, find_firefox, install_chromium, install_firefox
from .engine import AsyncBrowser, LaunchConfig
from .page import AsyncPage, BrowserError
from .proxy import ProxyForwarder, split_proxy
from .resolve import ResolvedIdentity, lookup_ip_geo, normalize_engine, resolve_engines, resolve_identity, save_identity

__all__ = [
    "Browser",
    "Page",
    "aopen_browser",
    "default_profile",
    "launch_async",
    "open_browser",
    "normalize_engine",
    "resolve_engines",
]

BLOCK_PRESETS: dict[str, frozenset[str]] = {
    "none": frozenset(),
    "fast": frozenset({"ads", "media", "font"}),
    "all": frozenset({"ads", "media", "font", "image"}),
}
BLOCKABLE = frozenset({"ads", "media", "font", "image", "stylesheet"})


def _warn(message: str) -> None:
    print(f"[browser] {message}", file=sys.stderr)


def default_profile(engine: str) -> Path:
    """Default persistent profile dir for a concrete engine (``auto`` -> chromium)."""

    key = normalize_engine(engine)
    key = "chromium" if key == "auto" else key
    base = os_module.environ.get("BROWSER_PROFILE_DIR") or os_module.environ.get("BROWSER_PROFILE_DIR")
    root = Path(base).expanduser() if base else Path.cwd() / ".browser-profiles"
    return root / key


def _profile_dir(profile: Any, engine: str) -> tuple[Path, bool]:
    if profile is False or (isinstance(profile, str) and profile.lower() in ("temp", "tmp", "ephemeral")):
        return Path(tempfile.mkdtemp(prefix=f"browser-{engine}-")), True
    path = Path(profile).expanduser() if profile else default_profile(engine)
    return path.resolve(), False


def _normalize_block(block: Union[None, str, Iterable[str]]) -> frozenset[str]:
    if block is None:
        return frozenset()
    if isinstance(block, str):
        if block.lower() in BLOCK_PRESETS:
            return BLOCK_PRESETS[block.lower()]
        block = [part.strip() for part in block.split(",") if part.strip()]
    items = frozenset(str(item).lower() for item in block)
    unknown = items - BLOCKABLE
    if unknown:
        raise ValueError(f"unknown block kinds {sorted(unknown)}; use {sorted(BLOCKABLE)} or a preset {sorted(BLOCK_PRESETS)}")
    return items


def _binary(engine: str, executable: Optional[str], install: bool) -> BrowserBinary:
    if engine == "firefox":
        found = find_firefox(executable)
        if found is None and install:
            _warn("Firefox not found; downloading the official Mozilla build once (browser install firefox)")
            found = install_firefox()
    else:
        found = find_chromium(executable)
        if found is None and install:
            _warn("Chrome not found; downloading Chrome for Testing once (browser install chromium)")
            found = install_chromium()
    if found is None:
        raise BrowserError(f"no {engine} executable found; run `browser install {engine}` or pass executable=")
    return found


async def launch_async(
    engine: str = "auto",
    *,
    headless: bool = True,
    profile: Any = None,
    os: Optional[str] = None,
    locale: Optional[str] = None,
    timezone: Optional[str] = None,
    proxy: Any = None,
    geoip: Optional[bool] = None,
    lite: bool = False,
    block: Union[None, str, Iterable[str]] = None,
    humanize: bool = True,
    executable: Optional[str] = None,
    downloads_path: Optional[Union[str, Path]] = None,
    window: Optional[tuple[int, int]] = None,
    args: Optional[Iterable[str]] = None,
    dialogs: str = "accept",
    timeout: float = 30.0,
    verify: bool = False,
    strict: bool = False,
    resolved: Optional[ResolvedIdentity] = None,
    install: bool = True,
) -> AsyncBrowser:
    """Launch and return an :class:`AsyncBrowser` (see :func:`open_browser` for the options)."""

    _validate_options(window=window, dialogs=dialogs, timeout=timeout, args=args)
    forwarder: Optional[ProxyForwarder] = None
    browser_proxy: Optional[str] = None
    geo_lookup = None
    if proxy:
        server, user, password = split_proxy(proxy)
        if user or server.startswith("socks"):
            # Credentials (and SOCKS geo lookups) go through a local forwarder.
            forwarder = ProxyForwarder(server, user, password)
            browser_proxy = await forwarder.start()
            geo_lookup = functools.partial(lookup_ip_geo, cache_key=f"{server}|{user or ''}")
        else:
            browser_proxy = server
    try:
        identity = resolved or await asyncio.to_thread(
            resolve_identity, engine, os=os, locale=locale, timezone=timezone, proxy=browser_proxy, geoip=geoip, _geo_lookup=geo_lookup
        )
        if identity.auto_switched:
            _warn(identity.sources.get("engine", "engine switched"))
        if identity.engine == "firefox" and os and identity.sources.get("os") == "explicit":
            from .resolve import host_os

            if identity.os != host_os():
                _warn("cross-OS identities are best effort with stock engines: fonts/GPU still come from this machine")
        binary = await asyncio.to_thread(_binary, identity.engine, executable, install)
        profile_path, ephemeral = _profile_dir(profile, identity.engine)
        blocked = _normalize_block(block)
        if identity.engine == "firefox" and "stylesheet" in blocked:
            raise ValueError("block='stylesheet' is Chromium-only (Firefox has no equivalent switch)")
        config = LaunchConfig(
            binary=binary,
            profile=profile_path,
            identity=identity,
            headless=headless,
            ephemeral=ephemeral,
            proxy=browser_proxy,
            lite=lite,
            block=blocked,
            humanize=humanize,
            downloads=Path(downloads_path).expanduser().resolve() if downloads_path else Path.cwd() / "downloads",
            window=tuple(window) if window else None,  # type: ignore[arg-type]
            extra_args=list(args or []),
            dialogs=dialogs,
            timeout=timeout,
        )
        if identity.engine == "firefox":
            from .firefox import FirefoxBrowser as engine_cls
        else:
            from .chromium import ChromiumBrowser as engine_cls  # type: ignore[assignment]
        try:
            browser = await engine_cls.launch(config)
        except BaseException:
            if ephemeral:
                shutil.rmtree(profile_path, ignore_errors=True)
            raise
    except BaseException:
        if forwarder is not None:
            await forwarder.close()
        raise
    browser.forwarder = forwarder  # type: ignore[attr-defined]
    if not ephemeral:
        save_identity(profile_path, identity, captured={"product": browser.version.get("product"), "user_agent": browser.version.get("userAgent")})
    if verify or strict:
        from .smoke import probe_browser

        try:
            browser.probe_result = await probe_browser(browser)
        except Exception as exc:  # a probe error must never leak a running browser
            if strict:
                await browser.close()
                raise BrowserError(f"browser probe could not run: {exc}") from exc
            _warn(f"post-launch probe failed: {exc}")
            browser.probe_result = {"ok": False, "engine": identity.engine, "checks": [], "failed": [], "raw": {}, "error": str(exc)}
        if strict and not browser.probe_result.get("ok"):
            failed = [c["name"] for c in browser.probe_result.get("failed", [])]
            await browser.close()
            raise BrowserError(f"browser probe failed after launch: {failed}")
    return browser


def _validate_options(
    *,
    window: Optional[tuple[int, int]],
    dialogs: str,
    timeout: float,
    args: Optional[Iterable[str]],
) -> None:
    if window is not None:
        if len(tuple(window)) != 2 or not all(isinstance(v, int) and 200 <= v <= 10000 for v in window):
            raise ValueError(f"window must be (width, height) in 200..10000, got {window!r}")
    if dialogs not in ("accept", "dismiss"):
        raise ValueError(f"dialogs must be 'accept' or 'dismiss', got {dialogs!r}")
    if not 1.0 <= float(timeout) <= 600.0:
        raise ValueError(f"timeout must be between 1 and 600 seconds, got {timeout!r}")
    if args is not None and not all(isinstance(a, str) for a in args):
        raise ValueError("args must be a list of strings")


class _Launch:
    """Result of :func:`aopen_browser`: ``await`` it or use ``async with``."""

    def __init__(self, kwargs: dict[str, Any]) -> None:
        self._kwargs = kwargs
        self._browser: Optional[AsyncBrowser] = None

    def __await__(self):  # type: ignore[no-untyped-def]
        return launch_async(**self._kwargs).__await__()

    async def __aenter__(self) -> AsyncBrowser:
        self._browser = await launch_async(**self._kwargs)
        return self._browser

    async def __aexit__(self, *exc: Any) -> None:
        if self._browser is not None:
            await self._browser.close()


def aopen_browser(engine: str = "auto", **kwargs: Any) -> _Launch:
    """Async launch: ``async with aopen_browser() as b:`` or ``b = await aopen_browser()``."""

    return _Launch({"engine": engine, **kwargs})


class _Loop:
    """One private event-loop thread drives every synchronous browser."""

    _lock = threading.Lock()
    _instance: Optional["_Loop"] = None

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()
        self.thread = threading.Thread(target=self._main, args=(ready,), name="browser-loop", daemon=True)
        self.thread.start()
        ready.wait()

    def _main(self, ready: threading.Event) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(ready.set)
        self.loop.run_forever()

    @classmethod
    def get(cls) -> "_Loop":
        with cls._lock:
            if cls._instance is None or not cls._instance.thread.is_alive():
                cls._instance = cls()
            return cls._instance

    def run(self, coro: Any, timeout: Optional[float] = None) -> Any:
        if threading.current_thread() is self.thread:
            raise RuntimeError("the sync browser API cannot be called from inside its own event loop")
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except KeyboardInterrupt:
            future.cancel()
            raise


def _syncify(obj: Any, name: str, run: Any) -> Any:
    attr = getattr(obj, name)
    if inspect.iscoroutinefunction(attr):

        @functools.wraps(attr)
        def call(*args: Any, **kwargs: Any) -> Any:
            return run(attr(*args, **kwargs))

        return call
    return attr


class Page:
    """Synchronous view of an :class:`~browser.page.AsyncPage` — same methods, no ``await``."""

    def __init__(self, page: AsyncPage, loop: _Loop) -> None:
        object.__setattr__(self, "_page", page)
        object.__setattr__(self, "_loop", loop)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name in ("_page", "_loop"):
            raise AttributeError(name)
        return _syncify(self._page, name, self._loop.run)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | {n for n in dir(self._page) if not n.startswith("_")})

    def __repr__(self) -> str:
        return f"<browser.Page {self._page.engine} {self._page.url!r}>"

    @property
    def raw(self) -> AsyncPage:
        return self._page


class Browser:
    """Synchronous browser handle.

    Page methods (``goto``, ``click``, ``fill``, ``snapshot_text`` ...) can be
    called on the browser directly; they go to the active page (the one
    most recently opened or focused — a tab opened by a click becomes
    active automatically).
    """

    def __init__(self, browser: AsyncBrowser, loop: _Loop) -> None:
        object.__setattr__(self, "_async", browser)
        object.__setattr__(self, "_loop", loop)
        # Keyed by id and holding weak values: a closed page's view can go away,
        # and the dict itself never keeps an AsyncPage alive.
        object.__setattr__(self, "_views", {})

    def _view(self, page: AsyncPage) -> Page:
        views: "dict[int, weakref.ref[Page]]" = self._views
        ref = views.get(id(page))
        view = ref() if ref is not None else None
        if view is None or view.raw is not page:
            view = Page(page, self._loop)
            views[id(page)] = weakref.ref(view)
            if len(views) > 64:
                for key in [k for k, r in views.items() if r() is None]:
                    views.pop(key, None)
        return view

    @property
    def page(self) -> Page:
        return self._view(self._async.page)

    @property
    def pages(self) -> list[Page]:
        return [self._view(p) for p in self._async.pages if not p.closed]

    @property
    def raw(self) -> AsyncBrowser:
        return self._async

    def new_page(self, url: Optional[str] = None) -> Page:
        return self._view(self._loop.run(self._async.new_page(url)))

    def probe(self) -> dict[str, Any]:
        """Run the local leak/consistency probe now (JS signals + real request headers)."""

        from .smoke import probe_browser

        self._async.probe_result = self._loop.run(probe_browser(self._async))
        return self._async.probe_result

    probe_now = probe

    def close(self) -> None:
        if not self._async._closed:
            self._loop.run(self._async.close())

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name in ("_async", "_loop", "_views"):
            raise AttributeError(name)
        if hasattr(self._async, name):
            return _syncify(self._async, name, self._loop.run)
        return getattr(self.page, name)

    def __dir__(self) -> list[str]:
        page_names = {n for n in dir(AsyncPage) if not n.startswith("_")}
        return sorted(set(super().__dir__()) | {n for n in dir(self._async) if not n.startswith("_")} | page_names)

    def __enter__(self) -> "Browser":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<browser.Browser {self._async.engine} pages={len(self.pages)}>"


def open_browser(engine: str = "auto", **kwargs: Any) -> Browser:
    """Launch a browser and return a synchronous :class:`Browser` (also a context manager).

    Options (all optional; the defaults are the point):

    - ``engine``: ``"auto"`` (Chrome; Firefox for cross-OS ``os=``), ``"chromium"``, ``"firefox"``
    - ``headless``: default ``True``.  Headless leaks (UA, screen, DPR) are fixed natively.
    - ``profile``: persistent dir (default ``./.browser-profiles/<engine>``), or ``"temp"``
    - ``locale`` / ``timezone`` / ``os``: force an identity instead of the host's
    - ``proxy``: ``"http://user:pass@host:port"`` / ``"socks5://..."``; locale+timezone+geo follow its exit IP
    - ``block``: ``"fast"`` (ads, media, fonts), ``"all"`` (+images) or a list
    - ``lite``: fewer processes / smaller caches (lower RAM)
    - ``humanize``: curved mouse paths + typing cadence (default ``True``)
    - ``verify`` / ``strict``: run the local probe after launch (``strict`` raises on failure)
    - ``executable``: explicit browser binary; ``install=False`` disables auto-download
    """

    loop = _Loop.get()
    return Browser(loop.run(launch_async(engine, **kwargs)), loop)


launch = open_browser
alaunch = aopen_browser
