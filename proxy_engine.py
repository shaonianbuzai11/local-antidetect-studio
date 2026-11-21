"""Proxy parsing, connectivity/geo-IP checking, and local auth-forwarding bridge."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import struct
import threading
import time
import urllib.parse
from typing import Any

from db import REGION_DEFAULTS, now_iso

COUNTRY_TO_REGION: dict[str, str] = {
    "CN": "CN",
    "US": "US",
    "CA": "CA",
    "GB": "UK",
    "UK": "UK",
    "DE": "DE",
    "FR": "FR",
    "JP": "JP",
    "SG": "SG",
}


def parse_proxy_line(line: str, default_region: str = "OTHER") -> dict[str, Any] | None:
    """Parse common proxy formats into a normalized dictionary.

    Supported formats:
      - protocol://user:pass@host:port
      - protocol://host:port
      - host:port:user:pass
      - host:port
    """
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None

    # Optional trailing remark after # or |
    name = ""
    if " #" in raw:
        raw, name = raw.split(" #", 1)
        raw, name = raw.strip(), name.strip()

    protocol = "socks5"
    host = ""
    port = 0
    username = ""
    password = ""

    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        protocol = (parsed.scheme or "socks5").lower()
        host = parsed.hostname or ""
        port = parsed.port or 0
        username = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
    else:
        parts = raw.split(":")
        if len(parts) == 2:
            host, port_str = parts
            port = int(port_str)
            protocol = "http" if port in (7890, 8080, 8888, 3128) else "socks5"
        elif len(parts) == 4:
            host, port_str, username, password = parts
            port = int(port_str)
        elif len(parts) == 5 and parts[0].lower() in ("http", "https", "socks5"):
            protocol, host, port_str, username, password = parts
            protocol = protocol.lower()
            port = int(port_str)
        else:
            raise ValueError(f"无法识别的代理格式: {line}")

    if not host or not port:
        raise ValueError(f"代理地址或端口无效: {line}")

    return {
        "name": name or f"{protocol.upper()}-{host}:{port}",
        "protocol": protocol,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "region": default_region.upper(),
    }


def parse_proxy_batch(text: str, default_region: str = "OTHER") -> tuple[list[dict[str, Any]], list[str]]:
    parsed: list[dict[str, Any]] = []
    errors: list[str] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.strip().startswith("#"):
            continue
        try:
            item = parse_proxy_line(line, default_region=default_region)
            if item:
                parsed.append(item)
        except Exception as exc:
            errors.append(f"第 {idx} 行: {exc}")
    return parsed, errors


# ----------------------------------------------------------------------
# Synchronous upstream tunnel helper (used by health check)
# ----------------------------------------------------------------------
def open_upstream_tunnel(
    proxy: dict[str, Any],
    target_host: str,
    target_port: int,
    timeout: float = 8.0,
) -> socket.socket:
    """Open a TCP socket to target_host:target_port through HTTP or SOCKS5 proxy."""
    proto = proxy["protocol"].lower()
    sock = socket.create_connection((proxy["host"], int(proxy["port"])), timeout=timeout)
    sock.settimeout(timeout)
    user = proxy.get("username") or ""
    pwd = proxy.get("password") or ""

    try:
        if proto in ("http", "https"):
            headers = [f"CONNECT {target_host}:{target_port} HTTP/1.1", f"Host: {target_host}:{target_port}"]
            if user or pwd:
                token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                headers.append(f"Proxy-Authorization: Basic {token}")
            req = "\r\n".join(headers) + "\r\n\r\n"
            sock.sendall(req.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("代理在握手阶段关闭了连接")
                buf += chunk
            status_line = buf.split(b"\r\n", 1)[0].decode("latin1")
            if " 200 " not in status_line and not status_line.endswith(" 200"):
                raise ConnectionError(f"HTTP 代理 CONNECT 失败: {status_line}")
            return sock

        if proto == "socks5":
            methods = [0x02, 0x00] if (user or pwd) else [0x00]
            sock.sendall(bytes([0x05, len(methods)]) + bytes(methods))
            resp = _recv_exact(sock, 2)
            if resp[0] != 0x05:
                raise ConnectionError("无效的 SOCKS5 响应")
            chosen = resp[1]
            if chosen == 0xFF:
                raise ConnectionError("SOCKS5 代理不支持当前认证方式")
            if chosen == 0x02:
                ub = user.encode("utf-8")
                pb = pwd.encode("utf-8")
                sock.sendall(bytes([0x01, len(ub)]) + ub + bytes([len(pb)]) + pb)
                auth_resp = _recv_exact(sock, 2)
                if auth_resp[1] != 0x00:
                    raise ConnectionError("SOCKS5 用户名或密码认证失败")

            host_bytes = target_host.encode("utf-8")
            req = (
                bytes([0x05, 0x01, 0x00, 0x03, len(host_bytes)])
                + host_bytes
                + struct.pack("!H", target_port)
            )
            sock.sendall(req)
            rep = _recv_exact(sock, 4)
            if rep[1] != 0x00:
                raise ConnectionError(f"SOCKS5 连接目标失败，错误码: {rep[1]}")
            atyp = rep[3]
            if atyp == 0x01:
                _recv_exact(sock, 4 + 2)
            elif atyp == 0x03:
                alen = _recv_exact(sock, 1)[0]
                _recv_exact(sock, alen + 2)
            elif atyp == 0x04:
                _recv_exact(sock, 16 + 2)
            return sock

        raise ValueError(f"不支持的代理协议: {proto}")
    except Exception:
        sock.close()
        raise


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    data = bytearray()
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("连接意外中断")
        data.extend(chunk)
    return bytes(data)


def check_proxy_connectivity(proxy: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    """Test proxy connectivity, measure latency, and query exit IP geolocation."""
    start = time.perf_counter()
    try:
        # Query ip-api.com over plain HTTP through the proxy tunnel
        with open_upstream_tunnel(proxy, "ip-api.com", 80, timeout=timeout) as sock:
            req = (
                "GET /json/?fields=status,message,country,countryCode,city,query,timezone HTTP/1.1\r\n"
                "Host: ip-api.com\r\n"
                "User-Agent: LocalAntiDetectStudio/1.0\r\n"
                "Connection: close\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            raw = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw.extend(chunk)

        latency_ms = int((time.perf_counter() - start) * 1000)
        text = raw.decode("utf-8", errors="replace")
        body = text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else text
        info = json.loads(body)

        if info.get("status") != "success":
            raise ValueError(info.get("message") or "IP 查询接口返回失败")

        cc = (info.get("countryCode") or "").upper()
        region = COUNTRY_TO_REGION.get(cc, proxy.get("region") or "OTHER")
        defaults = REGION_DEFAULTS.get(region, REGION_DEFAULTS["OTHER"])

        return {
            "status": "active",
            "exit_ip": info.get("query", ""),
            "region": region,
            "country_name": info.get("country") or defaults["country_name"],
            "city": info.get("city", ""),
            "timezone": info.get("timezone") or defaults["timezone"],
            "locale": defaults["locale"],
            "latency_ms": latency_ms,
            "last_checked_at": now_iso(),
            "error": "",
        }
    except Exception as exc:
        return {
            "status": "error",
            "latency_ms": -1,
            "last_checked_at": now_iso(),
            "error": str(exc),
        }


# ----------------------------------------------------------------------
# Local Asyncio Auth-Forwarding Proxy Bridge
# ----------------------------------------------------------------------
class LocalProxyBridge:
    """Runs a local unauthenticated HTTP proxy on 127.0.0.1 that tunnels to an authenticated HTTP/SOCKS5 upstream."""

    def __init__(self, upstream_proxy: dict[str, Any]) -> None:
        self.upstream = upstream_proxy
        self.local_port: int = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.AbstractServer | None = None
        self._ready = threading.Event()
        self._start_error: Exception | None = None

    def start(self) -> int:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._start_error:
            raise self._start_error
        return self.local_port

    def stop(self) -> None:
        if self._loop and self._loop.is_running():
            def _shutdown() -> None:
                if self._server:
                    self._server.close()
                self._loop.stop()

            self._loop.call_soon_threadsafe(_shutdown)

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._server = self._loop.run_until_complete(
                asyncio.start_server(self._handle_client, "127.0.0.1", 0)
            )
            sock = self._server.sockets[0]
            self.local_port = sock.getsockname()[1]
            self._ready.set()
            self._loop.run_forever()
        except Exception as exc:
            self._start_error = exc
            self._ready.set()
        finally:
            self._loop.close()

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            header_data = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = header_data.decode("latin1").split("\r\n")
            request_line = lines[0]
            parts = request_line.split(" ", 2)
            if len(parts) < 3:
                client_writer.close()
                return
            method, target, version = parts

            if method.upper() == "CONNECT":
                if ":" in target:
                    t_host, t_port_s = target.rsplit(":", 1)
                    t_port = int(t_port_s)
                else:
                    t_host, t_port = target, 443

                upstream_reader, upstream_writer = await self._open_async_upstream(t_host, t_port)
                client_writer.write(f"{version} 200 Connection Established\r\n\r\n".encode("latin1"))
                await client_writer.drain()
            else:
                parsed = urllib.parse.urlparse(target)
                t_host = parsed.hostname or ""
                t_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                if not t_host:
                    for h in lines[1:]:
                        if h.lower().startswith("host:"):
                            hv = h.split(":", 1)[1].strip()
                            if ":" in hv:
                                t_host, hp = hv.rsplit(":", 1)
                                t_port = int(hp)
                            else:
                                t_host = hv
                            break
                upstream_reader, upstream_writer = await self._open_async_upstream(t_host, t_port)
                path = parsed.path or "/"
                if parsed.query:
                    path += f"?{parsed.query}"
                rebuilt_headers = [f"{method} {path} {version}"]
                for h in lines[1:]:
                    if h and not h.lower().startswith("proxy-"):
                        rebuilt_headers.append(h)
                upstream_writer.write(("\r\n".join(rebuilt_headers) + "\r\n\r\n").encode("latin1"))
                await upstream_writer.drain()

            await asyncio.gather(
                self._pipe(client_reader, upstream_writer),
                self._pipe(upstream_reader, client_writer),
                return_exceptions=True,
            )
        except Exception:
            pass
        finally:
            for w in (client_writer, upstream_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    async def _open_async_upstream(
        self, target_host: str, target_port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        proto = self.upstream["protocol"].lower()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.upstream["host"], int(self.upstream["port"])),
            timeout=10.0,
        )
        user = self.upstream.get("username") or ""
        pwd = self.upstream.get("password") or ""

        if proto in ("http", "https"):
            headers = [f"CONNECT {target_host}:{target_port} HTTP/1.1", f"Host: {target_host}:{target_port}"]
            if user or pwd:
                token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                headers.append(f"Proxy-Authorization: Basic {token}")
            writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
            await writer.drain()
            resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            status_line = resp.split(b"\r\n", 1)[0].decode("latin1")
            if " 200 " not in status_line and not status_line.endswith(" 200"):
                writer.close()
                raise ConnectionError(f"HTTP 代理握手失败: {status_line}")
            return reader, writer

        if proto == "socks5":
            methods = [0x02, 0x00] if (user or pwd) else [0x00]
            writer.write(bytes([0x05, len(methods)]) + bytes(methods))
            await writer.drain()
            resp = await reader.readexactly(2)
            if resp[0] != 0x05 or resp[1] == 0xFF:
                writer.close()
                raise ConnectionError("SOCKS5 握手失败")
            if resp[1] == 0x02:
                ub = user.encode("utf-8")
                pb = pwd.encode("utf-8")
                writer.write(bytes([0x01, len(ub)]) + ub + bytes([len(pb)]) + pb)
                await writer.drain()
                auth_resp = await reader.readexactly(2)
                if auth_resp[1] != 0x00:
                    writer.close()
                    raise ConnectionError("SOCKS5 认证失败")

            hb = target_host.encode("utf-8")
            writer.write(bytes([0x05, 0x01, 0x00, 0x03, len(hb)]) + hb + struct.pack("!H", target_port))
            await writer.drain()
            rep = await reader.readexactly(4)
            if rep[1] != 0x00:
                writer.close()
                raise ConnectionError(f"SOCKS5 连接失败: {rep[1]}")
            atyp = rep[3]
            if atyp == 0x01:
                await reader.readexactly(6)
            elif atyp == 0x03:
                alen = (await reader.readexactly(1))[0]
                await reader.readexactly(alen + 2)
            elif atyp == 0x04:
                await reader.readexactly(18)
            return reader, writer

        writer.close()
        raise ValueError(f"不支持的代理协议: {proto}")

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
