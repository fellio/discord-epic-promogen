"""Hugging Face Space entry point (Gradio SDK + ZeroGPU).

The account worker runs as a subprocess (`worker.py` -> `manual_register24.py`)
and its output is streamed into the Gradio UI. The GPU is not needed: the
`@spaces.GPU` decorator only exists because ZeroGPU Spaces allocate the GPU
per decorated function call.

Environment variables (Space Settings -> Variables and secrets), all optional:

    EPIC_NONECAP_BROWSER   path to a Chrome/Chromium that honours
                           --load-extension (Chrome for Testing)
    EPIC_NONECAP_EXT       extension dir, or 0 to disable
    CFSOLVE_BIN /          Linux cfsolve build (only needed on CF challenges)
    CFSOLVE_PROFILE
    PROMO_WEBHOOK_URL      second webhook that receives only the promo link
    HF_BACKUP_REPO         dataset repo id to copy data/ into after each account
    HF_TOKEN               token with write access to HF_BACKUP_REPO
    WORKER_AUTOSTART       set to 0 to keep the worker stopped at boot
"""
from __future__ import annotations

import collections
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import gradio as gr
import spaces

ROOT = Path(__file__).resolve().parent
LOG_LINES: collections.deque[str] = collections.deque(maxlen=500)
LOG_LOCK = threading.Lock()
PROC: subprocess.Popen | None = None
PROC_LOCK = threading.Lock()
RESTART_LOCK = threading.RLock()


def _env_flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "off", "false", "no")


def _pump(proc: subprocess.Popen) -> None:
    """Copy the worker's combined output into the UI log buffer."""
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            with LOG_LOCK:
                LOG_LINES.append(line)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
    with LOG_LOCK:
        LOG_LINES.append(f"[worker exited with code {proc.returncode}]")


def start_worker() -> str:
    global PROC
    with RESTART_LOCK, PROC_LOCK:
        if PROC is not None and PROC.poll() is None:
            return "worker already running"
        PROC = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "worker.py")],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,  # own process group: stop kills the tree
        )
        threading.Thread(target=_pump, args=(PROC,), daemon=True).start()
        return f"worker started (pid {PROC.pid})"


def stop_worker() -> str:
    global PROC
    with RESTART_LOCK, PROC_LOCK:
        if PROC is None or PROC.poll() is not None:
            return "worker not running"
        # Signal the whole group so worker.py's child (manual_register24)
        # and its Chromium/Xvfb don't survive as orphans.
        try:
            os.killpg(os.getpgid(PROC.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            PROC.terminate()
        try:
            PROC.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(PROC.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                PROC.kill()
            PROC.wait(timeout=10)
        return "worker stopped"


def log_text() -> str:
    with LOG_LOCK:
        return "\n".join(LOG_LINES) or "(no output yet)"


def refresh() -> tuple[str, str]:
    with PROC_LOCK:
        running = PROC is not None and PROC.poll() is None
    return log_text(), "running" if running else "stopped"


def latest_shot() -> str | None:
    """Most recent browser screenshot in logs/ (for headless diagnosis)."""
    logs = ROOT / "logs"
    if not logs.is_dir():
        return None
    shots = sorted(logs.glob("*.png"), key=lambda p: p.stat().st_mtime)
    return str(shots[-1]) if shots else None


def refresh_all() -> tuple[str, str, str | None]:
    text, status = refresh()
    return text, status, latest_shot()


def restart_worker() -> str:
    with RESTART_LOCK:   # two quick clicks must not leave two workers running
        stop_worker()
        return start_worker()


@spaces.GPU
def gpu_noop() -> str:
    """Placeholder GPU endpoint: the worker itself is CPU-only."""
    return "GPU endpoint ready (the worker does not use it)"


with gr.Blocks(title="Promo Nitro Worker") as demo:
    gr.Markdown("# Promo Nitro Worker\nAccount worker log (auto-refresh).")
    status = gr.Markdown("stopped")
    logbox = gr.Textbox(label="worker log", lines=25, max_lines=25, autoscroll=True)
    shot_img = gr.Image(label="latest browser screenshot (logs/)", height=360)
    with gr.Row():
        btn_start = gr.Button("Start")
        btn_stop = gr.Button("Stop")
        btn_restart = gr.Button("Restart")
        btn_gpu = gr.Button("GPU no-op")
    gpu_out = gr.Textbox(label="gpu")
    timer = gr.Timer(3)
    timer.tick(refresh_all, outputs=[logbox, status, shot_img])
    demo.load(refresh_all, outputs=[logbox, status, shot_img])
    btn_start.click(lambda: start_worker(), outputs=status)
    btn_stop.click(lambda: stop_worker(), outputs=status)
    btn_restart.click(lambda: restart_worker(), outputs=status)
    btn_gpu.click(gpu_noop, outputs=gpu_out)

if _env_flag("WORKER_AUTOSTART"):
    start_worker()

if __name__ == "__main__":
    demo.launch()
