"""Per-operation CONNECT relay shared by Chromium and requests.

Clients only see a temporary loopback address. The upstream authenticates
before we acknowledge CONNECT, and resolves the destination itself. TLS to
the destination stays end-to-end; an HTTPS proxy adds a second TLS layer.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import re
import ssl
import sys
import threading


class ProxyError(RuntimeError):
    _messages = {
        "proxy_required": "Cần lưu và bật proxy cho tài khoản này. Đã chặn kết nối trực tiếp.",
        "proxy_closed": "Proxy đóng kết nối khi chưa xác nhận đích. Hãy kiểm tra lại máy chủ proxy.",
        "proxy_auth": "Proxy từ chối xác thực. Kiểm tra tên đăng nhập và mật khẩu.",
        "timeout": "Hết thời gian chờ kết nối proxy.",
        "tls": "Không thể xác minh kết nối TLS với proxy HTTPS.",
        "proxy_unavailable": "Proxy không hoạt động hoặc từ chối kết nối đến đích.",
    }

    def __init__(self, code: str):
        self.code = code if code in self._messages else "proxy_unavailable"
        super().__init__(self._messages[self.code])


async def _http_connect(reader, writer, host, username, password):
    target = f"[{host}]:443" if ":" in host else f"{host}:443"
    headers = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
    if username or password:
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        headers.append("Proxy-Authorization: Basic " + encoded)
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
    await writer.drain()
    response = await reader.readuntil(b"\r\n\r\n")
    status = response.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[0] not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise ProxyError("proxy_unavailable")
    if status[1] in (b"407", b"401"):
        raise ProxyError("proxy_auth")
    if status[1] in (b"408", b"504"):
        raise ProxyError("timeout")
    if status[1] != b"200":
        raise ProxyError("proxy_unavailable")


async def _socks_connect(reader, writer, host, username, password):
    method = 2 if username or password else 0
    writer.write(bytes([5, 1, method]))
    await writer.drain()
    version, chosen = await reader.readexactly(2)
    if version != 5:
        raise ProxyError("proxy_unavailable")
    if chosen != method:
        raise ProxyError("proxy_auth")
    if method == 2:
        user, secret = username.encode(), password.encode()
        if not (1 <= len(user) <= 255 and 1 <= len(secret) <= 255):
            raise ProxyError("proxy_auth")
        writer.write(bytes([1, len(user)]) + user + bytes([len(secret)]) + secret)
        await writer.drain()
        if await reader.readexactly(2) != b"\x01\x00":
            raise ProxyError("proxy_auth")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        address = bytes([3, len(host)]) + host.encode("ascii")
    else:
        address = bytes([1 if ip.version == 4 else 4]) + ip.packed
    writer.write(b"\x05\x01\x00" + address + (443).to_bytes(2, "big"))
    await writer.drain()
    version, result, _, atyp = await reader.readexactly(4)
    if version != 5 or result != 0:
        raise ProxyError("timeout" if result == 6 else "proxy_unavailable")
    if atyp == 3:
        length = (await reader.readexactly(1))[0]
    elif atyp in (1, 4):
        length = 4 if atyp == 1 else 16
    else:
        raise ProxyError("proxy_unavailable")
    await reader.readexactly(length + 2)


async def _copy(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


class ProxyTunnel:
    """One short-lived, fail-closed proxy for one account operation."""

    def __init__(self, config: dict, timeout: float = 10):
        self._config = dict(config)
        self._timeout = timeout
        self._error = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="proxy-relay")
        self._loop = None
        self._url = None

    @property
    def url(self) -> str:
        self.check()
        return self._url

    def check(self):
        if self._error:
            raise ProxyError(self._error)
        if not self._url or not self._thread.is_alive():
            raise ProxyError("proxy_unavailable")

    def start(self):
        self._thread.start()
        if not self._ready.wait(self._timeout):
            self.close()
            raise ProxyError("timeout")
        self.check()
        return self

    __enter__ = start

    def close(self):
        if self._thread.is_alive():
            if self._loop:
                try:
                    self._loop.call_soon_threadsafe(self._stop.set)
                except RuntimeError:  # Event loop already closed.
                    pass
            self._thread.join(timeout=2)
        self._config.clear()

    def __exit__(self, *_):
        self.close()

    def _run(self):
        try:
            # The Windows Proactor can raise WinError 10054 while closing a
            # rejected CONNECT socket. Use a selector local to this relay only.
            if sys.platform == "win32" and sys.version_info >= (3, 11):
                with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                    runner.run(self._serve())
            else:
                asyncio.run(self._serve())
        except Exception:
            self._error = self._error or "proxy_unavailable"
        finally:
            self._ready.set()

    async def _serve(self):
        self._stop = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        protocol = self._config["protocol"]
        if protocol not in ("http", "https", "socks5"):
            raise ProxyError("proxy_unavailable")
        self._tls = ssl.create_default_context() if protocol == "https" else None
        server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=16384)
        async with server:
            self._url = "http://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
            self._ready.set()
            await self._stop.wait()
        # asyncio.run cancels all connection tasks on return, including
        # established WebSockets, on either shutdown or upstream failure.

    async def _connect(self, host):
        cfg = self._config
        reader, writer = await asyncio.open_connection(cfg["host"], cfg["port"], ssl=self._tls)
        try:
            handshake = _socks_connect if cfg["protocol"] == "socks5" else _http_connect
            await handshake(reader, writer, host, cfg.get("username") or "", cfg.get("password") or "")
            return reader, writer
        except BaseException:
            writer.close()
            raise

    async def _client(self, reader, writer):
        upstream = None
        try:
            # Never forward client headers, plaintext HTTP, or non-HTTPS ports.
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self._timeout)
            match = re.fullmatch(
                rb"CONNECT ([a-zA-Z0-9.-]{1,253}|\[[a-fA-F0-9:]+\]):443 HTTP/1\.[01]",
                headers.split(b"\r\n", 1)[0],
            )
            if not match:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            host = match[1].decode("ascii").strip("[]")
            try:
                remote, upstream = await asyncio.wait_for(self._connect(host), self._timeout)
            except Exception as exc:
                if isinstance(exc, ProxyError):
                    code = exc.code
                elif isinstance(exc, asyncio.IncompleteReadError):
                    code = "proxy_closed"
                elif isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                    code = "timeout"
                elif isinstance(exc, ssl.SSLError):
                    code = "tls"
                else:
                    code = "proxy_unavailable"
                self._error = self._error or code
                self._stop.set()
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            pipes = [asyncio.create_task(_copy(reader, upstream)),
                     asyncio.create_task(_copy(remote, writer))]
            try:
                await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in pipes:
                    task.cancel()
                await asyncio.gather(*pipes, return_exceptions=True)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            # Browsers may abandon preconnected sockets before sending CONNECT.
            pass
        finally:
            if upstream:
                upstream.close()
            writer.close()
