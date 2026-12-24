"""Offline ASGI integration with temporary storage, a local proxy and fake Muse sessions."""
import asyncio
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_async_images import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Reject(socketserver.StreamRequestHandler):
    def handle(self):
        self.server.requests.append(self.rfile.readline(4096).split()[1])
        while self.rfile.readline(4096) not in (b"", b"\r\n"):
            pass
        self.wfile.write(b"HTTP/1.1 407 Unauthorized\r\nConnection: close\r\n\r\n")


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, MUSE2API_HOME=tmp.name,
                                     MUSE2API_PROFILE_ROOT=tmp.name, MUSE2API_KEY="test-only"))
        import app
        from config import Config
        self.api = app
        cfg = Config()
        cfg.ensure_dirs()
        store = app.Store(cfg)
        self.enterContext(patch.multiple(app, CFG=cfg, store=store,
                                        engine=app.MuseEngine(cfg), ACCOUNT_POOL=app.AccountPoolManager(store)))
        self.client = Client(app.app, {"Authorization": "Bearer test-only"})
        self.acc = store.add_account({"hatch_sess": "private-cookie"})
        self.other = store.add_account({"hatch_sess": "other-cookie"})
        self.path = "/admin/accounts/" + self.acc["id"]
        self.url = self.path + "/proxy"
        self.server = self.enterContext(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Reject))
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.address = f"127.0.0.1:{self.server.server_address[1]}"

    async def save(self, data=None, status=200):
        data = data or {"quick": self.address + ":fixture:private-pass"}
        response = await self.client.request("PUT", self.url, json_data=data)
        self.assertEqual(response.status_code, status)
        self.assertNotIn(b"private-pass", response.body)
        self.assertNotIn(b"private-cookie", response.body)
        return response.json().get("proxy")

    async def test_formats_persistence_auth_and_redaction(self):
        for quick, protocol, password in [
                ("192.0.2.1:8080", "http", ""),
                ("192.0.2.1:8080:user:private-pass:2", "http", "private-pass:2"),
                ("http://user:private-pass@192.0.2.1:8080", "http", "private-pass"),
                ("https://user:private-pass@192.0.2.1:8080", "https", "private-pass"),
                ("socks5://user:private-pass%40%3A@192.0.2.1:8080", "socks5", "private-pass@:")]:
            public = await self.save({"quick": quick, "name": "US"})
            self.assertEqual(public["protocol"], protocol)
            self.assertEqual(public["has_password"], bool(password))
            self.assertNotIn("password", public)
            saved = self.api.Store(self.api.CFG).get_account(self.acc["id"])
            self.assertEqual(saved["proxy"]["password"], password)
        self.assertIsNone(self.other.get("proxy"))
        for response in (await self.client.get("/admin/accounts"), await self.client.get("/admin/status"),
                         await self.client.request("PATCH", self.path, json_data={"label": "x"})):
            self.assertNotIn(b"private-pass", response.body)
            self.assertNotIn(b"private-cookie", response.body)
        bad = {"quick": "https://user:private-pass@bad:65536"}
        await self.save(bad, 400)
        await self.save(dict(**bad, enabled="no"), 422)
        denied = await self.client.request("PUT", self.url, json_data=bad, headers={"Authorization": ""})
        self.assertEqual(denied.status_code, 401)
        manual = dict(protocol="socks5", host="192.0.2.1", port=8080, username="user", enabled=False)
        self.assertFalse((await self.save(manual))["enabled"])
        self.assertEqual(self.acc["proxy"]["password"], "private-pass@:")
        await self.save(dict(manual, host="other.invalid"), 400)
        self.assertFalse((await self.save(dict(manual, username="", clear_password=True)))["has_password"])
        with self.api.ACCOUNT_POOL.manage(self.acc["id"]):
            await self.save(manual, 409)
            self.assertEqual((await self.client.request("DELETE", self.url)).status_code, 409)
        self.assertEqual((await self.client.request("DELETE", self.url)).status_code, 200)
        self.assertIsNone(self.api.Store(self.api.CFG).get_account(self.acc["id"])["proxy"])
        self.assertEqual(self.acc["cookies"]["hatch_sess"], "private-cookie")

    async def test_denial_stops_jobs_and_keepalive(self):
        app = self.api
        await self.save()
        aid = self.acc["id"]
        self.acc.update(ok=True, synced_at=2**31)
        with patch.object(app.engine, "start") as browser, patch("requests.get") as direct:
            for suffix in ("/test", "/test-muse"):
                test = (await self.client.post(self.url + suffix)).json()
                self.assertFalse(test["ok"])
                self.assertEqual(test["code"], "proxy_auth")
            self.assertFalse(app._probe_account_sync(aid)["ok"])
            self.assertTrue(self.acc["ok"])
            for kind in ("image", "video"):
                with self.assertRaisesRegex(app.ProxyJobError, "MUSE_PROXY_ERROR"):
                    app._run_generation("fixture", kind, timeout=5, account_id=aid)
            with self.assertRaisesRegex(app.ProxyJobError, "MUSE_PROXY_ERROR"):
                list(app.safe_chat_stream(self.acc["cookies"], "fixture", None, 5, aid))
            self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
            self.assertEqual(self.other["use_count"], 0)
            self.assertEqual(self.server.requests, [b"ipwho.is:443"] + [b"muse.ai:443"] * 5)
            browser.assert_not_called()
            direct.assert_not_called()

    async def test_ip_and_muse_disabled_proxy(self):
        app = self.api
        engine = app.engine
        await self.save({"quick": self.address, "enabled": False})
        calls = []
        status = 200

        def respond(session, method, url, **kwargs):
            self.assertFalse(session.trust_env)
            self.assertEqual(session.proxies["https"], engine.tunnel.url)
            self.assertTrue(session.verify)
            self.assertFalse(kwargs["allow_redirects"])
            calls.append(url)
            if "/api/session" in url:
                self.assertEqual(kwargs["headers"]["Cookie"], "hatch_sess=private-cookie")
                return SimpleNamespace(status_code=status, json=lambda: {"status": "assigned"}, cookies=[])
            self.assertNotIn("Cookie", kwargs.get("headers", {}))
            return SimpleNamespace(status_code=200, json=lambda: {
                "success": True, "ip": "8.8.8.8", "country_code": "US", "country": "USA"})

        with patch("requests.Session.request", new=respond), patch.object(engine, "start"), \
                patch.object(engine, "ensure_page") as page, patch.object(engine, "generate") as generate:
            test = (await self.client.post(self.url + "/test")).json()
            self.assertEqual(test["country"], "United States")
            self.assertEqual(test["ip"], "8.8.8.8")
            self.assertGreaterEqual(test["latency_ms"], 0)
            self.assertEqual((await self.client.post(self.url + "/test-muse")).status_code, 400)
            with self.assertRaisesRegex(app.ProxyError, "proxy"):
                with engine.account_route(self.acc):
                    self.fail("Kết nối trực tiếp bị cấm")
            await self.save({"quick": self.address, "enabled": True})
            for status, code in [(401, "cookie"), (403, "access"), (429, "access"), (502, "network"), (200, "ok")]:
                result = (await self.client.post(self.url + "/test-muse")).json()
                self.assertEqual(result["code"], code)
                self.assertEqual(result["ok"], code == "ok")
            page.assert_called_once()
            self.assertEqual(page.call_args.kwargs["account_id"], self.acc["id"])
            self.assertEqual(calls[-2:], ["https://muse.ai/", "https://muse.ai/api/session"])
            generate.assert_not_called()
            self.assertTrue(self.acc["proxy"]["enabled"])
            self.assertEqual(self.acc["proxy"]["last_test"], test)
            self.assertEqual(self.acc["proxy"]["last_muse_test"], result)
            self.assertIsNone(engine.tunnel)

    async def test_muse_test_wakes_vm_before_page_and_logs_reason(self):
        app = self.api
        engine = app.engine
        await self.save()
        steps = []
        wake_status = 200

        def respond(session, method, url, **kwargs):
            steps.append(url.removeprefix("https://muse.ai"))
            return SimpleNamespace(status_code=wake_status if url.endswith("/wake") else 200, cookies=[],
                                   json=lambda: {"status": "assigned", "vm_id": "abc", "vm_state": "UNKNOWN"})

        with patch("requests.Session.request", new=respond), patch.object(engine, "start"), \
                patch.object(engine, "ensure_page", side_effect=lambda *a, **k: steps.append("page")):
            with self.assertLogs("muse2api", "INFO") as logs:
                self.assertTrue((await self.client.post(self.url + "/test-muse")).json()["ok"])
            self.assertEqual(steps, ["/", "/api/session", "/api/hatch/vm/wake", "page"])
            self.assertIn("code=ok", "\n".join(logs.output))
            for wake_status, code in [(401, "cookie"), (429, "access")]:
                with self.assertLogs("muse2api", "WARNING") as logs:
                    result = (await self.client.post(self.url + "/test-muse")).json()
                self.assertEqual(result["code"], code)
                text = "\n".join(logs.output)
                self.assertIn(f"code={code}", text)
                self.assertIn(f"HTTP {wake_status}", text)
                self.assertNotIn("private-", text)
            self.assertEqual(steps.count("page"), 1)

    async def test_keepalive_reports_code(self):
        app = self.api
        await self.save()
        for error, code in [(app.MuseAuthError("x"), "cookie"), (app.MuseConnectionError("access", "x"), "access"),
                            (ValueError("private-cookie"), "ValueError")]:
            with patch.object(app.engine, "renew_session_http", side_effect=error):
                self.assertEqual(app._probe_account_sync(self.acc["id"])["code"], code)
        with app.ACCOUNT_POOL.manage(self.acc["id"]):
            self.assertEqual(app._probe_account_sync(self.acc["id"])["code"], "http_409")

    async def test_generation_uses_single_route_and_no_plain_tab(self):
        app = self.api
        engine = app.engine
        await self.save()
        routes = []

        def respond(session, method, url, **kwargs):
            routes.append((url, session.proxies["https"]))
            return SimpleNamespace(status_code=200, cookies=[], content=b"fixture", headers={},
                                   json=lambda: {"status": "assigned", "vm_id": "abc"})

        def run(*args, **kwargs):
            engine._normalize_image("https://image.invalid/ref")
            self.assertEqual({url for _, url in routes}, {engine.tunnel.url})
            raise app.ProxyError("timeout")

        with patch("requests.Session.request", new=respond), patch.object(engine, "start"), \
                patch.object(engine, "generate", side_effect=run) as generate:
            with self.assertRaisesRegex(app.ProxyJobError, "MUSE_PROXY_ERROR"):
                app._run_generation("fixture", "image", 15)
            self.assertEqual(generate.call_count, 1)
            self.assertEqual([url for url, _ in routes], ["https://muse.ai/api/session",
                             "https://muse.ai/api/hatch/vm/wake", "https://image.invalid/ref"])
            self.assertIsNone(engine.tunnel)
        with engine.account_route(self.acc), patch("requests.put") as direct:
            with self.assertRaises(app.MuseConnectionError):
                engine._open_page()
            direct.assert_not_called()

    async def test_manual_ip_change_stops_work_and_preserves_cookies(self):
        await self.save()
        aid = self.acc["id"]
        app = self.api
        url = self.url + "/change-ip/"
        before = dict(self.acc["cookies"])
        proxy = dict(self.acc["proxy"], last_test={"ip": "8.8.8.8", "ok": True},
                     last_muse_test={"ok": True})
        app.store.set_proxy(aid, proxy)
        with app.ACCOUNT_POOL.manage(aid):
            self.assertEqual((await self.client.post(url + "start", json={})).status_code, 409)
        started = await self.client.post(url + "start", json={})
        token = started.json()["proxy"]["change_id"]
        body = dict(change_id=token)
        self.assertFalse(app.Store(app.CFG).public_account(self.acc)["routable"])
        self.assertIsNone(app.Store(app.CFG).pick_account())
        self.assertEqual((await self.client.post(self.url + "/test-muse")).status_code, 409)
        self.assertEqual((await self.client.post(url + "confirm", json={})).status_code, 409)
        self.assertFalse(app._probe_account_sync(aid)["ok"])
        with patch.object(app, "_test_exit", return_value={"ip": "1.1.1.1", "country": "Australia"}), \
             patch.object(app.engine, "renew_session_http") as session:
            preview = await self.client.post(url + "preview", json=body)
            self.assertEqual(preview.json()["previous_ip"], "8.8.8.8")
            self.assertEqual(preview.json()["result"]["ip"], "1.1.1.1")
            self.assertEqual(self.acc["proxy"]["last_test"]["ip"], "8.8.8.8")
            self.assertNotIn(b"private-pass", preview.body)
            wrong = await self.client.post(url + "confirm", json=dict(body, expected_ip="8.8.4.4"))
            self.assertEqual(wrong.status_code, 409)
            confirmed = await self.client.post(url + "confirm", json=dict(body, expected_ip="1.1.1.1"))
            self.assertEqual(confirmed.status_code, 200)
            self.assertNotIn(b"private-pass", confirmed.body)
            self.assertTrue(app.can_run(self.acc))
            self.assertEqual(self.acc["proxy"]["password"], "private-pass")
            self.assertEqual(self.acc["proxy"]["last_test"]["ip"], "1.1.1.1")
            self.assertIsNone(self.acc["proxy"]["last_muse_test"])
            self.assertEqual(self.acc["cookies"], before)
            session.assert_not_called()

    async def test_manual_ip_change_cancel_and_replace_endpoint(self):
        await self.save()
        app = self.api
        url = self.url + "/change-ip/"
        async def start():
            return (await self.client.post(url + "start", json={})).json()["proxy"]["change_id"]
        token = await start()
        with patch.object(app, "_test_exit", side_effect=app.ProxyError("timeout")):
            cancel = await self.client.post(url + "cancel", json={"change_id":token})
            self.assertFalse(cancel.json()["proxy"]["enabled"])
            self.assertFalse(app.can_run(self.acc))
        body = dict(change_id=await start(), candidate={"quick": "socks5://127.0.0.1:60001"})
        with patch.object(app, "_test_exit", return_value={"ip": "8.8.4.4", "country": "United States"}):
            preview = (await self.client.post(url + "preview", json=body)).json()
            self.assertEqual(preview["candidate"]["port"], 60001)
            self.assertEqual(self.acc["proxy"]["protocol"], "http")
            actual = await self.client.post(url + "confirm", json=dict(body, expected_ip="8.8.4.4"))
            self.assertEqual(actual.status_code, 200)
            self.assertTrue(app.can_run(self.acc))
            self.assertEqual(self.acc["proxy"]["protocol"], "socks5")
            self.assertEqual(self.acc["proxy"]["password"], "")
            self.assertEqual(self.acc["cookies"]["hatch_sess"], "private-cookie")
            cancel = await self.client.post(url + "cancel", json={"change_id":await start()})
            self.assertTrue(cancel.json()["proxy"]["enabled"])

    async def test_failed_video_never_appears_completed(self):
        app = self.api
        image = app.store.create_task("image", "fixture")
        app.store.update_task(image["id"], status="completed", url="fixture.png")
        self.assertEqual((await self.client.get("/v1/videos/" + image["id"])).status_code, 404)
        fake = {"filename": "missing.mp4", "size": 200, "kind": "video"}
        with patch.object(app, "_run_generation", return_value=(fake, self.acc["id"])):
            tid = (await self.client.post("/v1/videos", json={"prompt": "fixture"})).json()["id"]
            for _ in range(100):
                task = (await self.client.get("/v1/videos/" + tid)).json()
                if task["status"] == "failed":
                    break
                self.assertNotEqual(task["status"], "completed")
                await asyncio.sleep(0.01)
            self.assertEqual(task["status"], "failed")
            self.assertTrue(task["error"].startswith("[MUSE_VIDEO_INVALID]"))
            self.assertNotIn("video", task)


if __name__ == "__main__":
    unittest.main()
