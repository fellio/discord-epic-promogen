"""Local forwarder for authenticated upstream proxies.

Browsers cannot take proxy credentials on the command line (Chrome cannot do
SOCKS5 auth at all), and answering auth challenges over the protocol would
pause every request.  browser instead listens on ``127.0.0.1`` and forwards
to the real proxy with the credentials attached:

    browser --(plain HTTP proxy)--> browser forwarder --(auth)--> upstream

Supports HTTP/HTTPS upstreams (``CONNECT`` + absolute-URI requests), SOCKS5
with username/password (RFC 1928/1929) and SOCKS4/4a (no auth; a warning is
logged because the credentials are ignored).
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import ssl
import struct
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

log = logging.getLogger("browser.proxy")


def split_proxy(proxy: Any) -> tuple[str, Optional[str], Optional[str]]:
    """``proxy`` (URL or ``{"server", "username", "password"}``) -> (server URL without auth, user, password).

    Raises ``ValueError`` for an unusable proxy instead of failing later with
    an opaque browser error.
    """

    if isinstance(proxy, dict):
        server = str(proxy.get("server") or "")
        user, password = proxy.get("username"), proxy.get("password")
    else:
        server, user, password = str(proxy), None, None
    if not server.strip():
        raise ValueError("proxy server is empty")
    if "://" not in server:
        server = "http://" + server
    parts = urlsplit(server)
    if parts.scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h"):
        raise ValueError(f"unsupported proxy scheme {parts.scheme!r}; use http, https, socks4 or socks5")
    if not parts.hostname:
        raise ValueError(f"proxy URL has no host: {server!r}")
    if parts.port is not None and not 0 < parts.port < 65536:
        raise ValueError(f"proxy port out of range: {parts.port}")
    if parts.username is not None and user is None:
        user, password = unquote(parts.username), unquote(parts.password or "")
    host = parts.hostname
    host = f"[{host}]" if ":" in host else host
    clean = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    return clean, (str(user) if user else None), (str(password) if password is not None else None)


class ProxyForwarder:
    def __init__(self, upstream: str, username: Optional[str], password: Optional[str]) -> None:
        parts = urlsplit(upstream)
        self.scheme = parts.scheme.lower()
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or (1080 if self.scheme.startswith("socks") else 8080)
        self.username = username or ""
        self.password = password or ""
        self._server: Optional[asyncio.AbstractServer] = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.url = ""
        if self.scheme.startswith("socks4") and (username or password):
            log.warning("SOCKS4 has no authentication; the given proxy credentials are ignored")

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self.url

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            for task in list(self._tasks):
                task.cancel()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except Exception:
                pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        upstream_writer: Optional[asyncio.StreamWriter] = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            first, _, rest = head.partition(b"\r\n")
            method, target, version = first.decode("latin-1").split(" ", 2)
            upstream: Optional[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = None
            if self.scheme.startswith("socks"):
                if method.upper() == "CONNECT":
                    host, port = _host_port(target, 443)
                    upstream = await self._socks_connect(host, port)
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    url = urlsplit(target)
                    host, port = url.hostname or "", url.port or 80
                    upstream = await self._socks_connect(host, port)
                    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                    upstream[1].write(f"{method} {path} {version}\r\n".encode("latin-1") + _strip_proxy_headers(rest))
            else:
                upstream = await self._http_connect(first, rest)
            up_reader, upstream_writer = upstream
            await asyncio.gather(_pipe(reader, upstream_writer), _pipe(up_reader, writer))
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError, asyncio.LimitOverrunError) as exc:
            log.warning("proxy forwarder: %s", exc)
            _reply_error(writer, "502 Bad Gateway", str(exc))
        except asyncio.CancelledError:
            pass
        finally:
            for w in (writer, upstream_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass
            if task is not None:
                self._tasks.discard(task)

    async def _http_connect(self, first: bytes, rest: bytes) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        tls = ssl.create_default_context() if self.scheme == "https" else None
        reader, writer = await asyncio.open_connection(self.host, self.port, ssl=tls, server_hostname=self.host if tls else None)
        auth = b""
        if self.username or self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            auth = f"Proxy-Authorization: Basic {token}\r\n".encode()
        writer.write(first + b"\r\n" + auth + _strip_proxy_headers(rest))
        await writer.drain()
        return reader, writer

    async def _socks_connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.scheme.startswith("socks4"):
            return await self._socks4_connect(host, port)
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            methods = b"\x00\x02" if (self.username or self.password) else b"\x00"
            writer.write(b"\x05" + bytes([len(methods)]) + methods)
            await writer.drain()
            version, method = await reader.readexactly(2)
            if version != 5 or method == 0xFF:
                raise ConnectionError("SOCKS5 proxy refused authentication methods")
            if method == 2:
                user, password = self.username.encode(), self.password.encode()
                writer.write(b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
                await writer.drain()
                _, status = await reader.readexactly(2)
                if status != 0:
                    raise ConnectionError("SOCKS5 authentication failed")
            try:
                address = ipaddress.ip_address(host)
                addr = (b"\x01" if address.version == 4 else b"\x04") + address.packed
            except ValueError:
                encoded = host.encode("idna")
                addr = b"\x03" + bytes([len(encoded)]) + encoded
            writer.write(b"\x05\x01\x00" + addr + struct.pack("!H", port))
            await writer.drain()
            reply = await reader.readexactly(4)
            if reply[1] != 0:
                raise ConnectionError(f"SOCKS5 connect failed (code {reply[1]})")
            kind = reply[3]
            size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
            await reader.readexactly(size + 2)
            return reader, writer
        except BaseException:
            writer.close()
            raise

    async def _socks4_connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """SOCKS4a: the destination is sent as an IP + hostname, so DNS stays remote."""

        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            try:
                packed = ipaddress.ip_address(host).packed if ipaddress.ip_address(host).version == 4 else b"\x00\x00\x00\x01"
                hostname = b""
            except ValueError:
                packed = b"\x00\x00\x00\x01"  # SOCKS4a marker: resolve the name at the proxy
                hostname = host.encode("idna") + b"\x00"
            writer.write(b"\x04\x01" + struct.pack("!H", port) + packed + b"\x00" + hostname)
            await writer.drain()
            reply = await reader.readexactly(8)
            if reply[1] != 90:
                raise ConnectionError(f"SOCKS4 connect failed (code {reply[1]})")
            return reader, writer
        except BaseException:
            writer.close()
            raise


def _reply_error(writer: asyncio.StreamWriter, status: str, detail: str) -> None:
    try:
        body = detail.encode("utf-8", "replace")[:200]
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n".encode("ascii") + body
        )
    except Exception:
        pass


def _host_port(target: str, default: int) -> tuple[str, int]:
    if target.startswith("["):
        host, _, port = target[1:].partition("]")
        return host, int(port.lstrip(":") or default)
    host, _, port = target.rpartition(":")
    return (host, int(port)) if host and port.isdigit() else (target, default)


def _strip_proxy_headers(rest: bytes) -> bytes:
    lines = rest.split(b"\r\n")
    kept = [line for line in lines if not line.lower().startswith((b"proxy-authorization:", b"proxy-connection:"))]
    return b"\r\n".join(kept)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    finally:
        try:
            writer.write_eof()
        except Exception:
            pass
