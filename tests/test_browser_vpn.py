import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.browser import BidSubmitError, BrowserBidder
from app.browser import chrome, vpn
from app.telegram import keyboards
from app.telegram.handlers import autopilot


class BrowserVpnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"FH_BROWSER_VPN": "fr"})
        env.start()
        self.addCleanup(env.stop)
        self.notice = AsyncMock()
        self.browser = BrowserBidder(Path("unused/profile"), vpn_notice=self.notice)
        self.page = SimpleNamespace(context=Mock(), url="about:blank", bring_to_front=AsyncMock(), goto=AsyncMock())
        self.session = SimpleNamespace(direct=False, connected=False, resources=SimpleNamespace(aclose=AsyncMock()))
        self.browser._session = self.session
        self.browser._raw_page = AsyncMock(return_value=self.page)

    async def test_block_once_no_navigation_and_retry(self):
        with patch.object(vpn, "connect", AsyncMock(side_effect=[False, True])) as connect:
            for _ in range(2):
                with self.assertRaisesRegex(BidSubmitError, "Planet VPN"):
                    await self.browser.prepare_browser()
            token = self.browser.vpn_token
            self.notice.assert_awaited_once_with(token)
            self.page.goto.assert_not_called()
            self.assertFalse(await self.browser.choose_vpn("old", direct=True))
            self.session.resources.aclose.assert_not_called()
            self.assertTrue(await self.browser.choose_vpn(token, direct=False))
            self.assertTrue(self.session.connected)
            self.assertFalse(await self.browser.choose_vpn(token, direct=True))
            self.assertEqual(connect.await_count, 2)

    async def test_direct_is_for_one_browser_only(self):
        self.browser.vpn_token = "one"
        self.assertTrue(await self.browser.choose_vpn("one", direct=True))
        self.browser._raw_page.assert_awaited_once_with(direct=True)
        self.session.resources.aclose.assert_awaited_once()
        self.assertIsNone(self.browser.vpn_token)
        self.session.direct = True
        self.browser._session = self.session
        with patch.object(vpn, "connect", AsyncMock(return_value=True)) as connect:
            await self.browser.prepare_browser()
            connect.assert_not_called()
            self.session.direct = False
            await self.browser.prepare_browser()
            connect.assert_awaited_once()

    async def test_lost_proxy_prompts_before_next_action(self):
        self.session.connected = True
        with patch.object(vpn, "active", AsyncMock(return_value=False)), \
             patch.object(vpn, "connect", AsyncMock(return_value=False)):
            with self.assertRaises(BidSubmitError):
                await self.browser.prepare_browser()
        self.notice.assert_awaited_once()
        self.page.goto.assert_not_called()

    async def test_proxy_failure_does_not_repeat_the_operation(self):
        self.session.connected = True
        self.browser._page = AsyncMock(return_value=self.page)
        self.browser._keep_screenshot = AsyncMock()
        action = AsyncMock(side_effect=vpn.Error("net::ERR_PROXY_CONNECTION_FAILED"))
        with self.assertRaisesRegex(BidSubmitError, "Planet VPN"):
            await self.browser._browse(action, "https://example.test/")
        action.assert_awaited_once()
        self.notice.assert_awaited_once()
        self.assertFalse(self.session.connected)

    async def test_linux_switches(self):
        pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=AsyncMock()))
        for direct in (True, False):
            await chrome.launch(pw, Path("profile"), ":99", direct=direct)
            kwargs = pw.chromium.launch_persistent_context.await_args.kwargs
            self.assertIn("--disable-edgeupdater", kwargs["ignore_default_args"])
            self.assertEqual("--disable-extensions" in kwargs["ignore_default_args"], not direct)
            self.assertNotIn("--password-store=basic", kwargs["args"])

    async def test_vpn_notification_controls(self):
        buttons = [row[0].callback_data for row in keyboards.vpn_keyboard("01").inline_keyboard]
        self.assertEqual(buttons, ["ap:vpn:retry:01", "ap:vpn:open:01", "ap:vpn:direct:01"])
        self.assertEqual(keyboards.vpn_keyboard("01", link="https://example.test/").inline_keyboard[1][0].url,
                         "https://example.test/")
        callback = SimpleNamespace(answer=AsyncMock())
        self.browser.vpn_token = "02"
        await autopilot._vpn_flow(callback, "direct", "01", None, self.browser)
        self.browser._raw_page.assert_not_called()

    async def test_settings_only_open_extension(self):
        await vpn.open_settings(self.page)
        self.page.goto.assert_awaited_once_with(vpn.POPUP, timeout=8000)

    async def test_expiring_settings_does_not_authorize_or_resume(self):
        self.browser.vpn_token = "02"
        self.browser.close_remote = AsyncMock(return_value=True)
        with patch.object(autopilot.asyncio, "sleep", AsyncMock()), patch.object(autopilot, "edit", AsyncMock()):
            await autopilot._expire_vpn_screen(Mock(), self.browser, "02", "temporary")
        self.assertEqual(self.browser.vpn_token, "02")
        self.browser._raw_page.assert_not_called()
