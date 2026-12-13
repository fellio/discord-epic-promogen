#!/usr/bin/env python3
"""One-shot entry point: 10 accounts, 3 threads, everything wired.

This is the non-interactive "main" version of manual_register.py:

    python3 main.py

- NoneCap hCaptcha extension: loaded automatically (extensions/nonecap).
- cfsolve (Cloudflare): built binary under tools/cfsolve, exported below.
- Proxy: EPIC_PROXY from .env when set, else direct.
- Outputs (under data/): accounts.jsonl, promo.txt (promo links),
  accounts.txt (mail:password:mail_token).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFSOLVE = ROOT / "tools" / "cfsolve"
CFSOLVE_BIN = next((p for p in (CFSOLVE / "bin" / "challenge",
                               CFSOLVE / "target" / "release" / "challenge") if p.is_file()),
                   CFSOLVE / "bin" / "challenge")
CFSOLVE_PROFILE = CFSOLVE / "profiles" / "safari-26-ios.json"

COUNT = 10
THREADS = 3


def main() -> int:
    if not CFSOLVE_BIN.is_file():
        print(f"error: cfsolve not found at {CFSOLVE_BIN}\n"
              f"  build it: cd {CFSOLVE} && cargo build --release --bin challenge",
              file=sys.stderr)
        return 2
    os.environ.setdefault("CFSOLVE_BIN", str(CFSOLVE_BIN))
    os.environ.setdefault("CFSOLVE_PROFILE", str(CFSOLVE_PROFILE))
    os.environ.setdefault("CFSOLVE_DIR", str(CFSOLVE))

    sys.path.insert(0, str(ROOT / "src"))
    import batch_register

    return batch_register.main(["--count", str(COUNT), "--threads", str(THREADS)])


if __name__ == "__main__":
    raise SystemExit(main())
