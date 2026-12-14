"""Bootstrap the worker environment on the Space, then run manual_register24.

1. Finds a Chrome binary (Chrome for Testing first: Chrome 137+ ignores
   --load-extension, which the NoneCap extension needs).
2. Finds the NoneCap extension directory.
3. Finds a cfsolve build (optional: only used on Cloudflare challenges).
4. Starts Xvfb when there is no DISPLAY (manual_register24 opens a visible
   browser window).
5. Runs manual_register24.py, forwarding its exit code.
6. Optionally mirrors data/ to a Hugging Face dataset after each account
   (HF_BACKUP_REPO + HF_TOKEN), because Space storage is ephemeral.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
# Kill + restart the worker when it has shown no progress for this long.
# One account can legitimately take ~60 min (captcha waits, browser claim,
# proxy generation), so the default sits above that.
WATCHDOG_TIMEOUT = int(os.environ.get("WORKER_WATCHDOG_TIMEOUT", "5400"))


def _log(message: str) -> None:
    print(f"[worker] {message}", flush=True)


def find_chrome() -> str:
    """Chrome for Testing / Chromium (honours --load-extension), then Chrome."""
    override = os.environ.get("EPIC_NONECAP_BROWSER", "").strip()
    if override:
        return override
    for name in ("google-chrome", "google-chrome-stable", "chrome",
                 "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for pattern in ("root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
                    "home/*/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
                    "opt/*/chrome-linux/chrome",
                    "opt/*/chrome"):
        matches = sorted(Path("/").glob(pattern))
        if matches:
            return str(matches[-1])
    return ""


def find_extension() -> str:
    override = os.environ.get("EPIC_NONECAP_EXT", "").strip()
    if override:
        return override
    candidate = ROOT / "extensions" / "nonecap"
    return str(candidate) if (candidate / "manifest.json").is_file() else ""


def find_cfsolve() -> tuple[str, str]:
    def first(candidates: list[str]) -> str:
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return candidate
        return ""

    bin_path = first([os.environ.get("CFSOLVE_BIN", ""),
                      str(ROOT / "tools" / "cfsolve" / "bin" / "challenge"),
                      str(ROOT / "tools" / "cfsolve" / "target" / "release" / "challenge")])
    prof_path = first([os.environ.get("CFSOLVE_PROFILE", ""),
                       str(ROOT / "tools" / "cfsolve" / "profiles" / "safari-26-ios.json")])
    return bin_path, prof_path


def inject_promo_webhook() -> None:
    """Set PROMO_WEBHOOK_URL in manual_register24.py from the Space secret."""
    url = os.environ.get("PROMO_WEBHOOK_URL", "").strip()
    source = ROOT / "manual_register24.py"
    if not url or not source.is_file():
        return
    text = source.read_text(encoding="utf-8")
    text = re.sub(r"^PROMO_WEBHOOK_URL = .*$", f"PROMO_WEBHOOK_URL = {url!r}",
                  text, count=1, flags=re.M)
    source.write_text(text, encoding="utf-8")
    _log("PROMO_WEBHOOK_URL injected into manual_register24.py")


def start_xvfb() -> subprocess.Popen | None:
    if os.environ.get("DISPLAY"):
        _log(f"using existing DISPLAY={os.environ['DISPLAY']}")
        return None
    if not shutil.which("Xvfb"):
        _log("warning: Xvfb not installed; the browser window has nowhere to open")
        return None
    display = os.environ.get("XVFB_DISPLAY", ":99")
    proc = subprocess.Popen(["Xvfb", display, "-screen", "0", "1280x900x24"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.environ["DISPLAY"] = display
    _log(f"started Xvfb on {display} (pid {proc.pid})")
    return proc


def backup_data() -> None:
    """Copy data/ into HF_BACKUP_REPO (dataset) so results survive restarts."""
    repo = os.environ.get("HF_BACKUP_REPO", "").strip()
    token = os.environ.get("HF_TOKEN", "").strip()
    if not repo or not token or not DATA.is_dir():
        return
    try:
        from huggingface_hub import HfApi
        api = HfApi(token=token)
        api.create_repo(repo_id=repo, repo_type="dataset", private=True, exist_ok=True)
        api.upload_folder(folder_path=str(DATA), repo_id=repo, repo_type="dataset",
                          path_in_repo="data", commit_message="backup data/")
        _log(f"backed up data/ to dataset {repo}")
    except Exception as exc:  # noqa: BLE001 - backup must never kill the worker
        _log(f"backup failed: {exc}")


def main() -> int:
    chrome = find_chrome()
    if chrome:
        os.environ.setdefault("EPIC_NONECAP_BROWSER", chrome)
        _log(f"chrome: {chrome}")
    ext = find_extension()
    if ext:
        os.environ.setdefault("EPIC_NONECAP_EXT", ext)
        _log(f"nonecap extension: {ext}")
    cfsolve_bin, cfsolve_prof = find_cfsolve()
    if cfsolve_bin and cfsolve_prof:
        os.environ.setdefault("CFSOLVE_BIN", cfsolve_bin)
        os.environ.setdefault("CFSOLVE_PROFILE", cfsolve_prof)
        _log(f"cfsolve: {cfsolve_bin}")
    else:
        # No native cfsolve on this host (the repo binary is macOS arm64):
        # gen.py falls back to solving cf_clearance in the real Chromium.
        _log("cfsolve: no Linux build found; browser cf_clearance fallback enabled")
    os.environ.setdefault("EPIC_CF_BROWSER", "1")
    if os.environ.get("NONECAP_USER_KEY") or os.environ.get("NONECAP_API_KEY"):
        _log("nonecap: API key configured (paid credits; bypasses free per-IP quota)")
    else:
        _log("nonecap: anonymous free tier (per-exit-IP daily quota; set NONECAP_USER_KEY secret to bypass)")
    inject_promo_webhook()
    blowser = ROOT / "blowser"
    if (blowser / "blowser" / "__init__.py").is_file():
        os.environ.setdefault("BP_BLOWSER_DIR", str(blowser))
        _log(f"blowser: {blowser}")

    xvfb = start_xvfb()
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")

    stopping = threading.Event()
    current: dict = {"child": None}

    def _stop_child(sig: int = signal.SIGTERM) -> None:
        """Signal the child's whole process group (browsers included)."""
        child = current.get("child")
        if child is None or child.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(child.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                child.terminate()
            except Exception:
                pass

    def _forward(signum, frame):  # noqa: ARG001
        # The Space UI Stop sends SIGTERM to THIS process; without forwarding
        # it, manual_register24 + Chromium survive as orphans and a restart
        # ends up running two workers against the same data/logs.
        _log(f"got signal {signum}; terminating worker child")
        stopping.set()
        _stop_child()

    signal.signal(signal.SIGTERM, _forward)
    signal.signal(signal.SIGINT, _forward)

    # data/ lives on ephemeral Space storage: mirror it to the dataset after
    # every new account instead of only when the (endless) worker exits.
    def _backup_watcher() -> None:
        last = None
        while not stopping.wait(60):
            f = DATA / "accounts.jsonl"
            try:
                stamp = (f.stat().st_mtime_ns, f.stat().st_size)
            except OSError:
                continue
            if stamp != last:
                last = stamp
                backup_data()

    threading.Thread(target=_backup_watcher, name="backup", daemon=True).start()

    rc = 0
    while not stopping.is_set():
        child = subprocess.Popen([sys.executable, "-u", "manual_register24.py"],
                                 env=env, cwd=str(ROOT), start_new_session=True)
        current["child"] = child
        # Watchdog: a wedged child (deadlocked proxy rotation, browser launch
        # that never returns, ...) would otherwise hang forever with no output.
        # Progress = any new account record, proxy state or screenshot.
        progress = {"at": time.monotonic(), "stamp": None}

        def _progress_stamp() -> int:
            newest = 0
            for f in (DATA / "accounts.jsonl", DATA / "proxy_pool.json"):
                try:
                    newest = max(newest, f.stat().st_mtime_ns)
                except OSError:
                    pass
            try:
                for f in (ROOT / "logs").glob("*.png"):
                    newest = max(newest, f.stat().st_mtime_ns)
            except OSError:
                pass
            return newest

        def _watch(c: subprocess.Popen = child) -> None:
            while c.poll() is None and not stopping.wait(120):
                stamp = _progress_stamp()
                if stamp != progress["stamp"]:
                    progress["stamp"] = stamp
                    progress["at"] = time.monotonic()
                if time.monotonic() - progress["at"] > WATCHDOG_TIMEOUT:
                    _log(f"worker made no progress for {WATCHDOG_TIMEOUT}s; killing it")
                    _stop_child(signal.SIGKILL)
                    return

        threading.Thread(target=_watch, name="watchdog", daemon=True).start()
        try:
            rc = child.wait()
        finally:
            if child.poll() is None:
                _stop_child()
            current["child"] = None
            backup_data()
        if stopping.is_set():
            break
        _log(f"worker exited with code {rc}; restarting in 30s")
        if stopping.wait(30):
            break
    if xvfb is not None:
        xvfb.terminate()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
