"""Shared engine plumbing: launch config, process lifetime, browser base class."""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import signal
import subprocess
import sys
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .browsers import BrowserBinary
from .errors import BrowserError
from .page import AsyncPage
from .resolve import ResolvedIdentity

IS_POSIX = os.name == "posix"
IS_MAC = sys.platform == "darwin"

log = logging.getLogger("browser.engine")


@dataclass
class LaunchConfig:
    binary: BrowserBinary
    profile: Path
    identity: ResolvedIdentity
    headless: bool = True
    ephemeral: bool = False
    proxy: Optional[str] = None
    lite: bool = False
    block: frozenset[str] = frozenset()
    humanize: bool = True
    downloads: Optional[Path] = None
    window: Optional[tuple[int, int]] = None
    extra_args: list[str] = field(default_factory=list)
    dialogs: str = "accept"
    timeout: float = 30.0


_LIVE: "weakref.WeakSet[BrowserProcess]" = weakref.WeakSet()


class ProfileLock:
    """Cross-process exclusive lock on a profile directory.

    A lock file lives next to (not inside) the profile so it never shows up in
    the browser's own files.  Two browser instances can no longer fight over
    ``user.js`` / ``WebDriverBiDiServer.json`` / Chrome's ``SingletonLock``.
    """

    def __init__(self, profile: Path | str) -> None:
        profile = Path(profile)
        self.path = profile.parent / f".{profile.name}.browser.lock"
        self._handle: Any = None

    def acquire(self) -> "ProfileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.seek(0)
            owner = handle.read(200).decode("utf-8", "replace").strip()
            handle.close()
            profile = self.path.parent / self.path.name[1:].removesuffix(".browser.lock")
            raise BrowserError(
                f"profile {profile} is already in use" + (f" ({owner})" if owner else " by another browser instance")
            ) from None
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()} on {sys.platform}".encode())
        handle.flush()
        self._handle = handle
        return self

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()
            try:
                self.path.unlink()
            except OSError:
                pass


class BrowserProcess:
    """A launched browser: either a ``Popen`` or a bare ``posix_spawn`` pid."""

    def __init__(self, pid: int, popen: Optional[subprocess.Popen[bytes]] = None, *, group: bool = False) -> None:
        self.pid = pid
        self._popen = popen
        self._group = group
        self.returncode: Optional[int] = None
        _LIVE.add(self)

    def poll(self) -> Optional[int]:
        if self.returncode is not None:
            return self.returncode
        if self._popen is not None:
            self.returncode = self._popen.poll()
            return self.returncode
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.returncode = -1
            return self.returncode
        if pid:
            self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    async def wait(self, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.poll() is None:
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    def _signal(self, sig: int) -> None:
        try:
            if self._group and IS_POSIX:
                os.killpg(self.pid, sig)  # we spawn with setpgroup=0 / start_new_session
            elif self._popen is not None and sig == getattr(signal, "SIGKILL", None):
                self._popen.kill()
            elif self._popen is not None:
                self._popen.terminate()
            else:
                os.kill(self.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def kill(self, sig: int = getattr(signal, "SIGKILL", signal.SIGTERM)) -> None:
        if self.poll() is not None:
            return
        self._signal(sig)

    async def terminate(self, grace: float = 3.0) -> bool:
        """SIGTERM the whole group, then SIGKILL; True once it is really gone."""

        if self.poll() is not None:
            return True
        if IS_POSIX and hasattr(signal, "SIGTERM"):
            self._signal(signal.SIGTERM)
            if await self.wait(grace):
                return True
        self.kill()
        return await self.wait(2.0)


@atexit.register
def _reap_all() -> None:  # pragma: no cover - interpreter shutdown
    for proc in list(_LIVE):
        proc.kill()


def describe_exit(proc: BrowserProcess, log_path: Optional[Path]) -> str:
    tail = ""
    if log_path and log_path.is_file():
        tail = "\n".join(log_path.read_text(errors="ignore").strip().splitlines()[-15:])
    return f"browser exited early (code={proc.poll()})" + (f":\n{tail}" if tail else "")


class AsyncBrowser:
    """Engine-independent browser handle.  Engines subclass it."""

    engine = "base"

    def __init__(self, config: LaunchConfig, process: BrowserProcess, lock: Optional["ProfileLock"] = None) -> None:
        self.config = config
        self.process = process
        self.identity = config.identity
        self.profile = config.profile
        self.humanize = config.humanize
        self.pages: list[AsyncPage] = []
        self._active: Optional[AsyncPage] = None
        self.version: dict[str, Any] = {}
        self.probe_result: Optional[dict[str, Any]] = None
        self.identity_errors: list[str] = []
        self.launch_ms: Optional[int] = None
        self.forwarder: Any = None
        # Engines acquire the lock before spawning the browser; this is the fallback.
        self._lock = lock or ProfileLock(config.profile).acquire()
        self._closed = False

    @property
    def page(self) -> AsyncPage:
        """The page agent calls go to (the most recently opened/focused one)."""

        if self._active is not None and not self._active.closed:
            return self._active
        alive = [p for p in self.pages if not p.closed]
        if not alive:
            raise BrowserError("no open page; call new_page()")
        self._active = alive[-1]
        return self._active

    def _set_active(self, page: AsyncPage) -> None:
        self._active = page

    def _forget(self, page: AsyncPage) -> None:
        if page in self.pages:
            self.pages.remove(page)
        if self._active is page:
            self._active = None

    def note_identity_error(self, message: str) -> None:
        self.identity_errors.append(message)

    async def new_page(self, url: Optional[str] = None) -> AsyncPage:  # pragma: no cover - interface
        raise NotImplementedError

    async def cookies(self) -> list[dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    async def set_cookies(self, cookies: list[dict[str, Any]]) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def clear_cookies(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def _shutdown(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        exited = False
        try:
            await self._shutdown()
            exited = True
        except Exception:
            pass
        finally:
            exited = await self.process.terminate() and exited
            if self.forwarder is not None:
                try:
                    await self.forwarder.close()
                except Exception:
                    pass
            if self.config.ephemeral:
                if exited:
                    shutil.rmtree(self.profile, ignore_errors=True)
                else:  # never delete files under a process that is still alive
                    log.warning("browser did not exit; keeping its profile at %s", self.profile)
            self._lock.release()

    @property
    def closed(self) -> bool:
        return self._closed or self.process.poll() is not None

    def summary(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "binary": str(self.config.binary.path),
            "flavor": self.config.binary.flavor,
            "version": self.version.get("product") or self.version.get("browserVersion"),
            "headless": self.config.headless,
            "profile": str(self.profile),
            "ephemeral": self.config.ephemeral,
            "proxy": bool(self.config.proxy),
            "lite": self.config.lite,
            "block": sorted(self.config.block),
            "launch_ms": self.launch_ms,
            "identity": self.identity.to_dict(),
            "identity_errors": list(self.identity_errors),
        }

    async def __aenter__(self) -> "AsyncBrowser":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
