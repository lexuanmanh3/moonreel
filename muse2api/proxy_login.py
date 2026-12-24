"""A regular login window backed by a separate, persistent Chrome profile per account."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from cdp import CDP
from engine import MuseConnectionError, MuseAuthError


class LoginWindow:
    def __init__(self, cfg, tunnel, account_id):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", account_id):
            raise MuseConnectionError("browser", "Mã hồ sơ Chrome không hợp lệ.")
        self.cfg = cfg
        self.tunnel = tunnel
        self.proc = self.browser = None
        root = Path(cfg.profile_root).resolve()
        self.profile = root / ("account-" + account_id)
        if self.profile.resolve() != self.profile:
            raise MuseConnectionError("browser", "Thư mục Chrome không thuộc hồ sơ đã chọn.")
        self.port = None

    def __enter__(self):
        try:
            self._launch()
            return self
        except Exception:
            self.close()
            raise

    def _launch(self):
        proxy_url = self.tunnel.url
        if not re.fullmatch(r"http://127\.0\.0\.1:\d+", proxy_url):
            raise MuseConnectionError("proxy_required", "Thiếu kết nối proxy nội bộ.")
        self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        active = self.profile / "DevToolsActivePort"
        previous = active.read_bytes() if active.is_file() else None
        args = [
            self.cfg.chromium, "--new-window", "--no-first-run", "--disable-background-mode",
            "--disable-session-crashed-bubble",
            "--no-default-browser-check", "--disable-background-networking",
            "--disable-extensions", "--disable-sync", "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "--proxy-server=" + proxy_url, "--proxy-bypass-list=<-loopback>",
            "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
            "--user-data-dir=" + str(self.profile), "about:blank",
        ]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("MUSE2API_") and k != "DATABASE_URL"}
        self.proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            self.check()
            try:
                port_data = active.read_bytes()
            except (FileNotFoundError, PermissionError):
                port_data = None
            # A previous browser can leave a stale port file. Never attach to that endpoint.
            if port_data and port_data != previous:
                lines = port_data.decode("ascii").splitlines()
                if len(lines) >= 2 and re.fullmatch(r"/devtools/browser/[\w-]+", lines[1]):
                    self.port = int(lines[0])
                    if not self.browser:
                        self.browser = CDP(f"ws://127.0.0.1:{self.port}{lines[1]}", timeout=6)
                    targets = self.browser.send("Target.getTargets")["result"]["targetInfos"]
                    if any(t["type"] == "page" and t.get("url") == "about:blank" for t in targets):
                        return
            time.sleep(.15)
        raise MuseConnectionError("browser", "Chrome khởi động quá lâu. Hãy thử lại.")

    def check(self):
        self.tunnel.check()
        if self.proc.poll() is not None:
            raise MuseConnectionError("closed", "Cửa sổ đăng nhập đã đóng. Phiên cũ được giữ nguyên.")

    def _page(self, *, initial=False):
        for tab in self.browser.send("Target.getTargets")["result"]["targetInfos"]:
            if tab["type"] != "page":
                continue
            url = tab.get("url", "")
            if (url == "about:blank" if initial else urlsplit(url)[:2] == ("https", "muse.ai")):
                page = CDP(f"ws://127.0.0.1:{self.port}/devtools/page/{tab['targetId']}", timeout=30)
                page.check = self.tunnel.check
                return page
        raise MuseAuthError("Hãy hoàn thành đăng nhập và giữ trang https://muse.ai/ mở.")

    def open_muse(self, expected_ip, lookup_url, cancelled=None):
        """Validate Chrome's own egress before navigating to Muse."""
        page = self._page(initial=True)
        try:
            result = page.send("Page.navigate", {"url": lookup_url})["result"]
            if result.get("errorText"):
                raise MuseConnectionError("lookup", "Chrome không tải được trang kiểm tra IP qua proxy.")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                raw = page.js("location.origin === 'https://ipwho.is' && document.readyState === 'complete'"
                              " && document.body && (document.querySelector('pre') || document.body).innerText")
                if isinstance(raw, str) and raw:
                    try:
                        info = json.loads(raw)
                    except ValueError:
                        info = {}
                    if not isinstance(info, dict) or info.get("success") is not True:
                        break
                    if expected_ip and info.get("ip") != expected_ip:
                        raise MuseConnectionError("ip_changed", "IP đầu ra đã đổi. Hãy chọn Đổi IP để xác nhận IP mới.")
                    if cancelled and cancelled.is_set():
                        return
                    self.check()
                    nav = page.send("Page.navigate", {"url": "https://muse.ai/"})["result"]
                    if nav.get("errorText"):
                        raise MuseConnectionError("network", "Chrome không mở được Muse qua proxy.")
                    return
                time.sleep(.25)
            raise MuseConnectionError("lookup", "Chưa xác minh được IP trong Chrome. Chưa mở Muse.")
        finally:
            page.close()

    def verify(self, engine):
        self.check()
        page = self._page()
        try:
            jar = page.send("Network.getCookies", {"urls": ["https://muse.ai/"]})["result"]["cookies"]
        finally:
            page.close()
        jar = [c for c in jar if c["domain"].lstrip(".") == "muse.ai" and c["value"]]
        cookies = {c["name"]: c["value"] for c in jar}
        if not cookies.get("hatch_sess"):
            raise MuseAuthError("Chưa thấy phiên Muse. Đăng nhập xong rồi bấm lưu lại.")
        expires = {c["name"]: int(c["expires"]) for c in jar if c.get("expires", -1) > 0}
        return engine.renew_session_http(cookies, expires, wake_vm=False)

    def close(self):
        if self.browser:
            try:
                self.browser.send("Browser.close", timeout=2)
            except Exception:
                pass
            self.browser.close()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)

    def __exit__(self, *_):
        self.close()
