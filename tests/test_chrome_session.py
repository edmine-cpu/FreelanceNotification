import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from app.browser import BidSubmitError, BrowserBidder, CLOUDFLARE_CHECK
from app.browser.freelancehunt import _Session


class ChromeSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bidder = BrowserBidder(Path(tmp.name) / "profile")
        self.page = Mock(url="https://freelancehunt.com/project/example/12.html",
                         goto=AsyncMock(), title=AsyncMock(return_value="Проект"),
                         is_closed=Mock(return_value=False), wait_for_load_state=AsyncMock())
        self.page.locator.side_effect = lambda css: Mock(count=AsyncMock(return_value=int("/logout" in css)))
        self.bidder._session = _Session(Mock(returncode=None), self.page, AsyncMock())

    async def test_handoff_does_not_reload_same_project(self):
        self.assertEqual(await self.bidder.check_session(), "")
        self.page.locator.side_effect = None
        self.page.locator.return_value.count = AsyncMock(return_value=0)
        self.page.locator.return_value.first.wait_for = AsyncMock()
        await self.bidder._open(self.page, self.page.url)
        self.page.goto.assert_not_called()
        self.page.goto.return_value = None
        await self.bidder._open(self.page, self.page.url)
        self.page.goto.assert_awaited_once()

    async def test_challenge_login_and_foreign_tab_do_not_release_queue(self):
        self.page.title.return_value = "Just a moment..."
        self.assertEqual(await self.bidder.check_session(background=True), CLOUDFLARE_CHECK)
        self.page.title.return_value = "Login"
        self.page.url = "https://freelancehunt.com/login"
        self.assertTrue(await self.bidder.check_session())
        self.page.url = "https://freelancehunt.com.example.org/my/profile"
        self.assertTrue(await self.bidder.check_session())
        self.page.goto.assert_not_called()

    async def test_header_not_http_status_distinguishes_cloudflare(self):
        for headers, challenge in (({"cf-mitigated": "challenge"}, True), ({}, False)):
            with self.assertRaises(BidSubmitError) as error:
                await self.bidder._check_page(self.page, Mock(status=403, headers=headers))
            self.assertEqual(str(error.exception) == CLOUDFLARE_CHECK, challenge)

    async def test_cookie_reset_once_and_explicit_login(self):
        self.bidder._reset.touch()
        cdp = AsyncMock()
        self.page.context.new_cdp_session = AsyncMock(return_value=cdp)
        self.page.context.clear_cookies = AsyncMock()
        self.page.context.cookies = AsyncMock(return_value=[])
        await self.bidder._reset_once(self.page)
        await self.bidder._reset_once(self.page)
        self.page.context.clear_cookies.assert_awaited_once()
        cdp.send.assert_any_await("Network.clearBrowserCache")
        self.assertTrue(self.bidder.needs_login())
        self.assertTrue(await self.bidder.check_session(background=True))
        self.assertEqual(await self.bidder.check_session(), "")
        self.assertFalse(self.bidder.needs_login())
        self.page.goto.assert_not_called()
