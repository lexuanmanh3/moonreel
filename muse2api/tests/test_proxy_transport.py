"""Loopback-only tests. Run with python tests/test_proxy_transport.py."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from proxy_transport import ProxyError, ProxyTunnel


@contextmanager
def relay(handler, protocol="http", *, auth=True, timeout=3):
    with ThreadPoolExecutor(max_workers=1) as executor, socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(4)
        server.listen()

        def accept():
            with server.accept()[0] as conn:
                conn.settimeout(4)
                handler(conn)

        cfg = dict(protocol=protocol, host="127.0.0.1", port=server.getsockname()[1])
        if auth:
            cfg.update(username="fixture", password="test:only")
        with ProxyTunnel(cfg, timeout=timeout) as tunnel:
            future = executor.submit(accept)
            yield tunnel
            future.result(timeout=5)


def client(tunnel):
    addr = urlsplit(tunnel.url)
    return socket.create_connection((addr.hostname, addr.port), timeout=4)


CONNECT = b"CONNECT muse.invalid:443 HTTP/1.1\r\nHost: muse.invalid:443\r\n"
ACCEPT = b"HTTP/1.1 200 Connection Established\r\n\r\n"


def headers(conn):
    with conn.makefile("rb") as stream:
        result = b""
        while (line := stream.readline()) and line != b"\r\n":
            result += line
        return result


class TransportTests(unittest.TestCase):
    def upstream_http(self, conn):
        basic = base64.b64encode(b"fixture:test:only")
        self.assertEqual(headers(conn), CONNECT + b"Proxy-Authorization: Basic " + basic + b"\r\n")
        conn.sendall(ACCEPT)
        self.assertEqual(conn.recv(10), b"hello")
        conn.sendall(b"world")

    def exercise(self, tunnel):
        with client(tunnel) as conn:
            conn.sendall(CONNECT + b"X-Ignore: ignore\r\n\r\n")
            self.assertEqual(headers(conn), ACCEPT[:-2])
            conn.sendall(b"hello")
            self.assertEqual(conn.recv(10), b"world")
        tunnel.check()

    def failure(self, tunnel, code):
        with client(tunnel) as conn:
            conn.sendall(CONNECT + b"\r\n")
            reply = conn.recv(1024)
        self.assertNotIn(b"test:only", reply)
        self.assertNotIn(b"200", reply)
        with self.assertRaises(ProxyError) as info:
            tunnel.check()
        self.assertEqual(info.exception.code, code)
        self.assertNotIn("test:only", str(info.exception))

    def test_http(self):
        with relay(self.upstream_http) as tunnel:
            self.exercise(tunnel)
        with self.assertRaises(ProxyError):
            tunnel.check()

    def test_socks_auth_remote_dns(self):
        def upstream(conn):
            with conn.makefile("rb") as stream:
                self.assertEqual(stream.read(3), b"\x05\x01\x02")
                conn.sendall(b"\x05\x02")
                self.assertEqual(stream.read(19), b"\x01\x07fixture\x09test:only")
                conn.sendall(b"\x01\x00")
                self.assertEqual(stream.read(19), b"\x05\x01\x00\x03\x0cmuse.invalid\x01\xbb")
                conn.sendall(b"\x05\x00\x00\x01" + bytes(6))
                self.assertEqual(stream.read(5), b"hello")
                conn.sendall(b"world")

        with relay(upstream, "socks5") as tunnel:
            self.exercise(tunnel)

    def test_socks_auth_error(self):
        def upstream(conn):
            conn.recv(3)
            conn.sendall(b"\x05\xff")

        with relay(upstream, "socks5", auth=False) as tunnel:
            self.failure(tunnel, "proxy_auth")

    def test_concurrent_relays_do_not_share_failure_or_credentials(self):
        def reject(conn):
            self.assertEqual(headers(conn), CONNECT)
            conn.sendall(b"HTTP/1.1 407 Unauthorized\r\n\r\n")

        with relay(self.upstream_http) as first, relay(reject, auth=False) as second:
            self.assertNotEqual(first.url, second.url)
            self.failure(second, "proxy_auth")
            self.exercise(first)

    def test_unreachable_upstream_fails_without_resolving_destination(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            cfg = dict(protocol="http", host="127.0.0.1", port=unused.getsockname()[1])
            with ProxyTunnel(cfg) as tunnel, patch(
                    "socket.getaddrinfo", wraps=socket.getaddrinfo) as resolve:
                self.failure(tunnel, "proxy_unavailable")
                self.assertTrue(all(call.args[0] == "127.0.0.1" for call in resolve.call_args_list))

    def test_proxy_errors(self):
        for status, code in ((407, "proxy_auth"), (504, "timeout"), (502, "proxy_unavailable")):
            def refuse(conn):
                headers(conn)
                conn.sendall(f"HTTP/1.1 {status} test:only\r\n\r\n".encode())

            with self.subTest(status=status), relay(refuse) as tunnel:
                self.failure(tunnel, code)

    def test_proxy_timeout(self):
        def hang(conn):
            headers(conn)
            time.sleep(0.5)

        with relay(hang, timeout=0.25) as tunnel:
            self.failure(tunnel, "timeout")

    def test_slow_handshake_succeeds_with_longer_timeout(self):
        """A slow socks/http exit can need more than a few seconds for one
        CONNECT; the configured timeout must actually raise that ceiling."""
        def slow(conn):
            headers(conn)
            time.sleep(0.5)
            conn.sendall(ACCEPT)
            conn.recv(10)
            conn.sendall(b"world")

        with relay(slow, timeout=2) as tunnel:
            self.exercise(tunnel)

    def test_rejects_plaintext_and_wrong_ports(self):
        with ProxyTunnel(dict(protocol="http", host="127.0.0.1", port=1)) as tunnel:
            for request in [b"GET http://muse.invalid/ HTTP/1.1", b"CONNECT localhost:80 HTTP/1.1"]:
                with client(tunnel) as conn:
                    conn.sendall(request + b"\r\n\r\n")
                    self.assertIn(b"403", conn.recv(1024))
                tunnel.check()

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for temporary TLS certificate")
    def test_https_proxy_and_destination_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = str(Path(tmp) / "cert.pem")
            key = str(Path(tmp) / "key.pem")
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=muse.invalid", "-addext", "subjectAltName=DNS:muse.invalid,IP:127.0.0.1",
                "-keyout", key, "-out", cert,
            ], capture_output=True, check=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)

            def tls_upstream(conn):
                with context.wrap_socket(conn, server_side=True) as secure:
                    self.upstream_http(secure)

            def untrusted(conn):
                with self.assertRaises(ssl.SSLError):
                    context.wrap_socket(conn, server_side=True)

            def destination(conn):
                self.assertEqual(headers(conn), CONNECT)
                conn.sendall(ACCEPT)
                with context.wrap_socket(conn, server_side=True) as secure:
                    self.assertIn(b"GET /api/session HTTP/1.1", headers(secure))
                    secure.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

            with relay(untrusted, "https") as tunnel:
                self.failure(tunnel, "tls")
            with patch.dict(os.environ, SSL_CERT_FILE=cert), relay(tls_upstream, "https") as tunnel:
                self.exercise(tunnel)
            with relay(destination, auth=False) as tunnel, requests.Session() as session:
                session.trust_env = False
                session.proxies = {"https": tunnel.url}
                result = session.get("https://muse.invalid/api/session", verify=cert, timeout=4)
                self.assertEqual(result.text, "ok")
                tunnel.check()


if __name__ == "__main__":
    unittest.main()
