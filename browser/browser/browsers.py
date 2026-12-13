"""Find (and, if needed, fetch) the browser engines browser drives.

browser ships no browser of its own: it drives an *unmodified* engine over
its native protocol.  An already-installed Google Chrome is the default,
because a branded, user-installed Chrome is both the most common real-world
fingerprint and costs zero extra disk.  Firefox is used from the system when
present, otherwise an official Mozilla build is downloaded once into the
browser cache (``browser install firefox``).

Overrides: ``BROWSER_CHROMIUM=/path/to/chrome`` and
``BROWSER_FIREFOX=/path/to/firefox``; ``BROWSER_CACHE`` moves the cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

_FIREFOX_PRODUCT = "https://download.mozilla.org/?product=firefox-latest-ssl&os={os}&lang={lang}"
_CFT_INDEX = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"


@dataclass(frozen=True)
class BrowserBinary:
    engine: str  # chromium | firefox
    path: Path
    flavor: str  # chrome | chromium | edge | chrome-for-testing | firefox
    source: str  # env | system | browser-cache | playwright-cache

    @property
    def version(self) -> str:
        return binary_version(self.path)


def cache_dir() -> Path:
    override = os.environ.get("BROWSER_CACHE")
    if override:
        root = Path(override).expanduser()
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Caches" / "browser"
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "browser"
    else:
        root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "browser"
    return root


def _first(paths: Iterable[Path]) -> Optional[Path]:
    for path in paths:
        if path and path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def _mac_apps(*names: str) -> list[Path]:
    roots = [Path("/Applications"), Path.home() / "Applications"]
    return [root / app / "Contents" / "MacOS" / exe for root in roots for app, exe in (n.split(":") for n in names)]


def _system_chromium() -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    if sys.platform == "darwin":
        for spec, flavor in (
            ("Google Chrome.app:Google Chrome", "chrome"),
            ("Chromium.app:Chromium", "chromium"),
            ("Google Chrome Beta.app:Google Chrome Beta", "chrome"),
            ("Google Chrome Dev.app:Google Chrome Dev", "chrome"),
            ("Google Chrome Canary.app:Google Chrome Canary", "chrome"),
            ("Microsoft Edge.app:Microsoft Edge", "edge"),
        ):
            path = _first(_mac_apps(spec))
            if path:
                found.append((path, flavor))
    elif os.name == "nt":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for sub, flavor in (
            (r"Google\Chrome\Application\chrome.exe", "chrome"),
            (r"Chromium\Application\chrome.exe", "chromium"),
            (r"Microsoft\Edge\Application\msedge.exe", "edge"),
        ):
            path = _first(Path(root) / sub for root in roots if root)
            if path:
                found.append((path, flavor))
    else:
        for name, flavor in (
            ("google-chrome-stable", "chrome"),
            ("google-chrome", "chrome"),
            ("chromium", "chromium"),
            ("chromium-browser", "chromium"),
            ("microsoft-edge", "edge"),
        ):
            which = shutil.which(name)
            if which:
                found.append((Path(which), flavor))
        path = _first([Path("/opt/google/chrome/chrome")])
        if path:
            found.append((path, "chrome"))
    return found


def _cached(engine: str) -> list[Path]:
    root = cache_dir()
    if not root.is_dir():
        return []
    prefix = "firefox-" if engine == "firefox" else "chrome-"
    dirs = sorted((p for p in root.iterdir() if p.is_dir() and p.name.startswith(prefix)), key=_version_key, reverse=True)
    out: list[Path] = []
    for folder in dirs:
        if engine == "firefox":
            candidates = [folder / "Firefox.app/Contents/MacOS/firefox", folder / "firefox/firefox", folder / "firefox" / "firefox.exe"]
        else:
            candidates = [
                *folder.glob("chrome-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
                *folder.glob("chrome-*/chrome"),
                *folder.glob("chrome-*/chrome.exe"),
            ]
        path = _first(candidates)
        if path:
            out.append(path)
    return out


def _playwright_chromium() -> list[Path]:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override and override != "0":
        root = Path(override).expanduser()
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Caches" / "ms-playwright"
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ms-playwright"
    else:
        root = Path.home() / ".cache" / "ms-playwright"
    if not root.is_dir():
        return []
    dirs = sorted(root.glob("chromium-*"), key=_version_key, reverse=True)
    out = []
    for folder in dirs:
        path = _first(
            [
                *folder.glob("chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
                *folder.glob("chrome-mac*/Chromium.app/Contents/MacOS/Chromium"),
                *folder.glob("chrome-linux*/chrome"),
                *folder.glob("chrome-win*/chrome.exe"),
            ]
        )
        if path:
            out.append(path)
    return out


def _version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", path.name)) or (0,)


def find_chromium(explicit: Optional[str | Path] = None) -> Optional[BrowserBinary]:
    """Best Chromium-family executable: env > system Chrome > cache > Playwright cache."""

    for value, source in ((explicit, "explicit"), (os.environ.get("BROWSER_CHROMIUM"), "env")):
        if value:
            path = Path(value).expanduser()
            if path.is_dir() and path.suffix == ".app":
                path = _first((path / "Contents" / "MacOS").glob("*")) or path
            if path.is_file():
                return BrowserBinary("chromium", path, _flavor_from_path(path), source)
            raise FileNotFoundError(f"Chromium executable not found: {path}")
    system = _system_chromium()
    if system:
        path, flavor = system[0]
        return BrowserBinary("chromium", path, flavor, "system")
    for path in _cached("chromium"):
        return BrowserBinary("chromium", path, "chrome-for-testing", "browser-cache")
    for path in _playwright_chromium():
        return BrowserBinary("chromium", path, _flavor_from_path(path), "playwright-cache")
    return None


def find_firefox(explicit: Optional[str | Path] = None) -> Optional[BrowserBinary]:
    """Firefox executable: env > system Firefox > browser cache."""

    for value, source in ((explicit, "explicit"), (os.environ.get("BROWSER_FIREFOX"), "env")):
        if value:
            path = Path(value).expanduser()
            if path.is_dir() and path.suffix == ".app":
                path = path / "Contents" / "MacOS" / "firefox"
            if path.is_file():
                return BrowserBinary("firefox", path, "firefox", source)
            raise FileNotFoundError(f"Firefox executable not found: {path}")
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates = _mac_apps("Firefox.app:firefox")
    elif os.name == "nt":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)")]
        candidates = [Path(r) / "Mozilla Firefox" / "firefox.exe" for r in roots if r]
    else:
        for name in ("firefox", "firefox-esr"):
            which = shutil.which(name)
            # Snap's /usr/bin/firefox wrapper cannot use profiles outside ~/snap.
            if which and "/snap/" not in os.path.realpath(which):
                candidates.append(Path(which))
    path = _first(candidates)
    if path:
        return BrowserBinary("firefox", path, "firefox", "system")
    for path in _cached("firefox"):
        return BrowserBinary("firefox", path, "firefox", "browser-cache")
    return None


def _flavor_from_path(path: Path) -> str:
    text = str(path).lower()
    if "for testing" in text:
        return "chrome-for-testing"
    if "edge" in text:
        return "edge"
    if "chromium" in text:
        return "chromium"
    return "chrome"


def binary_version(path: Path) -> str:
    """Version without launching the browser when the bundle metadata allows it."""

    app = next((p for p in path.parents if p.suffix == ".app"), None)
    if app is not None:
        try:
            with open(app / "Contents" / "Info.plist", "rb") as handle:
                return str(plistlib.load(handle).get("CFBundleShortVersionString") or "")
        except Exception:
            pass
    ini = path.parent / "application.ini"
    if ini.is_file():
        match = re.search(r"^Version=(.+)$", ini.read_text(errors="ignore"), re.M)
        if match:
            return match.group(1).strip()
    try:
        out = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=15).stdout
    except Exception:
        return ""
    match = re.search(r"(\d+(?:\.\d+)+)", out)
    return match.group(1) if match else ""


def _download(
    url: str,
    target: Path,
    progress: Optional[Callable[[int, int], None]] = None,
    *,
    expected_size: Optional[int] = None,
    sha512: Optional[str] = None,
) -> str:
    """Stream ``url`` to ``target``, resuming a partial ``.part`` when the server allows it.

    The file only becomes ``target`` once its size (and, when known, its
    SHA-512) matches, so a truncated download can never be reused as if it
    were complete.
    """

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    offset = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": "browser-installer"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        final = response.geturl()
        resumed = response.status == 206 and offset > 0
        if not resumed:
            offset = 0
        total = int(response.headers.get("Content-Length") or 0) + offset
        done = offset
        with open(part, "ab" if resumed else "wb") as handle:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    size = part.stat().st_size
    wanted = expected_size or (total if total else None)
    if wanted and size != wanted:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"download of {url} is incomplete ({size} of {wanted} bytes); retry")
    if sha512:
        digest = hashlib.sha512()
        with open(part, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest().lower() != sha512.lower():
            part.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-512 mismatch for {url}; the download was discarded")
    part.replace(target)
    return final


def _remote_size(url: str) -> Optional[int]:
    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "browser-installer"})
        with urllib.request.urlopen(request, timeout=30) as response:
            value = response.headers.get("Content-Length")
            return int(value) if value else None
    except Exception:
        return None


def _sha512sums(version: str, lang: str) -> dict[str, str]:
    """Mozilla publishes SHA512SUMS next to every release build."""

    url = f"https://download-installer.cdn.mozilla.net/pub/firefox/releases/{version}/SHA512SUMS"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "browser-installer"}), timeout=30) as response:
            text = response.read().decode("utf-8", "replace")
    except Exception:
        return {}
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0]
    return sums


def _resolve_redirect(url: str) -> str:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "browser-installer"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.geturl()


def _print_progress(done: int, total: int) -> None:
    if not total:
        return
    if sys.stderr.isatty():
        sys.stderr.write(f"\r  {done / 1e6:6.1f} / {total / 1e6:.1f} MB" + ("\n" if done >= total else ""))
    elif done >= total or (done * 4 // total) != ((done - (1 << 20)) * 4 // total):
        sys.stderr.write(f"  {done * 100 // total}% of {total / 1e6:.0f} MB\n")
    sys.stderr.flush()


def mozilla_lang(locale: str, *, mac: bool = sys.platform == "darwin") -> str:
    """Mozilla build locale for a BCP 47 tag (``ja-AE`` -> ``ja-JP-mac`` on macOS).

    Only locales Mozilla actually publishes are returned; Hong Kong maps to
    the Traditional Chinese build (``zh-TW``) and Latin-American Spanish to
    ``es-MX``.
    """

    language, _, region = locale.replace("_", "-").partition("-")
    language, region = language.lower(), region.upper()
    if language == "ja":
        return "ja-JP-mac" if mac else "ja"
    if language == "zh":
        return "zh-TW" if region in ("TW", "HK", "MO") else "zh-CN"
    if language in ("en", "pt", "es"):
        regional = {"en": ("GB", "CA"), "pt": ("PT",), "es": ("AR", "CL", "MX")}[language]
        default = {"en": "US", "pt": "BR", "es": "ES"}[language]
        if language == "es" and region in ("419", "LA"):
            return "es-MX"
        return f"{language}-{region if region in regional else default}"
    if language in ("sv", "ga", "hy", "nn", "nb", "pa", "gu", "hi", "bn", "ne"):
        return {"sv": "sv-SE", "ga": "ga-IE", "hy": "hy-AM", "nn": "nn-NO", "nb": "nb-NO", "pa": "pa-IN",
                "gu": "gu-IN", "hi": "hi-IN", "bn": "bn", "ne": "ne-NP"}[language]
    return language or "en-US"


def install_firefox(*, lang: Optional[str] = None, force: bool = False, quiet: bool = False) -> BrowserBinary:
    """Download the latest official Firefox release into the browser cache.

    The default is the en-US build on purpose: localized macOS builds put a
    localized OS version into the ANGLE renderer string, which Firefox then
    fails to sanitize ("Generic Renderer").  The identity's language is
    applied natively at launch instead (Intl + navigator.languages +
    Accept-Language together).  ``lang`` accepts Mozilla codes or BCP 47 tags.
    """

    os_key = {"darwin": "osx", "win32": "win64"}.get(sys.platform, "linux64-aarch64" if platform.machine() in ("aarch64", "arm64") else "linux64")
    if os_key == "win64":
        raise RuntimeError("Install Firefox from https://www.mozilla.org/firefox/ ; browser will find it automatically.")
    lang = (lang or "en-US").strip() or "en-US"
    if lang != "en-US" and "mac" not in lang:
        lang = mozilla_lang(lang, mac=os_key == "osx")
    try:
        final = _resolve_redirect(_FIREFOX_PRODUCT.format(os=os_key, lang=lang))
    except Exception:
        lang = "en-US"
        final = _resolve_redirect(_FIREFOX_PRODUCT.format(os=os_key, lang=lang))
    match = re.search(r"/releases/([^/]+)/", final)
    version = match.group(1) if match else "latest"
    dest = cache_dir() / f"firefox-{version}"
    marker = dest / ".browser-lang"
    if not force and marker.is_file() and marker.read_text().strip() == lang:
        existing = find_firefox_in(dest)
        if existing:
            return BrowserBinary("firefox", existing, "firefox", "browser-cache")
    suffix = Path(urllib.request.url2pathname(final.rsplit("/", 1)[-1])).suffix or ".bin"
    archive = cache_dir() / "downloads" / f"Firefox-{version}-{lang}{suffix}"
    if not archive.is_file():
        if not quiet:
            print(f"Downloading Firefox {version} ({lang}) ...", file=sys.stderr)
        sums = _sha512sums(version, lang)
        expected = sums.get(archive.name) or sums.get(urllib.request.url2pathname(final.rsplit("/", 1)[-1]))
        _download(final, archive, None if quiet else _print_progress, sha512=expected)
    tmp = Path(tempfile.mkdtemp(prefix="browser-ff-", dir=cache_dir()))
    try:
        if suffix == ".dmg":
            mount = tmp / "mnt"
            mount.mkdir()
            subprocess.run(
                ["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-quiet", "-mountpoint", str(mount), str(archive)],
                check=True,
            )
            try:
                app = next(mount.glob("*.app"))
                # Keep only this machine's slice of the universal binary (~half the disk).
                arch = ["--arch", platform.machine()] if platform.machine() in ("arm64", "x86_64") else []
                subprocess.run(["ditto", *arch, str(app), str(tmp / "out" / "Firefox.app")], check=True)
            finally:
                subprocess.run(["hdiutil", "detach", "-quiet", str(mount)], check=False)
        else:
            _safe_extract(archive, tmp / "out")
        if dest.exists():
            shutil.rmtree(dest)
        (tmp / "out").rename(dest)
        marker.write_text(lang)
        archive.unlink()  # the installer image is dead weight once unpacked
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    found = find_firefox_in(dest)
    if not found:
        raise RuntimeError(f"Firefox install at {dest} looks incomplete")
    return BrowserBinary("firefox", found, "firefox", "browser-cache")


def _safe_extract(archive: Path, target: Path) -> None:
    """Extract a tarball without ever writing outside ``target`` (old Pythons lack ``filter="tar"``)."""

    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            destination = (target / member.name).resolve()
            if root not in destination.parents and destination != root:
                raise RuntimeError(f"refusing to extract {member.name!r} outside {target}")
            if member.issym() or member.islnk():
                link = (destination.parent / member.linkname).resolve()
                if root not in link.parents and link != root:
                    raise RuntimeError(f"refusing to extract link {member.name!r} outside {target}")
        if hasattr(tarfile, "tar_filter"):
            tar.extractall(target, filter="tar")
        else:
            tar.extractall(target)


def find_firefox_in(folder: Path) -> Optional[Path]:
    return _first([folder / "Firefox.app/Contents/MacOS/firefox", folder / "firefox/firefox"])


def install_chromium(*, quiet: bool = False) -> BrowserBinary:
    """Download Chrome for Testing (stable) when no Chrome is installed."""

    machine = platform.machine().lower()
    if sys.platform == "darwin":
        key = "mac-arm64" if machine == "arm64" else "mac-x64"
    elif os.name == "nt":
        key = "win64"
    else:
        key = "linux64"
    with urllib.request.urlopen(_CFT_INDEX, timeout=30) as response:
        index = json.load(response)
    stable = index["channels"]["Stable"]
    url = next(item["url"] for item in stable["downloads"]["chrome"] if item["platform"] == key)
    dest = cache_dir() / f"chrome-{stable['version']}"
    existing = [p for p in _cached("chromium") if dest in p.parents]
    if existing:
        return BrowserBinary("chromium", existing[0], "chrome-for-testing", "browser-cache")
    archive = cache_dir() / "downloads" / f"chrome-{stable['version']}-{key}.zip"
    if not archive.is_file():
        if not quiet:
            print(f"Downloading Chrome for Testing {stable['version']} ...", file=sys.stderr)
        _download(url, archive, None if quiet else _print_progress, expected_size=_remote_size(url))
    with zipfile.ZipFile(archive) as bundle:
        broken = bundle.testzip()
        if broken:
            archive.unlink(missing_ok=True)
            raise RuntimeError(f"Chrome for Testing archive is corrupt at {broken}; the download was discarded")
    dest.mkdir(parents=True, exist_ok=True)
    # zipfile drops symlinks/exec bits that .app bundles rely on.
    if os.name == "nt":
        shutil.unpack_archive(str(archive), str(dest))
    else:
        tool = ["ditto", "-x", "-k", str(archive), str(dest)] if sys.platform == "darwin" else ["unzip", "-q", "-o", str(archive), "-d", str(dest)]
        subprocess.run(tool, check=True)
    found = [p for p in _cached("chromium") if dest in p.parents]
    if not found:
        raise RuntimeError(f"Chrome for Testing install at {dest} looks incomplete")
    return BrowserBinary("chromium", found[0], "chrome-for-testing", "browser-cache")
