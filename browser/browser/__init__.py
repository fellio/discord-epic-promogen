"""browser: a lightweight stealth browser for AI agents (Chromium + Firefox).

browser drives stock browser engines over its own protocol layer (CDP pipe
for Chromium, WebDriver BiDi for Firefox) — no Playwright, no Node.js, no
patched builds, no runtime dependencies beyond the Python stdlib.

Quick start::

    from browser import open_browser

    with open_browser() as b:            # engine / binary / identity: automatic
        b.goto("https://example.com")
        print(b.snapshot_text())         # [e1] link "..." refs for the agent
        b.click("e1")

Async::

    async with aopen_browser("firefox") as b:
        await b.page.goto("https://example.com")

See ``SKILL.md`` / ``README.md`` (English) / ``README_ja.md`` (Japanese).
"""

from __future__ import annotations

from .browsers import BrowserBinary, cache_dir, find_chromium, find_firefox, install_chromium, install_firefox, mozilla_lang
from .engine import AsyncBrowser
from .errors import BrowserError, ConnectionClosed, ElementError, IdentityError, NavigationError, ProtocolError, WaitTimeout
from .identity import Brand, Identity, chrome_identity, default_timezone, identity_from_user_agent, locale_parts, normalize_os
from .launch import Browser, Page, alaunch, aopen_browser, default_profile, launch, launch_async, open_browser
from .page import AsyncPage, format_snapshot
from .probes import analyze, probe
from .resolve import (
    ResolvedIdentity,
    host_os,
    host_screen,
    locale_for_country,
    lookup_ip_geo,
    lookup_proxy_geo,
    normalize_engine,
    normalize_locale,
    resolve_engines,
    resolve_identity,
    route_engine,
    save_identity,
    system_locale,
    system_timezone,
)

__version__ = "0.3.2"

# Names kept from the first (Playwright-based) draft.
BrowserSession = Browser
AsyncBrowserSession = AsyncBrowser

__all__ = [
    "AsyncBrowser",
    "AsyncBrowserSession",
    "AsyncPage",
    "BrowserError",
    "Brand",
    "Browser",
    "BrowserBinary",
    "BrowserSession",
    "ConnectionClosed",
    "ElementError",
    "Identity",
    "IdentityError",
    "NavigationError",
    "Page",
    "ProtocolError",
    "ResolvedIdentity",
    "WaitTimeout",
    "alaunch",
    "analyze",
    "aopen_browser",
    "cache_dir",
    "chrome_identity",
    "default_profile",
    "default_timezone",
    "find_chromium",
    "find_firefox",
    "format_snapshot",
    "host_os",
    "host_screen",
    "identity_from_user_agent",
    "install_chromium",
    "install_firefox",
    "launch",
    "launch_async",
    "locale_for_country",
    "locale_parts",
    "lookup_ip_geo",
    "lookup_proxy_geo",
    "mozilla_lang",
    "normalize_engine",
    "normalize_locale",
    "normalize_os",
    "open_browser",
    "probe",
    "resolve_engines",
    "resolve_identity",
    "route_engine",
    "save_identity",
    "system_locale",
    "system_timezone",
]
