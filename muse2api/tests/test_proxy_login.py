"""No live account, cookies, proxy or external network required."""
import asyncio
import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_async_images import Client
from test_proxy_chromium import CHROMIUM, local_server
from proxy_login import LoginWindow
from proxy_transport import ProxyError, ProxyTunnel


class LoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.dict(os.environ, MUSE2API_HOME=root, MUSE2API_PROFILE_ROOT=root,
                                     MUSE2API_KEY="test-only", MUSE2API_HOST="127.0.0.1"))
        import app
        from config import Config
        self.app = app
        cfg = Config()
        cfg.ensure_dirs()
        store = app.Store(cfg)
        self.enterContext(patch.multiple(app, CFG=cfg, store=store, LOGIN_STATUS={},
                                        engine=app.MuseEngine(cfg), ACCOUNT_POOL=app.AccountPoolManager(store)))
        async def local(scope, receive, send):
            await app.app({**scope, "client": ("127.0.0.1", 12345)}, receive, send)
        self.client = Client(local, {"Authorization": "Bearer test-only"})
        self.cfg = cfg
        self.store = store
        self.fake_proxy = {"quick": "127.0.0.1:1:mock:mock-secret", "name": "Hồ sơ"}

    async def create(self):
        r = await self.client.post("/admin/profiles", json=self.fake_proxy)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(b"mock-secret", r.body)
        account = r.json()["account"]
        self.assertEqual(account["cookie_count"], 0)
        self.assertFalse(account["routable"])
        self.aid = account["id"]
        self.base = "/admin/accounts/" + self.aid
        self.acc = self.store.get_account(self.aid)

    async def wait_for(self, state):
        for _ in range(200):
            result = (await self.client.get("/admin/accounts")).json()["login"]
            if result.get("state") == state and (state == "waiting" or not result["active"]):
                return result
            await asyncio.sleep(.03)
        self.fail(str(result))

    async def test_create_save_and_cancel_relogin(self):
        await self.create()
        self.assertIsNone(self.store.pick_account())
        self.assertEqual((await self.client.get("/readyz")).json()["accounts"], 0)
        with patch.object(self.app, "LoginWindow") as factory:
            window = factory.return_value.__enter__.return_value
            window.verify.side_effect = [
                self.app.MuseAuthError("Chưa đăng nhập"),
                {"ok": True, "cookies": {"hatch_sess": "test-private"}, "cookies_exp": {}},
            ]
            await self.client.post(self.base + "/login/start")
            await self.wait_for("waiting")
            window.open_muse.assert_called_once_with(None, self.app.LOOKUP_URL, self.app.LOGIN_CANCEL)
            window.verify.assert_not_called()
            self.assertEqual((await self.client.request("DELETE", self.base + "/proxy")).status_code, 409)
            self.assertEqual((await self.client.post(self.base + "/login/start")).status_code, 409)
            self.assertEqual((await self.client.post("/admin/accounts/other/login/save")).status_code, 409)
            await self.client.post(self.base + "/login/save")
            await self.wait_for("waiting")
            self.assertEqual(self.acc["cookies"], {})
            await self.client.post(self.base + "/login/save")
            await self.wait_for("saved")
            self.assertEqual(self.store.pick_account()["id"], self.aid)
            self.assertEqual(self.app.Store(self.cfg).get_account(self.aid)["cookies"]["hatch_sess"], "test-private")
            self.assertNotIn(b"test-private", (await self.client.get("/admin/accounts")).body)
            await self.client.post(self.base + "/login/start")
            await self.wait_for("waiting")
            await self.client.post(self.base + "/login/cancel")
            await self.wait_for("cancelled")
            self.assertEqual(window.verify.call_count, 2)
            self.assertEqual(self.acc["cookies"]["hatch_sess"], "test-private")
            self.assertFalse(self.app.ACCOUNT_POOL.busy_accounts)

    async def test_protected_import_and_validation(self):
        invalid = await self.client.post("/admin/profiles", json=dict(self.fake_proxy, enabled="abc"))
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn(b"mock-secret", invalid.body)
        with patch("requests.Session.request") as network:
            result = await self.client.post("/admin/accounts", json={"cookies": {"hatch_sess": "fixture"}})
            aid = result.json()["added"][0]["id"]
            self.assertIsNone(self.store.pick_account())
            self.assertFalse(self.app._probe_account_sync(aid)["ok"])
            self.assertEqual((await self.app.run_keepalive_all(force=True))["refreshed_count"], 0)
            with self.assertRaises(self.app.MuseAuthError):
                self.app._run_generation("fixture", "image", 1)
            network.assert_not_called()

    async def test_changed_ip_prevents_navigation(self):
        w = LoginWindow(self.cfg, MagicMock(), "one")
        page = MagicMock()
        page.send.return_value = {"result": {}}
        page.js.return_value = '{"success":true,"ip":"8.8.4.4"}'
        with patch.object(w, "_page", return_value=page):
            with self.assertRaises(self.app.MuseConnectionError) as fail:
                w.open_muse("8.8.8.8", self.app.LOOKUP_URL)
        self.assertEqual(fail.exception.code, "ip_changed")
        page.send.assert_called_once_with("Page.navigate", {"url": self.app.LOOKUP_URL})

    async def test_ip_check_then_manual_save_only_muse_cookies(self):
        w = LoginWindow(self.cfg, MagicMock(), "one")
        w.proc = MagicMock()
        w.proc.poll.return_value = None
        page = MagicMock()
        page.send.return_value = {"result": {}}
        page.js.return_value = '{"success":true,"ip":"8.8.8.8"}'
        with patch.object(w, "_page", return_value=page):
            w.open_muse("8.8.8.8", self.app.LOOKUP_URL)
            self.assertEqual([call.args[1]["url"] for call in page.send.call_args_list],
                             [self.app.LOOKUP_URL, "https://muse.ai/"])
            engine = MagicMock()
            page.send.return_value = {"result": {"cookies": [
                {"name": "hatch_sess", "domain": ".muse.ai", "value": "fixture"},
                {"name": "private", "domain": "notmuse.ai", "value": "other"}]}}
            w.verify(engine)
            engine.renew_session_http.assert_called_once_with({"hatch_sess": "fixture"}, {}, wake_vm=False)

    @unittest.skipUnless(CHROMIUM, "Chrome required")
    async def test_real_browser_rejected_proxy(self):
        launch = subprocess.Popen
        def offline(args, **options):
            self.assertNotIn("--incognito", args)
            self.assertNotIn("--guest", args)
            self.assertIn("--proxy-server=" + tunnel.url, args)
            self.assertNotIn("MUSE2API_KEY", options["env"])
            return launch([args[0], "--headless=new", *args[1:]],
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)
        with local_server("test", 407) as proxy, ProxyTunnel(
                dict(host="127.0.0.1", port=proxy.port, protocol="http")) as tunnel:
            with patch("subprocess.Popen", side_effect=offline), LoginWindow(self.cfg, tunnel, "one") as window:
                with self.assertRaises(ProxyError) as error:
                    window.open_muse("8.8.8.8", "https://test.invalid/")
                self.assertEqual(error.exception.code, "proxy_auth")
            self.assertIsNotNone(window.proc.poll())
            self.assertEqual({x[0] for x in proxy.seen}, {"test.invalid:443"})

    @unittest.skipUnless(CHROMIUM, "Chrome required")
    async def test_regular_profile_persists_only_for_its_owner(self):
        launch = subprocess.Popen
        def offline(args, **options):
            self.assertNotIn("--incognito", args)
            return launch([args[0], "--headless=new", *args[1:]],
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)

        with local_server("fixture", 407) as proxy, patch("subprocess.Popen", side_effect=offline):
            for account in ("first", "second", "first"):
                with ProxyTunnel(dict(host="127.0.0.1", port=proxy.port, protocol="http")) as tunnel, \
                        LoginWindow(self.cfg, tunnel, account) as window:
                    page = window._page(initial=True)
                    url = "https://fixture.invalid/"
                    try:
                        jar = page.send("Network.getCookies", {"urls": [url]})["result"]["cookies"]
                        if not hasattr(self, "first_profile"):
                            self.first_profile = window.profile
                            page.send("Network.setCookie", {"url": url, "name": "fixture", "value": "one",
                                                           "expires": __import__("time").time() + 3600})
                        elif account == "first":
                            self.assertEqual(self.first_profile, window.profile)
                            self.assertEqual([c["value"] for c in jar], ["one"])
                        else:
                            self.assertNotEqual(self.first_profile, window.profile)
                            self.assertEqual(jar, [])
                    finally:
                        page.close()


if __name__ == "__main__":
    unittest.main()
