"""Automatic identity resolution: no hand-built ``Identity`` objects.

``resolve_identity`` answers, in one call, every question the launchers used
to make the caller answer by hand:

* Which engine?  ``auto`` picks Chromium, unless a cross-OS identity was
  requested (``os != host``); that is routed to Firefox, whose UA/platform
  prefs are native (still best effort: fonts and GPU come from the host).
* Which OS?  The host OS by default.
* Which locale/timezone?  Explicit arguments win; otherwise the proxy exit
  IP's geo (when a proxy is given), otherwise the host system settings.
* GeoIP?  On whenever a proxy is present (unless explicitly disabled).

The result records where each field came from (``sources``) so an agent can
report exactly what was spoofed and why.  Fields that come from the host are
left completely untouched by the engines; only overridden ones are applied.
Nothing here ever invents a UA: the engines keep the real browser's UA and
client hints.  See ``identity.py`` for why that matters.
"""

from __future__ import annotations

import functools
import json
import locale as locale_module
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .identity import locale_parts, normalize_os

# country code -> locale.  Covers the locales in identity._LOCALE_TIMEZONE
# plus a few common proxy exits.
_COUNTRY_LOCALE: dict[str, str] = {
    "JP": "ja-JP",
    "US": "en-US",
    "GB": "en-GB",
    "AU": "en-AU",
    "DE": "de-DE",
    "FR": "fr-FR",
    "ES": "es-ES",
    "IT": "it-IT",
    "BR": "pt-BR",
    "CN": "zh-CN",
    "TW": "zh-TW",
    "HK": "zh-HK",
    "KR": "ko-KR",
    "RU": "ru-RU",
    "IN": "hi-IN",
    "SG": "en-SG",
    "CA": "en-CA",
    "NL": "nl-NL",
    "SE": "sv-SE",
    "PL": "pl-PL",
    "TR": "tr-TR",
    "AE": "ar-AE",
    "ID": "id-ID",
    "VN": "vi-VN",
    "TH": "th-TH",
    "PH": "en-PH",
}

_LOCALE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")


def host_os() -> str:
    """Return ``windows``, ``macos`` or ``linux`` for the current host."""

    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def system_locale() -> str:
    """Best-effort host locale (``ja-JP`` style), falling back to ``en-US``.

    Reads ``LANGUAGE``/``LC_ALL``/``LANG`` first (the usual way an agent env
    declares its locale), then the desktop setting (macOS ``AppleLocale``),
    then the C locale, then ``en-US``.  A bare ``C`` / ``POSIX`` /
    ``C.UTF-8`` value means "unset" and falls through.
    """

    for var in ("LANGUAGE", "LC_ALL", "LC_CTYPE", "LANG"):
        raw = (os.environ.get(var) or "").strip()
        candidate = _clean_locale(raw)
        if candidate:
            return candidate
    candidate = _desktop_locale()
    if candidate:
        return candidate
    try:
        language, _encoding = locale_module.getlocale()
    except Exception:
        language = None
    candidate = _clean_locale(language or "")
    return candidate or "en-US"


@functools.lru_cache(maxsize=1)
def _desktop_locale() -> Optional[str]:
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleLocale"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    return _clean_locale(out.strip())


def accept_languages(locale: str) -> tuple[str, ...]:
    """Chrome-like ``navigator.languages`` for a locale: ``ja-JP`` -> ja-JP, ja, en-US, en."""

    language, _region = locale_parts(locale)
    tags = [locale, language] + (["en-US", "en"] if language != "en" else ["en"])
    return tuple(dict.fromkeys(tags))


def intl_locale(locale: str) -> str:
    """The ICU/UI locale a real browser in that language would report (``ja-JP`` -> ``ja``)."""

    language, region = locale_parts(locale)
    if language in ("en", "pt", "zh") or locale in ("es-419", "fr-CA"):
        return f"{language}-{region}"
    return language


def _clean_locale(raw: str) -> Optional[str]:
    value = raw.split(";")[0].split(":")[0].strip()  # LANGUAGE may be a list
    value = value.split(".")[0].split("@")[0].replace("_", "-")  # strip .UTF-8/@euro
    if not value or value.lower() in {"c", "posix"}:
        return None
    parts = [p for p in value.split("-") if p]
    if not parts:
        return None
    language = parts[0].lower()
    if len(language) not in (2, 3):
        return None
    script = region = ""
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():  # zh-Hans-CN
            script = part.title()
        elif len(part) in (2, 3) and part.isalnum():  # region, or UN M.49 (es-419)
            region = part.upper()
        elif len(part) > 3 and part.isalnum():  # variant (de-DE-1996)
            region = region or part.upper()
    if not region and not script:
        region = "US"
    return "-".join(p for p in (language, script, region) if p)


def normalize_locale(value: str) -> str:
    """Canonical ``language[-Script][-REGION]`` (``ja_jp.UTF-8`` -> ``ja-JP``)."""

    cleaned = _clean_locale(value or "")
    if not cleaned:
        raise ValueError(f"invalid locale {value!r}; expected a tag like ja-JP")
    return cleaned


def system_timezone() -> str:
    """Best-effort host IANA timezone, falling back to ``UTC``.

    Linux/macOS expose it via the ``/etc/localtime`` symlink
    (``.../zoneinfo/Asia/Tokyo``); Windows via the registry's time zone key,
    mapped to an IANA name when we know it.
    """

    link = Path("/etc/localtime")
    for candidate in (_read_link(link), str(link.resolve())):
        match = re.search(r"zoneinfo/(.+)$", candidate or "")
        if match:
            name = match.group(1).strip()
            if _valid_timezone(name):
                return name
    if os.name == "nt":
        windows = _windows_timezone()
        if windows and _valid_timezone(_WINDOWS_TZ.get(windows, "")):
            return _WINDOWS_TZ[windows]
    try:
        from datetime import datetime

        key = getattr(datetime.now().astimezone().tzinfo, "key", None)
        if key and _valid_timezone(key):
            return key
    except Exception:
        pass
    return "UTC"


_WINDOWS_TZ = {
    "Tokyo Standard Time": "Asia/Tokyo",
    "Pacific Standard Time": "America/Los_Angeles",
    "Mountain Standard Time": "America/Denver",
    "Central Standard Time": "America/Chicago",
    "Eastern Standard Time": "America/New_York",
    "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Budapest",
    "E. Europe Standard Time": "Europe/Chisinau",
    "Russian Standard Time": "Europe/Moscow",
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "India Standard Time": "Asia/Kolkata",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "New Zealand Standard Time": "Pacific/Auckland",
    "Arab Standard Time": "Asia/Riyadh",
    "Arabian Standard Time": "Asia/Dubai",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Africa Standard Time": "Africa/Johannesburg",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Pacific Standard Time": "America/Bogota",
    "UTC": "UTC",
}


def _windows_timezone() -> Optional[str]:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as key:  # type: ignore[attr-defined]
            return str(winreg.QueryValueEx(key, "TimeZoneKeyName")[0])  # type: ignore[attr-defined]
    except Exception:
        return None


def _read_link(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def normalize_engine(value: str) -> str:
    key = (value or "").strip().lower()
    if key in {"chromium", "chrome", "chrome-beta", "cdp"}:
        return "chromium"
    if key in {"firefox", "ff", "gecko"}:
        return "firefox"
    if key == "auto":
        return "auto"
    raise ValueError(f"Unsupported engine {value!r}; use auto, chromium, or firefox")


def resolve_engines(value: str) -> list[str]:
    """Expand a CLI selector: ``both`` = chromium + firefox."""

    key = (value or "").strip().lower()
    if key == "both":
        return ["chromium", "firefox"]
    if key == "auto":
        return ["chromium"]
    return [normalize_engine(key)]


def route_engine(
    engine: str,
    *,
    os_name: Optional[str],
    host: Optional[str] = None,
) -> tuple[str, bool]:
    """Pick the concrete engine. Returns ``(engine, auto_switched)``.

    Cross-OS identities belong to Firefox: Chromium would keep the host GPU
    (WebGL/canvas) and leak the real OS.  ``auto`` therefore routes to
    Firefox, and an explicit ``chromium`` request is switched too (with a
    note in the result sources) instead of silently producing a broken
    fingerprint.
    """

    host_key = host or host_os()
    requested = normalize_os(os_name) if os_name else None
    cross_os = requested is not None and requested != host_key
    key = normalize_engine(engine)
    if key == "firefox":
        return "firefox", False
    if key == "chromium":
        return ("firefox", True) if cross_os else ("chromium", False)
    # auto
    return ("firefox", False) if cross_os else ("chromium", False)


def _proxy_server(proxy: Any) -> Optional[str]:
    if proxy is None:
        return None
    if isinstance(proxy, str):
        return proxy
    if isinstance(proxy, dict):
        server = str(proxy.get("server") or "")
        username = proxy.get("username")
        password = proxy.get("password")
        if server and username and "://" in server:
            scheme, rest = server.split("://", 1)
            userinfo = urllib.parse.quote(str(username), safe="")
            if password:
                userinfo += ":" + urllib.parse.quote(str(password), safe="")
            server = f"{scheme}://{userinfo}@{rest}"
        return server or None
    return None


def lookup_proxy_geo(
    proxy: Any,
    *,
    timeout: float = 5.0,
    _opener: Any = None,
) -> Optional[dict[str, Any]]:
    """Best-effort exit-IP geolocation through ``proxy`` (stdlib only).

    Returns ``{"country": "JP", "timezone": "Asia/Tokyo", ...}`` or ``None``
    on any failure (unsupported scheme such as SOCKS5, network error, bad
    payload).  Failure is never fatal: the browser just keeps the system
    locale/timezone.  SOCKS and authenticated proxies are looked up through
    browser's local forwarder, so they arrive here as plain HTTP proxies.
    """

    server = _proxy_server(proxy)
    if not server or not server.lower().startswith(("http://", "https://")):
        return None
    opener = _opener or urllib.request.build_opener(urllib.request.ProxyHandler({"http": server, "https": server}))
    return _query_geo(opener, timeout)


_GEO_SERVICES = (
    ("http://ip-api.com/json/?fields=status,country,countryCode,city,timezone,lat,lon,query", "ip-api"),
    ("https://ipinfo.io/json", "ipinfo"),
)


def _query_geo(opener: Any, timeout: float) -> Optional[dict[str, Any]]:
    for url, kind in _GEO_SERVICES:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "browser (geo lookup)", "Accept": "application/json"})
            with opener.open(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if kind == "ip-api" and payload.get("status") == "success":
            return {
                "country": str(payload.get("countryCode") or "").upper() or None,
                "timezone": str(payload.get("timezone") or "") or None,
                "city": payload.get("city"),
                "lat": payload.get("lat"),
                "lon": payload.get("lon"),
                "ip": payload.get("query"),
            }
        if kind == "ipinfo" and payload.get("timezone"):
            lat, _, lon = str(payload.get("loc") or "").partition(",")
            return {
                "country": str(payload.get("country") or "").upper() or None,
                "timezone": payload.get("timezone"),
                "city": payload.get("city"),
                "lat": float(lat) if lat else None,
                "lon": float(lon) if lon else None,
                "ip": payload.get("ip"),
            }
    return None


def lookup_ip_geo(
    proxy: Any = None,
    *,
    timeout: float = 4.0,
    max_age: float = 600.0,
    cache_key: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Geo of the address sites will actually see: the proxy exit, or this
    machine's own egress (a system VPN included) when there is no proxy.

    Cached on disk for ``max_age`` seconds (and failures for a minute, so an
    offline machine does not pay the lookup timeout on every launch).  Cache
    keys are hashes: proxy credentials must never be written to disk.
    """

    import hashlib

    from .browsers import cache_dir

    raw_key = cache_key or _proxy_server(proxy) or "direct"
    key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
    path = cache_dir() / "geo-cache.json"
    try:
        cache = json.loads(path.read_text())
    except (OSError, ValueError):
        cache = {}
    entry = cache.get(key) if isinstance(cache, dict) else None
    if isinstance(entry, dict):
        age = time.time() - float(entry.get("at", 0))
        ttl = max_age if entry.get("geo") else min(60.0, max_age)
        if age < ttl:
            return entry.get("geo")
    if proxy:
        geo = lookup_proxy_geo(proxy, timeout=timeout)
    else:
        geo = _query_geo(urllib.request.build_opener(), timeout)
    if isinstance(cache, dict):
        cache[key] = {"at": time.time(), "geo": geo}
        _write_private_json(path, cache)
    return geo


def _write_private_json(path: Path, payload: Any) -> None:
    """Atomic, 0600, no secrets left behind on a crash."""

    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def locale_for_country(country: Optional[str]) -> Optional[str]:
    if not country:
        return None
    return _COUNTRY_LOCALE.get(country.upper())


@dataclass
class ResolvedIdentity:
    """The fully-resolved identity handed to an engine at launch."""

    engine: str
    os: str
    locale: str
    timezone: str
    languages: tuple[str, ...]
    geoip: bool = False
    geo: Optional[dict[str, Any]] = None
    auto_switched: bool = False
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def locale_overridden(self) -> bool:
        """True when the locale must be spoofed (it did not come from the host).

        A hand-built identity (no ``sources``) is treated as overridden: the
        caller asked for that identity explicitly, so it must be applied.
        """

        return self.sources.get("locale", "explicit") != "system"

    @property
    def timezone_overridden(self) -> bool:
        return self.sources.get("timezone", "explicit") != "system"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["languages"] = list(self.languages)
        return data


def resolve_identity(
    engine: str = "auto",
    *,
    os: Optional[str] = None,
    locale: Optional[str] = None,
    timezone: Optional[str] = None,
    proxy: Any = None,
    geoip: Optional[bool] = None,
    host: Optional[str] = None,
    _geo_lookup: Any = None,
) -> ResolvedIdentity:
    """Resolve engine/os/locale/timezone automatically (see module docstring).

    ``geoip=None`` (default) looks up the exit IP — through the proxy, or
    this machine's own egress (e.g. a system VPN) when there is none — and
    makes the timezone follow it.  With a proxy the locale follows the exit
    country too; without one the user's own language is kept.
    ``geoip=False`` keeps the pure host identity.  ``_geo_lookup`` is
    injectable for tests; production uses :func:`lookup_ip_geo`.
    """

    host_key = host or host_os()
    sources: dict[str, str] = {}

    concrete, switched = route_engine(engine, os_name=os, host=host_key)
    if switched:
        sources["engine"] = f"auto-switched chromium->firefox (cross-OS os={os!r} on host={host_key!r})"

    resolved_os = normalize_os(os) if os else host_key
    sources.setdefault("os", "explicit" if os else "host")

    use_geoip = geoip is not False and not (locale and timezone)
    geo: Optional[dict[str, Any]] = None
    if use_geoip:
        lookup = _geo_lookup or lookup_ip_geo
        try:
            geo = lookup(proxy)
        except Exception:
            geo = None
    via = "proxy" if proxy else "egress"

    if locale:
        resolved_locale = normalize_locale(locale)
        sources["locale"] = "explicit"
    elif proxy and geo and locale_for_country(geo.get("country")):
        resolved_locale = locale_for_country(geo.get("country")) or "en-US"
        sources["locale"] = f"proxy-geo country={geo.get('country')}"
    else:
        resolved_locale = system_locale()
        sources["locale"] = "system"

    system_tz = system_timezone()
    if timezone:
        if not _valid_timezone(timezone):
            raise ValueError(f"invalid timezone {timezone!r}; expected an IANA name like Asia/Tokyo")
        resolved_tz = timezone
        sources["timezone"] = "explicit"
    elif geo and geo.get("timezone") and _valid_timezone(str(geo["timezone"])) and str(geo["timezone"]) != system_tz:
        resolved_tz = str(geo["timezone"])
        sources["timezone"] = f"{via}-geo ip={geo.get('ip')} country={geo.get('country')}"
    else:
        resolved_tz = system_tz
        sources["timezone"] = "system"

    languages = accept_languages(resolved_locale)

    return ResolvedIdentity(
        engine=concrete,
        os=resolved_os,
        locale=resolved_locale,
        timezone=resolved_tz,
        languages=languages,
        geoip=bool(geo),
        geo=geo,
        auto_switched=switched,
        sources=sources,
    )


@dataclass(frozen=True)
class HostScreen:
    """The real primary display, in CSS pixels (what ``screen.*`` reports)."""

    width: int = 1920
    height: int = 1080
    avail_left: int = 0
    avail_top: int = 0
    avail_width: int = 1920
    avail_height: int = 1040
    dpr: float = 1.0
    color_depth: int = 24

    @property
    def avail_insets(self) -> tuple[int, int, int, int]:
        """(top, right, bottom, left) work-area insets."""

        bottom = self.height - self.avail_top - self.avail_height
        right = self.width - self.avail_left - self.avail_width
        return self.avail_top, right, bottom, self.avail_left


_JXA_SCREEN = (
    'ObjC.import("AppKit"); const s = $.NSScreen.mainScreen; const f = s.frame, v = s.visibleFrame;'
    "JSON.stringify({w: f.size.width, h: f.size.height, vx: v.origin.x, vy: v.origin.y, vw: v.size.width,"
    " vh: v.size.height, scale: s.backingScaleFactor, p3: s.canRepresentDisplayGamut(2)})"
)


def host_screen(*, max_age: float = 86400.0) -> HostScreen:
    """Primary display geometry (cached on disk), used to make headless look like this machine."""

    from .browsers import cache_dir

    path = cache_dir() / "host-screen.json"
    try:
        if time.time() - path.stat().st_mtime < max_age:
            return HostScreen(**json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        pass
    screen = _probe_screen()
    _write_private_json(path, asdict(screen))
    return screen


def _probe_screen() -> HostScreen:
    try:
        if sys.platform == "darwin":
            raw = subprocess.run(["osascript", "-l", "JavaScript", "-e", _JXA_SCREEN], capture_output=True, text=True, timeout=10).stdout
            d = json.loads(raw)
            w, h = int(d["w"]), int(d["h"])
            vx, vy, vw, vh = int(d["vx"]), int(d["vy"]), int(d["vw"]), int(d["vh"])
            # AppKit's origin is bottom-left; the web's is top-left.
            top = h - vy - vh
            return HostScreen(w, h, vx, top, vw, vh, float(d["scale"]), 30 if d.get("p3") else 24)
        if os.name == "nt":
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            try:
                dpr = user32.GetDpiForSystem() / 96.0
            except Exception:
                dpr = 1.0

            class RECT(ctypes.Structure):
                _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

            rect = RECT()
            user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)
            w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            return HostScreen(w, h, rect.l, rect.t, rect.r - rect.l, rect.b - rect.t, dpr, 24)
        if os.environ.get("DISPLAY"):
            raw = subprocess.run(["xrandr", "--current"], capture_output=True, text=True, timeout=5).stdout
            match = re.search(r"current (\d+) x (\d+)", raw)
            if match:
                w, h = int(match.group(1)), int(match.group(2))
                return HostScreen(w, h, 0, 0, w, h - 40, 1.0, 24)
    except Exception:
        pass
    return HostScreen()


IDENTITY_FILENAME = ".browser-identity.json"


def save_identity(
    profile: Path,
    resolved: ResolvedIdentity,
    *,
    captured: Optional[dict[str, Any]] = None,
) -> Path:
    """Persist the resolved (and captured, if any) identity next to the profile.

    Kept inside the profile dir with ``0600`` permissions: profiles hold
    cookies/logins, so the sidecar is treated as secret material too.  The
    file is for reporting/debugging and stability checks — Chromium
    re-captures the real UA at launch when a locale/timezone delta is needed,
    so a Chrome upgrade never leaves a stale version behind.
    """

    path = Path(profile) / IDENTITY_FILENAME
    payload: dict[str, Any] = {"resolved": resolved.to_dict()}
    if captured:
        payload["captured"] = captured
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        path.chmod(0o600)
    except OSError:
        pass
    return path
