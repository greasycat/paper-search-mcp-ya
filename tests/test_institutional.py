import json
import os
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from paper_search_mcp import institutional


class TestInstitutionalSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"PAPER_SEARCH_MCP_INSTITUTIONAL_PROFILE_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _write_state(self, cookies, logged_in=True):
        institutional._write_private_json(institutional._state_path(), {"cookies": cookies, "origins": []})
        if logged_in:
            institutional._update_meta(last_login=time.time())

    def test_cookies_without_login_are_not_a_session(self):
        self._write_state([{"name": "a", "value": "b", "domain": "a.org", "path": "/", "expires": -1}], logged_in=False)
        self.assertFalse(institutional.has_saved_session())

    def test_no_session_by_default(self):
        self.assertFalse(institutional.has_saved_session())
        self.assertFalse(institutional.session_status()["has_session"])

    def test_session_cookies_count_as_live(self):
        self._write_state([{"name": "_shibsession_x", "value": "v", "domain": ".example.edu", "path": "/", "expires": -1}])
        self.assertTrue(institutional.has_saved_session())
        status = institutional.session_status()
        self.assertEqual(status["session_cookie_count"], 1)
        self.assertEqual(status["domains"], ["example.edu"])

    def test_expired_cookies_are_dropped(self):
        self._write_state([{"name": "old", "value": "v", "domain": "a.org", "path": "/", "expires": time.time() - 10}])
        self.assertFalse(institutional.has_saved_session())

    def test_state_file_is_private(self):
        self._write_state([{"name": "a", "value": "b", "domain": "a.org", "path": "/", "expires": -1}])
        mode = stat.S_IMODE(os.stat(institutional._state_path()).st_mode)
        self.assertEqual(mode, 0o600)
        with open(institutional._state_path()) as handle:
            self.assertEqual(json.load(handle)["cookies"][0]["name"], "a")

    def test_clear_session(self):
        self._write_state([{"name": "a", "value": "b", "domain": "a.org", "path": "/", "expires": -1}])
        institutional.clear_session()
        self.assertFalse(institutional.has_saved_session())


class TestNormalizeTarget(unittest.TestCase):
    def test_doi_forms(self):
        with patch.dict(os.environ, {"PAPER_SEARCH_MCP_INSTITUTIONAL_PROXY_PREFIX": ""}):
            for value in ("10.1000/xyz.1", "doi:10.1000/xyz.1", "https://doi.org/10.1000/xyz.1"):
                self.assertEqual(institutional.normalize_target(value), "https://doi.org/10.1000/xyz.1")

    def test_proxy_prefix(self):
        prefix = "https://login.ezproxy.example.edu/login?url="
        with patch.dict(os.environ, {"PAPER_SEARCH_MCP_INSTITUTIONAL_PROXY_PREFIX": prefix}):
            self.assertEqual(
                institutional.normalize_target("10.1000/xyz"),
                prefix + "https://doi.org/10.1000/xyz",
            )

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            institutional.normalize_target("not a doi")


class TestLoginDetection(unittest.TestCase):
    def test_login_detection(self):
        self.assertTrue(institutional._looks_like_login("https://shibboleth.example.edu/idp/profile/SAML2", False))
        self.assertTrue(institutional._looks_like_login("https://publisher.com/article", True))
        self.assertFalse(institutional._looks_like_login("https://www.sciencedirect.com/science/article/pii/S0", False))


if __name__ == "__main__":
    unittest.main()


class TestResolveMode(unittest.TestCase):
    def _mode(self, purpose, env, xvfb=True, native=True):
        keys = ["PAPER_SEARCH_MCP_INSTITUTIONAL_BROWSER_MODE", "PAPER_SEARCH_MCP_INSTITUTIONAL_HEADLESS",
                "PAPER_SEARCH_MCP_INSTITUTIONAL_LOGIN_DISPLAY", "INSTITUTIONAL_BROWSER_MODE",
                "INSTITUTIONAL_HEADLESS", "INSTITUTIONAL_LOGIN_DISPLAY"]
        clean = {k: "" for k in keys}
        clean.update(env)
        with patch.dict(os.environ, clean), \
             patch("paper_search_mcp.institutional.xvfb_available", return_value=xvfb), \
             patch("paper_search_mcp.institutional.has_native_display", return_value=native):
            return institutional.resolve_mode(purpose)

    def test_download_auto_prefers_xvfb(self):
        self.assertEqual(self._mode("download", {}), "xvfb")
        self.assertEqual(self._mode("download", {}, xvfb=False), "headless")

    def test_download_explicit_and_legacy(self):
        self.assertEqual(self._mode("download", {"PAPER_SEARCH_MCP_INSTITUTIONAL_BROWSER_MODE": "headless"}), "headless")
        self.assertEqual(self._mode("download", {"PAPER_SEARCH_MCP_INSTITUTIONAL_HEADLESS": "true"}), "headless")
        self.assertEqual(self._mode("download", {"PAPER_SEARCH_MCP_INSTITUTIONAL_HEADLESS": "false"}, xvfb=False), "native")

    def test_login_display(self):
        self.assertEqual(self._mode("login", {}), "native")
        self.assertEqual(self._mode("login", {}, native=False), "xvfb")
        self.assertEqual(self._mode("login", {"PAPER_SEARCH_MCP_INSTITUTIONAL_LOGIN_DISPLAY": "xvfb"}), "xvfb")


class TestChallengeDetection(unittest.TestCase):
    PAGES = {
        "cloudflare": "<title>Just a moment...</title><div id='challenge-running'></div>",
        "recaptcha": "<title>Verify</title><div class='g-recaptcha'></div>",
        "challenge page": "<title>Are you a robot?</title><p>hi</p>",
        None: "<title>Deep learning</title><meta name='citation_title' content='x'><div class='g-recaptcha'></div>",
    }

    def test_detect_challenge(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        import asyncio

        async def run():
            async with async_playwright() as p:
                try:
                    browser = await p.chromium.launch()
                except Exception as exc:
                    self.skipTest(f"chromium not installed: {exc}")
                page = await browser.new_page()
                results = {}
                for expected, html in self.PAGES.items():
                    await page.set_content(html)
                    results[expected] = await institutional.detect_challenge(page)
                await browser.close()
                return results

        for expected, got in asyncio.run(run()).items():
            self.assertEqual(got, expected)


class TestPageState(unittest.TestCase):
    """Auto-finish depends on classifying pages; check it on synthetic pages."""

    def test_page_state(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        import asyncio

        pages = {
            "<title>Just a moment...</title><div class='cf-turnstile'></div>": "challenge",
            "<title>Sign in</title><form><input type='password'></form>": "login",
            "<title>Paper</title><meta name='citation_title' content='x'>": "resolved",
            "<title>Library home</title><p>welcome</p>": "other",
        }

        async def run():
            async with async_playwright() as p:
                try:
                    browser = await p.chromium.launch()
                except Exception as exc:
                    self.skipTest(f"chromium not installed: {exc}")
                page = await browser.new_page()
                got = {}
                for html in pages:
                    await page.set_content(html)
                    got[html] = await institutional._page_state(page)
                await browser.close()
                return got

        for html, state in asyncio.run(run()).items():
            self.assertEqual(state, pages[html], html)


class TestWaitLogin(unittest.TestCase):
    def test_wait_reports_waiting_then_finished(self):
        import asyncio

        async def run():
            gate = asyncio.Event()

            async def fake_login():
                await gate.wait()
                return "Institutional session saved (challenge/login completed)."

            institutional._login_task = asyncio.create_task(fake_login())
            first = await institutional.wait_login(1)
            gate.set()
            second = await institutional.wait_login(5)
            institutional._login_task = None
            return first, second

        first, second = asyncio.run(run())
        self.assertEqual(first["status"], "waiting")
        self.assertEqual(second["status"], "finished")
