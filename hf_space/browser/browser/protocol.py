"""browser's own wire layer: CDP (pipe / WebSocket) and WebDriver BiDi.

Pure ``asyncio`` + stdlib.  There is no Node.js driver and no Playwright
in between, which is where most of the start-up time, the memory and the
install size of the usual stacks go.

* :class:`PipeTransport` speaks Chromium's ``--remote-debugging-pipe``
  (NUL-terminated JSON on fds 3/4).  No TCP port is opened, so pages cannot
  find the automation endpoint by scanning ``localhost``.
* :class:`WebSocketTransport` is a minimal RFC 6455 client used for Firefox
  (WebDriver BiDi) and as the Chromium fallback on Windows.
* :class:`CDPConnection` multiplexes flattened target sessions.
* :class:`BiDiConnection` is the WebDriver BiDi equivalent.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import os
import ssl
import struct
import urllib.parse
from collections import defaultdict
from typing import Any, Callable, Optional

from .errors import ConnectionClosed, ProtocolError

__all__ = [
    "BiDiConnection",
    "CDPConnection",
    "ConnectionClosed",
    "PipeTransport",
    "ProtocolError",
    "Transport",
    "WebSocketTransport",
]

log = logging.getLogger("browser.protocol")
_TRACE = os.environ.get("BROWSER_DEBUG", "") not in ("", "0")

DEFAULT_MAX_MESSAGE = 256 << 20  # screenshots arrive as one (large) message
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Transport:
    async def send(self, message: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def recv(self) -> Optional[str]:  # pragma: no cover - interface
        """Next message, or ``None`` once the peer closed."""
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class PipeTransport(Transport):
    """``--remote-debugging-pipe``: we write to the browser's fd 3, read its fd 4."""

    def __init__(self, read_fd: int, write_fd: int, *, max_message: int = DEFAULT_MAX_MESSAGE) -> None:
        self._read_fd = read_fd
        self._write_fd = write_fd
        self._max = max_message
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Any = None
        self._read_file: Any = None
        self._write_file: Any = None

    async def start(self) -> "PipeTransport":
        loop = asyncio.get_running_loop()
        self._reader = asyncio.StreamReader(limit=self._max + 1)
        protocol = asyncio.StreamReaderProtocol(self._reader)
        self._read_file = os.fdopen(self._read_fd, "rb", buffering=0)
        await loop.connect_read_pipe(lambda: protocol, self._read_file)
        self._write_file = os.fdopen(self._write_fd, "wb", buffering=0)
        self._writer, _ = await loop.connect_write_pipe(asyncio.BaseProtocol, self._write_file)
        return self

    async def send(self, message: str) -> None:
        if self._writer is None or self._writer.is_closing():
            raise ConnectionClosed()
        self._writer.write(message.encode("utf-8") + b"\0")

    async def recv(self) -> Optional[str]:
        assert self._reader is not None
        try:
            data = await self._reader.readuntil(b"\0")
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            return None
        except asyncio.LimitOverrunError:
            raise ProtocolError("pipe", f"message larger than {self._max} bytes") from None
        return data[:-1].decode("utf-8", "replace")

    async def close(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            self._writer.close()
        # The read side owns a fd that only we can close; the browser's pipe stays open otherwise.
        if self._reader is not None:
            self._reader.feed_eof()
        for handle in (self._read_file,):
            try:
                if handle is not None and not handle.closed:
                    handle.close()
            except Exception:
                pass


def _mask(payload: bytes, key: bytes) -> bytes:
    if not payload:
        return b""
    size = len(payload)
    stream = (key * (size // 4 + 1))[:size]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(stream, "big")).to_bytes(size, "big")


class WebSocketTransport(Transport):
    """Just enough RFC 6455 for a loopback DevTools/BiDi endpoint."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, max_message: int = DEFAULT_MAX_MESSAGE) -> None:
        self._reader = reader
        self._writer = writer
        self._max = max_message
        self._closed = False
        self._send_lock = asyncio.Lock()

    @classmethod
    async def connect(cls, url: str, *, timeout: float = 10.0, max_message: int = DEFAULT_MAX_MESSAGE) -> "WebSocketTransport":
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise ValueError(f"not a WebSocket URL: {url!r}")
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        tls = ssl.create_default_context() if parts.scheme == "wss" else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, limit=max_message + 1, ssl=tls, server_hostname=host if tls else None),
            timeout,
        )
        key = base64.b64encode(os.urandom(16)).decode()
        host_header = f"[{host}]" if ":" in host else host
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            writer.write(request.encode("ascii"))
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        except BaseException:
            writer.close()
            raise
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0] if lines else ""
        if " 101 " not in f"{status} ":
            writer.close()
            raise ConnectionError(f"WebSocket handshake to {url} failed: {status}")
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode()
        accept = next((line.split(":", 1)[1].strip() for line in lines[1:] if line.lower().startswith("sec-websocket-accept:")), "")
        if accept != expected:
            writer.close()
            raise ConnectionError(f"WebSocket handshake to {url} failed: bad Sec-WebSocket-Accept")
        return cls(reader, writer, max_message=max_message)

    async def _write_frame(self, opcode: int, payload: bytes) -> None:
        size = len(payload)
        header = bytearray([0x80 | opcode])
        if size < 126:
            header.append(0x80 | size)
        elif size < 1 << 16:
            header.append(0x80 | 126)
            header += struct.pack("!H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", size)
        key = os.urandom(4)
        async with self._send_lock:
            self._writer.write(bytes(header) + key + _mask(payload, key))
            await self._writer.drain()

    async def send(self, message: str) -> None:
        if self._closed:
            raise ConnectionClosed()
        await self._write_frame(0x1, message.encode("utf-8"))

    async def recv(self) -> Optional[str]:
        message = bytearray()
        try:
            while True:
                first, second = await self._reader.readexactly(2)
                opcode = first & 0x0F
                size = second & 0x7F
                if size == 126:
                    (size,) = struct.unpack("!H", await self._reader.readexactly(2))
                elif size == 127:
                    (size,) = struct.unpack("!Q", await self._reader.readexactly(8))
                if size > self._max:
                    self._closed = True
                    raise ProtocolError("websocket", f"frame larger than {self._max} bytes")
                key = await self._reader.readexactly(4) if second & 0x80 else b""
                payload = await self._reader.readexactly(size) if size else b""
                if key:
                    payload = _mask(payload, key)
                if opcode == 0x8:  # close
                    self._closed = True
                    return None
                if opcode == 0x9:  # ping
                    await self._write_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue
                message += payload
                if len(message) > self._max:
                    self._closed = True
                    raise ProtocolError("websocket", f"message larger than {self._max} bytes")
                if first & 0x80:
                    return message.decode("utf-8", "replace")
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._closed = True
            return None

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                await self._write_frame(0x8, b"")
            except Exception:
                pass
        try:
            self._writer.close()
        except Exception:
            pass


Listener = Callable[[dict[str, Any]], Any]


class _Dispatcher:
    """Shared request/response + event bookkeeping."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._ids = itertools.count(1)
        self._pending: dict[int, tuple[asyncio.Future[Any], str, Optional[str]]] = {}
        self._listeners: dict[tuple[Optional[str], str], list[Listener]] = defaultdict(list)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._waiters: set[asyncio.Future[Any]] = set()
        self._reader: Optional[asyncio.Task[None]] = None
        self.closed = False
        self.on_close: list[Callable[[], Any]] = []

    def start(self) -> None:
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._transport.recv()
                if raw is None:
                    break
                if _TRACE:
                    log.debug("<< %s", raw[:600])
                try:
                    message = json.loads(raw)
                except ValueError:
                    log.warning("ignoring non-JSON protocol message: %.200r", raw)
                    continue
                if not isinstance(message, dict):
                    log.warning("ignoring non-object protocol message: %.200r", raw)
                    continue
                self._dispatch(message)
        except asyncio.CancelledError:
            pass
        except ProtocolError as exc:
            log.warning("protocol reader stopped: %s", exc)
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        for future, _method, _session in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionClosed())
        self._pending.clear()
        for future in list(self._waiters):
            if not future.done():
                future.set_exception(ConnectionClosed("connection closed while waiting for an event"))
        self._waiters.clear()
        for callback in self.on_close:
            try:
                callback()
            except Exception:
                log.warning("close callback failed", exc_info=True)

    def _dispatch(self, message: dict[str, Any]) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def _emit(self, session: Optional[str], method: str, params: dict[str, Any]) -> None:
        for callback in list(self._listeners.get((session, method), ())):
            try:
                result = callback(params)
            except Exception:
                log.warning("listener for %s failed", method, exc_info=True)
                continue
            if asyncio.iscoroutine(result):
                task = asyncio.ensure_future(result)
                self._tasks.add(task)
                task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("async listener failed: %r", task.exception())

    def on(self, method: str, callback: Listener, session: Optional[str] = None) -> Callable[[], None]:
        key = (session, method)
        self._listeners[key].append(callback)

        def remove() -> None:
            try:
                self._listeners[key].remove(callback)
            except ValueError:
                pass

        return remove

    async def wait_for(
        self,
        method: str,
        predicate: Optional[Callable[[dict[str, Any]], bool]] = None,
        *,
        timeout: float = 30.0,
        session: Optional[str] = None,
    ) -> dict[str, Any]:
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiters.add(future)

        def listener(params: dict[str, Any]) -> None:
            if not future.done() and (predicate is None or predicate(params)):
                future.set_result(params)

        remove = self.on(method, listener, session)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            remove()
            self._waiters.discard(future)

    async def _send(self, payload: dict[str, Any], method: str, session: Optional[str], timeout: Optional[float]) -> Any:
        if self.closed:
            raise ConnectionClosed()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[payload["id"]] = (future, method, session)
        raw = json.dumps(payload, separators=(",", ":"))
        if _TRACE:
            log.debug(">> %s", raw[:600])
        try:
            await self._transport.send(raw)
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(payload["id"], None)

    async def close(self) -> None:
        try:
            await self._transport.close()
        finally:
            if self._reader is not None:
                self._reader.cancel()
            self._shutdown()


class CDPConnection(_Dispatcher):
    """Chrome DevTools Protocol over one transport, flattened sessions."""

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "id" in message:
            entry = self._pending.get(message["id"])
            if entry is None or entry[0].done():
                return
            future, method, _session = entry
            if "error" in message:
                error = message["error"] or {}
                future.set_exception(ProtocolError(method, str(error.get("message")), error.get("data")))
            else:
                future.set_result(message.get("result") or {})
            return
        method = message.get("method")
        if not method:
            return
        params = message.get("params") or {}
        session = message.get("sessionId")
        gone = params.get("sessionId") if method == "Target.detachedFromTarget" else None
        if gone:
            for future, name, owner in list(self._pending.values()):
                if owner == gone and not future.done():
                    future.set_exception(ConnectionClosed(f"target detached during {name}"))
        self._emit(session, method, params)
        if gone:  # long agent sessions attach thousands of iframes/workers
            for key in [k for k in self._listeners if k[0] == gone]:
                del self._listeners[key]

    async def send(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = 60.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": next(self._ids), "method": method, "params": params or {}}
        if session:
            payload["sessionId"] = session
        return await self._send(payload, method, session, timeout)


class BiDiConnection(_Dispatcher):
    """WebDriver BiDi over a WebSocket."""

    def _dispatch(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind in ("success", "error") and "id" in message:
            entry = self._pending.get(message["id"])
            if entry is None or entry[0].done():
                return
            future, method, _session = entry
            if kind == "error":
                future.set_exception(
                    ProtocolError(method, f"{message.get('error')}: {message.get('message')}", message.get("stacktrace"))
                )
            else:
                future.set_result(message.get("result") or {})
            return
        if kind == "event":
            self._emit(None, str(message.get("method")), message.get("params") or {})

    async def send(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        timeout: Optional[float] = 60.0,
    ) -> dict[str, Any]:
        payload = {"id": next(self._ids), "method": method, "params": params or {}}
        return await self._send(payload, method, None, timeout)
