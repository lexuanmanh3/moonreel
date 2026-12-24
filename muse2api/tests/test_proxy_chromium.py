"""Offline integration with real headless Chromium, CDP and two loopback proxies."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import MuseEngine
from proxy_transport import ProxyError


CHROMIUM = next((shutil.which(exe) for exe in (
    os.environ.get("MUSE2API_CHROMIUM"), "chromium", "google-chrome", "chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
) if exe and shutil.which(exe)), None)


class Handler(socketserver.StreamRequestHandler):
    timeout = 4

    def handle(self):
        try:
            if self.rfile.peek(1)[:1] == b"\x16":  # TLS directly to our DNS trap
                self.server.seen.append(("direct", False))
                return
            line = self.rfile.readline(4096)
            if not line:
                return
            auth = False
            while (header := self.rfile.readline(4096)) and header != b"\r\n":
                if header.startswith(b"Proxy-Authorization: Basic "):
                    auth = header.strip().endswith(self.server.expected)
            if b".invalid" not in line:
                # Chromium can preconnect to built-in services during startup.
                # End such tunnels here, before TLS, without contacting anything.
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                return
            self.server.seen.append((line.split()[1].decode("ascii"), auth))
            self.server.arrived.set()
            self.wfile.write(b"HTTP/1.1 %d Blocked\r\nConnection: close\r\n\r\n" % self.server.status)
        except OSError:
            pass


@contextmanager
def local_server(label, status):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        server.arrived = threading.Event()
        server.seen = []
        server.expected = base64.b64encode((label + ":fixture-" + label).encode())
        server.status = status
        server.port = server.server_address[1]
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def isolated_browser(trap):
    with tempfile.TemporaryDirectory() as home:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        engine = MuseEngine(SimpleNamespace(
            profile_dir=os.path.join(home, "profile"), data_dir=home, download_dir=home,
            home_dir=home, extra_path="", cdp_port=port, chromium=CHROMIUM,
        ))
        launch = subprocess.Popen

        def offline(args, **kwargs):
            # Any accidental fallback meets a recording loopback proxy or a
            # loopback TLS listener. All other name resolution is disabled.
            args = args[:-1] + [
                f"--proxy-server=http://127.0.0.1:{trap.port}",
                f"--host-resolver-rules=MAP *.invalid 127.0.0.1:{trap.port}, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                args[-1],
            ]
            # Chrome helper processes can hold an inherited log handle after shutdown.
            kwargs["stdout"] = kwargs["stderr"] = subprocess.DEVNULL
            return launch(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)

        try:
            with patch("engine.subprocess.Popen", side_effect=offline):
                engine.start()
            yield engine
        finally:
            try:
                if engine.browser and engine.proc:
                    engine.browser.send("Browser.close", timeout=5)
                    engine.proc.wait(timeout=10)
            finally:
                engine.stop()
                if engine._log:
                    engine._log.close()


@unittest.skipUnless(CHROMIUM, "Chromium required for integration test")
class BrowserProxyTests(unittest.TestCase):
    def test_parallel_https_and_wss_isolation(self):
        barrier = threading.Barrier(2, timeout=15)

        def run(engine, label, proxy, expected):
            account = dict(id=label, proxy=dict(
                enabled=True, protocol="http", host="127.0.0.1", port=proxy.port,
                username=label, password="fixture-" + label,
            ))
            context = None
            with self.assertRaises(ProxyError) as caught:
                with engine.account_route(account):
                    page = engine._open_page()
                    context = engine.current_context_id
                    url = "https://content.invalid/"
                    page.send("Network.setCookie", {"url": url, "name": "fixture", "value": label})
                    barrier.wait()
                    jar = page.send("Network.getCookies", {"urls": [url]})["result"]["cookies"]
                    self.assertEqual([(c["name"], c["value"]) for c in jar], [("fixture", label)])
                    barrier.wait()
                    if label == "alpha":
                        page.send("Page.navigate", {"url": "https://alpha.invalid/"})
                    else:
                        page.js("window.testSocket = new WebSocket('wss://beta.invalid/'); true")
                    self.assertTrue(proxy.arrived.wait(5), "Missing CONNECT from Chromium")
                    end = time.monotonic() + 3
                    while time.monotonic() < end:
                        engine.check_route()
                        time.sleep(0.02)
            self.assertEqual(caught.exception.code, expected)
            self.assertTrue(context)
            self.assertIsNone(engine.tunnel)
            self.assertIsNone(engine.page)
            return context

        with local_server("trap", 502) as trap, local_server("alpha", 407) as first, \
                local_server("beta", 504) as second, isolated_browser(trap) as engine:
            with ThreadPoolExecutor(2) as workers:
                a = workers.submit(run, engine, "alpha", first, "proxy_auth")
                b = workers.submit(run, engine, "beta", second, "timeout")
                self.assertNotEqual(a.result(timeout=30), b.result(timeout=30))
            self.assertEqual(set(first.seen), {("alpha.invalid:443", True)})
            self.assertEqual(set(second.seen), {("beta.invalid:443", True)})
            self.assertEqual(trap.seen, [])
            self.assertFalse(engine._active_contexts)


if __name__ == "__main__":
    unittest.main()
