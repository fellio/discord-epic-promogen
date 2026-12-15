#!/usr/bin/env python3
"""GitHub Actions entry point for manual_register24.

Reads configuration from environment variables, overrides the hardcoded
settings in manual_register24 *before* calling its main(), and supports both
repository layouts:

* main repo: core modules live at the repository root
* public share repo: core modules live under src/

The runner leaves data/ and logs/ at the repository root in both layouts.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _configure_paths() -> None:
    """Put src/ and the repository root on sys.path (src/ takes precedence)."""
    for path in reversed((ROOT / "src", ROOT)):
        if path.is_dir():
            entry = str(path)
            if entry not in sys.path:
                sys.path.insert(0, entry)


def _configure_bundles() -> None:
    """Expose the bundled browser package and NoneCap extension if present."""
    if not os.environ.get("BP_BLOWSER_DIR", "").strip():
        for candidate in (ROOT / "blowser", ROOT / "hf_space" / "blowser"):
            if (candidate / "blowser" / "__init__.py").is_file():
                os.environ["BP_BLOWSER_DIR"] = str(candidate)
                break
    if not os.environ.get("BP_BROWSER_DIR", "").strip():
        for candidate in (ROOT / "browser", ROOT / "src" / "browser"):
            if (candidate / "browser" / "__init__.py").is_file():
                os.environ["BP_BROWSER_DIR"] = str(candidate)
                break
    if not os.environ.get("EPIC_NONECAP_EXT", "").strip():
        for candidate in (ROOT / "extensions" / "nonecap",
                          ROOT / "src" / "extensions" / "nonecap"):
            if (candidate / "manifest.json").is_file():
                os.environ["EPIC_NONECAP_EXT"] = str(candidate)
                break


def _env(name: str) -> str:
    """Return a stripped env value; drop empty values so module defaults apply."""
    value = os.environ.get(name, "").strip()
    if not value:
        os.environ.pop(name, None)
    return value


def _apply_env(m) -> None:
    """Override manual_register24 constants from GitHub Secrets/Vars."""
    proxy = _env("EPIC_PROXY")
    if proxy:
        m.PROXY = proxy

    webhook = _env("WEBHOOK_URL")
    if webhook:
        m.WEBHOOK_URL = webhook

    promo_webhook = _env("PROMO_WEBHOOK_URL")
    if promo_webhook:
        m.PROMO_WEBHOOK_URL = promo_webhook

    nonecap_key = _env("NONECAP_USER_KEY")
    if nonecap_key:
        m.NONECAP_USER_KEY = nonecap_key

    temp_mail = _env("TEMPMAIL_BASE")
    if temp_mail:
        m.MAIL_BASE = temp_mail

    urgen_url = _env("URGEN_WORKER_URL")
    if urgen_url:
        m.URGEN_WORKER_URL = urgen_url

    urgen_secret = _env("URGEN_WORKER_SECRET")
    if urgen_secret:
        m.URGEN_WORKER_SECRET = urgen_secret

    country = _env("EPIC_COUNTRY")
    if country:
        m.COUNTRY = country

    parallel = _env("PARALLEL")
    if parallel:
        try:
            value = int(parallel)
            if value < 1:
                raise ValueError
        except ValueError:
            print(f"warning: ignoring invalid PARALLEL={parallel!r}",
                  file=sys.stderr, flush=True)
        else:
            m.PARALLEL = value

    source = _env("PROXY_SOURCE")
    if source:
        m.PROXY_SOURCE = source


def _require_browser() -> None:
    """Fail fast when no bundled browser package is available."""
    for env in ("BP_BROWSER_DIR", "BP_BLOWSER_DIR"):
        directory = os.environ.get(env, "").strip()
        if directory and Path(directory).is_dir():
            return
    print("ERROR: no browser package found (expected browser/ or blowser/ "
          "in the repo, or BP_BROWSER_DIR / BP_BLOWSER_DIR set)", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    _configure_paths()
    _configure_bundles()
    _require_browser()
    import manual_register24 as m

    _apply_env(m)
    # Keep data/ and logs/ at the repository root even when modules live in src/.
    m.ROOT = ROOT
    return m.main()


if __name__ == "__main__":
    raise SystemExit(main())
