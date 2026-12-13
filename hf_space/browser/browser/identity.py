"""Consistent browser identity: UA, client hints, locale, timezone, geolocation.

Adapted from the ``browser-for-automation`` skill's ``stealth_kit.identity``.
The default rule for stealth automation is *do not spoof*: use a real Chrome
profile and let the browser report its own identity.  ``browser.resolve``
builds these objects automatically; reach for them manually only for advanced
cases.  When you do spoof, every surface must agree:

    HTTP headers  ==  navigator.userAgent  ==  navigator.userAgentData
    navigator.platform  ==  UA platform
    Intl timezone  ==  proxy exit IP timezone
    navigator.languages  ==  Accept-Language

browser's engines apply identities natively (see ``chromium.py`` /
``firefox.py``); this module is the data model used by the probes and by
callers that want to describe or compare an identity.  Never set a UA header
alone: a header that disagrees with ``navigator.userAgentData`` is worse
than no spoofing at all.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Optional, Sequence


@dataclass(frozen=True)
class Brand:
    """One User-Agent Client Hints brand entry."""

    brand: str
    version: str


_OS_PROFILES: dict[str, dict[str, str]] = {
    "windows": {
        "ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{full} Safari/537.36"
        ),
        "platform": "Win32",
        "platform_version": "15.0.0",
        "architecture": "x86",
    },
    "macos": {
        "ua": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{full} Safari/537.36"
        ),
        "platform": "MacIntel",
        "platform_version": "15.0.0",
        "architecture": "arm",
    },
    "linux": {
        "ua": (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{full} Safari/537.36"
        ),
        "platform": "Linux x86_64",
        "platform_version": "",
        "architecture": "x86",
    },
}

_LOCALE_TIMEZONE: dict[str, str] = {
    "ja-JP": "Asia/Tokyo",
    "en-US": "America/New_York",
    "en-GB": "Europe/London",
    "en-AU": "Australia/Sydney",
    "de-DE": "Europe/Berlin",
    "fr-FR": "Europe/Paris",
    "es-ES": "Europe/Madrid",
    "it-IT": "Europe/Rome",
    "pt-BR": "America/Sao_Paulo",
    "zh-CN": "Asia/Shanghai",
    "zh-TW": "Asia/Taipei",
    "ko-KR": "Asia/Seoul",
    "ru-RU": "Europe/Moscow",
    "hi-IN": "Asia/Kolkata",
}

_PLATFORM_NAME = {"windows": "Windows", "macos": "macOS", "linux": "Linux"}


def _host_architecture() -> str:
    """Client-hint architecture of this machine (``arm`` on Apple silicon, ``x86`` elsewhere)."""

    import platform

    return "arm" if platform.machine().lower() in ("arm64", "aarch64") else "x86"


_OS_PROFILES["macos"]["architecture"] = _host_architecture()


def normalize_os(value: str) -> str:
    """Map common OS aliases to ``windows``, ``macos`` or ``linux``."""

    key = (value or "").strip().lower()
    if key in {"win", "win32", "windows", "windows nt"}:
        return "windows"
    if key in {"mac", "macos", "mac os", "osx", "darwin"}:
        return "macos"
    if key in {"linux", "gnu/linux", "ubuntu", "debian"}:
        return "linux"
    raise ValueError(f"Unsupported OS {value!r}; use windows, macos or linux")


def locale_parts(locale: str) -> tuple[str, str]:
    """Split ``ja-JP`` / ``zh_Hans_CN`` into ``("ja", "JP")`` / ``("zh", "CN")``.

    A script subtag is skipped; a missing region becomes ``"US"``.
    """

    parts = [p for p in (locale or "en-US").replace("_", "-").split("-") if p]
    language = parts[0].lower() if parts else "en"
    region = "US"
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            continue  # script subtag
        if len(part) in (2, 3):
            region = part.upper()
            break
    return language, region


def default_timezone(locale: str) -> str:
    """Return a plausible timezone for a locale (case-insensitive), falling back to UTC."""

    if not locale:
        return "UTC"
    language, region = locale_parts(locale)
    for key, value in _LOCALE_TIMEZONE.items():
        key_language, key_region = key.split("-", 1)
        if key_language.lower() == language and key_region.upper() == region:
            return value
    return _LOCALE_TIMEZONE.get(f"{language}-{region}", "UTC")


@dataclass(frozen=True)
class Identity:
    """A coherent desktop browser identity.

    ``brands`` holds the short (major-version) client hints, while
    ``full_version_list`` holds the full-version entries.  Both are required by
    ``Network.setUserAgentOverride``.
    """

    os: str
    locale: str
    timezone: str
    user_agent: str
    platform: str
    brands: tuple[Brand, ...] = ()
    full_version: str = ""
    full_version_list: tuple[Brand, ...] = ()
    platform_version: str = ""
    architecture: str = "x86"
    bitness: str = "64"
    mobile: bool = False
    languages: tuple[str, ...] = ()
    viewport: Optional[tuple[int, int]] = None
    device_scale_factor: Optional[float] = None
    color_scheme: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    accuracy: Optional[float] = None

    @property
    def platform_name(self) -> str:
        return _PLATFORM_NAME.get(self.os, "Linux")

    @property
    def resolved_languages(self) -> tuple[str, ...]:
        if self.languages:
            return tuple(dict.fromkeys(str(item).replace("_", "-") for item in self.languages))
        language, region = locale_parts(self.locale)
        return tuple(dict.fromkeys((f"{language}-{region}", language)))

    @property
    def accept_language(self) -> str:
        # CDP's acceptLanguage takes bare tags, not q-values.  Chrome adds the
        # q-values itself; passing "ja-JP,ja;q=0.9" produces a broken header.
        return ",".join(self.resolved_languages)

    @property
    def sec_ch_ua(self) -> str:
        return ", ".join(f'"{b.brand}";v="{b.version}"' for b in self.brands)

    @property
    def sec_ch_ua_full_version_list(self) -> str:
        entries = self.full_version_list or self.brands
        return ", ".join(f'"{b.brand}";v="{b.version}"' for b in entries)

    def to_headers(self) -> dict[str, str]:
        """Return the header set implied by this identity.

        Prefer :func:`apply_cdp_identity` for Chromium.  These headers are useful
        for documentation, logging and non-CDP clients; setting them through
        ``extra_http_headers`` can duplicate the browser's own headers.
        """

        headers = {
            "User-Agent": self.user_agent,
            "Accept-Language": self.accept_language,
        }
        if self.brands:
            headers.update(
                {
                    "Sec-CH-UA": self.sec_ch_ua,
                    "Sec-CH-UA-Mobile": "?1" if self.mobile else "?0",
                    "Sec-CH-UA-Platform": f'"{self.platform_name}"',
                    "Sec-CH-UA-Full-Version-List": self.sec_ch_ua_full_version_list,
                }
            )
        return headers

    def cdp_metadata(self) -> dict[str, Any]:
        """Build the ``userAgentMetadata`` object for CDP."""

        entries = self.full_version_list or self.brands
        return {
            "brands": [{"brand": b.brand, "version": b.version} for b in self.brands],
            "fullVersionList": [
                {"brand": b.brand, "version": b.version} for b in entries
            ],
            "fullVersion": self.full_version,
            "platform": self.platform_name,
            "platformVersion": self.platform_version,
            "architecture": self.architecture,
            "model": "",
            "mobile": self.mobile,
            "bitness": self.bitness,
            "wow64": False,
        }

    @classmethod
    def from_page(cls, page: Any) -> "Identity":
        """Read the live identity from a real browser page.

        Capturing from a real Chrome profile is the safest way to build an
        identity: it preserves the installed version, platform and locale.
        """

        result = page.evaluate(_READ_IDENTITY_JS)
        if inspect.isawaitable(result):
            result.close()  # type: ignore[attr-defined]
            raise TypeError("Identity.from_page() needs a sync page; use Identity.afrom_page() with AsyncPage")
        return cls._from_data(result)

    @classmethod
    async def afrom_page(cls, page: Any) -> "Identity":
        """Async variant of :meth:`from_page` for :class:`~browser.page.AsyncPage`."""

        return cls._from_data(await page.evaluate(_READ_IDENTITY_JS))

    @classmethod
    def _from_data(cls, data: Any) -> "Identity":
        """Build an identity from the dict produced by ``_READ_IDENTITY_JS``."""

        data = data or {}
        ua = str(data.get("userAgent") or "")
        platform = str(data.get("platform") or "")
        ua_data = data.get("uaData") or {}
        if "Chrome/" in ua and not ua_data:
            raise ValueError(
                "navigator.userAgentData is unavailable. Navigate to an HTTPS "
                "or localhost page before calling Identity.from_page()."
            )
        os_key = _infer_os(ua, platform)
        full_version = _chrome_version(ua) or str(ua_data.get("fullVersion") or "")
        brands = tuple(
            Brand(str(item.get("brand", "")), str(item.get("version", "")))
            for item in (ua_data.get("brands") or [])
            if item.get("brand")
        )
        full_list = tuple(
            Brand(str(item.get("brand", "")), str(item.get("version", "")))
            for item in (ua_data.get("fullVersionList") or [])
            if item.get("brand")
        )
        return cls(
            os=os_key,
            locale=str(data.get("language") or "en-US"),
            timezone=str(data.get("timezone") or "UTC"),
            user_agent=ua,
            platform=platform,
            brands=brands,
            full_version=full_version,
            full_version_list=full_list,
            platform_version=str(ua_data.get("platformVersion") or ""),
            architecture=str(ua_data.get("architecture") or _OS_PROFILES[os_key]["architecture"]),
            bitness=str(ua_data.get("bitness") or "64"),
            mobile=bool(ua_data.get("mobile")),
            languages=tuple(str(x) for x in (data.get("languages") or [])),
        )


def chrome_identity(
    os: str = "macos",
    locale: str = "en-US",
    timezone: Optional[str] = None,
    *,
    major: str = "157",
    full_version: Optional[str] = None,
    platform_version: Optional[str] = None,
    architecture: Optional[str] = None,
    languages: Optional[Sequence[str]] = None,
    viewport: Optional[tuple[int, int]] = None,
    device_scale_factor: Optional[float] = None,
    color_scheme: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    accuracy: Optional[float] = None,
) -> Identity:
    """Build a desktop Chrome identity for the given OS/locale.

    ``major`` is only a fallback.  Prefer :meth:`Identity.from_page` against the
    real Chrome build you are going to drive, so the version stays current.
    """

    os_key = normalize_os(os)
    profile = _OS_PROFILES[os_key]
    full = full_version or f"{major}.0.0.0"
    major = full.split(".")[0]
    return Identity(
        os=os_key,
        locale=locale,
        timezone=timezone or default_timezone(locale),
        user_agent=profile["ua"].format(full=full),
        platform=profile["platform"],
        brands=(
            Brand("Not-A.Brand", "99"),
            Brand("Google Chrome", major),
            Brand("Chromium", major),
        ),
        full_version=full,
        full_version_list=(
            Brand("Not-A.Brand", "99.0.0.0"),
            Brand("Google Chrome", full),
            Brand("Chromium", full),
        ),
        platform_version=(
            platform_version
            if platform_version is not None
            else profile["platform_version"]
        ),
        architecture=architecture or profile["architecture"],
        languages=tuple(languages) if languages else (),
        viewport=viewport,
        device_scale_factor=device_scale_factor,
        color_scheme=color_scheme,
        latitude=latitude,
        longitude=longitude,
        accuracy=accuracy,
    )


def identity_from_user_agent(
    user_agent: str,
    *,
    locale: str = "en-US",
    timezone: Optional[str] = None,
    platform: Optional[str] = None,
    mobile: Optional[bool] = None,
) -> Identity:
    """Build a matching Identity from a Chrome/Chromium UA string.

    The OS, platform, Chrome major and client hints are derived from the UA so
    the header and JS surfaces agree.  A Firefox UA yields empty client hints
    (Firefox does not implement them) but still carries OS/locale/timezone.
    """

    ua = user_agent.strip()
    os_key = _infer_os(ua, platform or "")
    version = _chrome_version(ua)
    major = version.split(".")[0] if version else ""
    profile = _OS_PROFILES[os_key]
    brands: tuple[Brand, ...] = ()
    full_list: tuple[Brand, ...] = ()
    if version:
        # Edge sends "Microsoft Edge" instead of "Google Chrome"; keep them coherent.
        edge = "Edg/" in ua
        product = "Microsoft Edge" if edge else "Google Chrome"
        brands = (Brand("Not-A.Brand", "99"), Brand(product, major), Brand("Chromium", major))
        full_list = (Brand("Not-A.Brand", "99.0.0.0"), Brand(product, version), Brand("Chromium", version))
    return Identity(
        os=os_key,
        locale=locale,
        timezone=timezone or default_timezone(locale),
        user_agent=ua,
        platform=platform or profile["platform"],
        brands=brands,
        full_version=version,
        full_version_list=full_list,
        platform_version=profile["platform_version"],
        architecture=profile["architecture"],
        mobile=bool(mobile) if mobile is not None else ("Mobile" in ua),
        languages=(),
    )


def _infer_os(user_agent: str, platform: str) -> str:
    haystack = f"{platform} {user_agent}".lower()
    if "win" in haystack:
        return "windows"
    if "mac" in haystack:
        return "macos"
    return "linux"


def _chrome_version(user_agent: str) -> str:
    import re

    match = re.search(r"Chrome/([\d.]+)", user_agent)
    return match.group(1) if match else ""


_READ_IDENTITY_JS = r"""
async () => {
  const nav = navigator;
  let high = {};
  if (nav.userAgentData && nav.userAgentData.getHighEntropyValues) {
    try {
      high = await nav.userAgentData.getHighEntropyValues([
        "fullVersionList", "platformVersion", "architecture",
        "bitness", "model", "wow64"
      ]);
    } catch (e) {
      high = {};
    }
  }
  return {
    userAgent: nav.userAgent,
    platform: nav.platform,
    language: nav.language,
    languages: Array.from(nav.languages || []),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    uaData: nav.userAgentData ? {
      brands: nav.userAgentData.brands,
      mobile: nav.userAgentData.mobile,
      platform: nav.userAgentData.platform,
      ...high
    } : null
  };
}
"""
