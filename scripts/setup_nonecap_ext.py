#!/usr/bin/env python3
"""Fetch/refresh the bundled NoneCap hCaptcha solver extension.

Source (Chrome Web Store):
  https://chromewebstore.google.com/detail/hcaptcha-solver-by-noneca/kahepbmokpbbkfognbmimpmnlfibcolf

The CRX is downloaded from Google's update service, unpacked into
extensions/nonecap, and nc_seed.js is added as a content script so a fresh
install starts with auto-solve on (fast style, no overlay). browser loads it
with --load-extension (see capture_captcha._nonecap_args).

    python3 setup_nonecap_ext.py
"""
from __future__ import annotations

import io
import json
import struct
import urllib.request
import zipfile
from pathlib import Path

EXT_ID = "kahepbmokpbbkfognbmimpmnlfibcolf"
CRX_URL = ("https://clients2.google.com/service/update2/crx?response=redirect"
           f"&prodversion=140.0&acceptformat=crx2,crx3&x=id%3D{EXT_ID}%26uc")
ROOT = Path(__file__).resolve().parent.parent / "extensions"
DEST = ROOT / "nonecap"

SEED = """// Seed NoneCap settings on first run: auto-solve on, fast style, no overlay.
// Only fills in what is missing so a user's own settings are never overwritten.
(() => {
  try {
    chrome.storage.local.get(["settings"], (cur) => {
      const s = (cur && cur.settings) || {};
      chrome.storage.local.set({
        settings: Object.assign(
          { autoSolve: true, style: "fast", showOverlay: false },
          s,
        ),
        firstRunSeen: true,
        noticeSeen: true,
      });
    });
  } catch (e) { /* not an extension context */ }
})();
"""


def main() -> int:
    print(f"downloading CRX for {EXT_ID} ...")
    with urllib.request.urlopen(CRX_URL, timeout=60) as resp:
        data = resp.read()
    if data[:4] != b"Cr24":
        raise SystemExit(f"not a CRX: {data[:8]!r}")
    version = struct.unpack("<I", data[4:8])[0]
    if version == 3:
        header_len = struct.unpack("<I", data[8:12])[0]
        zip_bytes = data[12 + header_len:]
    else:
        pubkey_len, sig_len = struct.unpack("<II", data[8:16])
        zip_bytes = data[16 + pubkey_len + sig_len:]
    DEST.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        zf.extractall(DEST)
    manifest_path = DEST / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    (DEST / "nc_seed.js").write_text(SEED)
    scripts = [{"matches": ["<all_urls>"], "js": ["nc_seed.js"], "run_at": "document_start"}]
    manifest["content_scripts"] = scripts + [
        cs for cs in manifest.get("content_scripts", [])
        if "nc_seed.js" not in (cs.get("js") or [])
    ]
    manifest_path.write_text(json.dumps(manifest, indent=2))
    print(f"installed {manifest.get('name')} v{manifest.get('version')} -> {DEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
