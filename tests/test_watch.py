"""Offline checks for the owner's Telegram viewer."""

import hashlib
import hmac
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from app import autopilot
from app.ai.policy import AI_OWNER_ID
from app.browser import BrowserBidder
from app.browser.watch import watch_app
from app.config import Settings
from app.telegram import views

TOKEN = "123456:test-only"


def signed_viewer(user_id=AI_OWNER_ID, age=0):
    fields = {"auth_date": str(int(time.time()) - age),
              "user": json.dumps({"id": user_id, "first_name": "Example"})}
    data = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", TOKEN.encode(), hashlib.sha256)
    fields["hash"] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class WatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bidder = BrowserBidder(Path(tmp.name) / "profile")
        self.client = TestClient(TestServer(watch_app(self.bidder, TOKEN)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_forwarded_link_never_grants_screen_access(self):
        self.bidder.watch_frame = AsyncMock()
        html = await (await self.client.get("/watch")).text()
        self.assertIn("Telegram", html)
        self.assertNotIn(TOKEN, html)
        for raw in ("", "user=owner", signed_viewer(111), signed_viewer(age=4000), signed_viewer() + "x"):
            response = await self.client.post("/watch/frame", data=raw)
            self.assertEqual(response.status, 403)
        self.assertEqual((await self.client.get("/websockify")).status, 404)
        self.bidder.watch_frame.assert_not_awaited()

    async def test_owner_can_watch_while_busy_without_opening_or_driving_the_browser(self):
        auth = signed_viewer()
        self.assertEqual((await self.client.post("/watch/frame", data=auth)).status, 204)
        self.assertIsNone(self.bidder._session)
        page = Mock(is_closed=Mock(return_value=False), screenshot=AsyncMock(return_value=b"frame"))
        self.bidder._session = SimpleNamespace(page=page)
        async with self.bidder._lock:
            response = await self.client.post("/watch/frame", data=auth)
        self.assertEqual(response.content_type, "image/jpeg")
        self.assertEqual(await response.read(), b"frame")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertFalse(self.bidder.remote_busy())
        page.goto.assert_not_called()
        self.assertIsNone(self.bidder.remote_password())

    def test_owner_menus_share_one_view_only_link(self):
        settings = Settings(_env_file=None, telegram_bot_token=TOKEN, freelancehunt_token="test",
                            fh_remote_url="https://fh.example/").model_copy(update={"ai_user_id": AI_OWNER_ID})
        pilot = autopilot.resolve({"autopilot_mode": "auto"}, default_limit=20, can_submit=True)

        def links(view):
            return [b.web_app.url for row in view[1].inline_keyboard for b in row if b.web_app]

        for view in (views.main_view(settings, pilot=pilot),
                     views.autopilot_view(pilot, settings, sent_today=0, signed_in=True)):
            self.assertEqual(links(view), ["https://fh.example/watch"])
        other = settings.model_copy(update={"ai_user_id": 111})
        self.assertEqual(links(views.main_view(other, pilot=pilot)), [])
