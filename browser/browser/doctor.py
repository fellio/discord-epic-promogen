"""Environment doctor for browser (no third-party packages involved)."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from .browsers import cache_dir, find_chromium, find_firefox


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str


def _check_display() -> Check:
    if sys.platform == "darwin" or os.name == "nt":
        return Check("display", "ok", "desktop session (headful available; headless is the default)")
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return Check("display", "ok", f"DISPLAY={os.environ.get('DISPLAY')!r}")
    return Check("display", "ok", "no display: use the default headless mode (or xvfb-run for headful)")


def _dir_size_mb(path: Path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total / 1e6


def collect_checks() -> list[Check]:
    checks: list[Check] = []
    py = sys.version_info
    checks.append(Check("python", "ok" if py >= (3, 10) else "fail", platform.python_version() + ("" if py >= (3, 10) else " (need >=3.10)")))
    checks.append(Check("os", "ok", f"{platform.system()} {platform.release()} ({platform.machine()})"))
    package = Path(__file__).resolve().parent
    checks.append(Check("browser", "ok", f"{package} ({_dir_size_mb(package):.2f} MB, stdlib only)"))

    try:
        chromium = find_chromium()
    except FileNotFoundError as exc:
        chromium, detail = None, str(exc)
    else:
        detail = "not found: install Google Chrome or run `browser install chromium`"
    if chromium:
        flavor = "" if chromium.flavor == "chrome" else f" [{chromium.flavor}: branded Chrome is the better fingerprint]"
        checks.append(Check("chromium", "ok" if chromium.flavor in ("chrome", "edge") else "warn",
                            f"{chromium.path} {chromium.version} ({chromium.source}){flavor}"))
    else:
        checks.append(Check("chromium", "fail", detail))

    try:
        firefox = find_firefox()
    except FileNotFoundError as exc:
        firefox, detail = None, str(exc)
    else:
        detail = "not found: run `browser install firefox` (or it downloads on first use)"
    checks.append(Check("firefox", "ok" if firefox else "warn", f"{firefox.path} {firefox.version} ({firefox.source})" if firefox else detail))

    root = cache_dir()
    checks.append(Check("cache", "ok", f"{root} ({_dir_size_mb(root):.0f} MB)" if root.is_dir() else f"{root} (empty)"))
    try:
        from .resolve import host_screen, resolve_identity

        screen = host_screen()
        checks.append(Check("host_screen", "ok", f"{screen.width}x{screen.height} @{screen.dpr}x depth {screen.color_depth} (used for headless)"))
        identity = resolve_identity()
        checks.append(Check("identity", "ok", f"locale={identity.locale} timezone={identity.timezone} ({identity.sources})"))
    except Exception as exc:
        checks.append(Check("identity", "warn", f"could not resolve: {exc}"))
    checks.append(_check_display())
    try:
        free_gb = shutil.disk_usage(Path.home()).free / (1024**3)
        checks.append(Check("disk", "ok" if free_gb >= 2 else "warn", f"{free_gb:.1f} GiB free"))
    except Exception as exc:
        checks.append(Check("disk", "warn", f"could not read disk usage: {exc}"))
    return checks


def run_doctor(*, json_output: bool = False) -> int:
    checks = collect_checks()
    failed = [c for c in checks if c.status == "fail"]
    if json_output:
        print(json.dumps({"ok": not failed, "checks": [asdict(c) for c in checks]}, ensure_ascii=False, indent=2))
        return 0 if not failed else 1
    print("browser - doctor")
    print("=" * 42)
    for item in checks:
        label = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[item.status]
        print(f"[{label}] {item.name}: {item.detail}")
    print("-" * 42)
    warned = [c for c in checks if c.status == "warn"]
    print(f"Summary: {len(checks) - len(failed) - len(warned)} ok, {len(warned)} warn, {len(failed)} fail")
    return 0 if not failed else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check the browser environment")
    parser.add_argument("--json", action="store_true")
    return run_doctor(json_output=parser.parse_args(argv).json)


if __name__ == "__main__":
    raise SystemExit(main())
