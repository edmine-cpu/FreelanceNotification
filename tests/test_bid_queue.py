import asyncio
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.ai.policy import AI_OWNER_ID
from app.browser import BidSubmitError, BrowserBidder, remote_link
from app.browser.freelancehunt import BidOrder
from app.projects import Project
from app.telegram import bid_queue

URL = "https://freelancehunt.com/project/x/{}.html"


def project(pid):
    return Project(pid, URL.format(pid), f"CRM {pid}", "", "", "", "", 0, skill_id=180)


def bid(pid):
    return {"rendered": "Здравствуйте.\n\nЦена 300 $, срок 3-4 дня, начну сегодня. Пишите",
            "version": f"v{pid}", "project_id": pid, "needs_case": False,
            "quote": {"tier": "crm:M", "amount": "300", "currency": "USD", "deadline": "3-4",
                      "fx_snapshot": {"UAH": "41.5"}}}


class Store:
    def __init__(self, prefs):
        self.data = dict(prefs)

    async def prefs(self):
        return dict(self.data)

    async def update_prefs(self, **values):
        for key, value in values.items():
            if value is None:
                self.data.pop(key, None)
            else:
                self.data[key] = value

    async def find_project(self, pid, manual=False):
        return None if manual or pid == "gone" else project(pid)


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def resume(self, prefs, bidder):
        self.store = Store(prefs)
        self.bot = AsyncMock()
        self.ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)),
                             bid_sent=Mock(return_value=False))
        settings = SimpleNamespace(fh_remote_url="https://fh.example", ai_cost_timezone="Europe/Kyiv",
                                   fh_auto_submit_daily_limit=20, ai_auto_bid=False)
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7))):
            await bid_queue.resume(self.bot, 1, user_id=AI_OWNER_ID, store=self.store, settings=settings,
                                   bidder=bidder, ai_store=self.ai_store)
        return self.bot.send_message.await_args.kwargs["text"]

    @staticmethod
    def queue(*ids):
        return [{"id": pid, "v": f"v{pid}", "msg": 100 + n, "at": 2_000_000_000} for n, pid in enumerate(ids)]

    async def test_passed_check_lifts_the_block_and_sends_the_queue(self):
        bidder = Mock(close_remote=AsyncMock(return_value=True), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock())
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1", "gone", "2")},
                                 bidder)
        self.assertNotIn("autopilot_blocked", self.store.data)
        self.assertNotIn("autopilot_queue", self.store.data)
        self.assertEqual([c.args[0].url for c in bidder.submit.await_args_list], [URL.format(1), URL.format(2)])
        self.assertEqual(bidder.submit.await_args.kwargs, {"daily_limit": 7})
        self.assertEqual(self.ai_store.mark_bid_sent.call_count, 2)
        self.assertIn("Из очереди отправлено: <b>2</b>", text)
        self.assertIn("Уже не нужны", text)
        edited = [c.kwargs["message_id"] for c in self.bot.edit_message_text.await_args_list]
        self.assertEqual(edited, [100, 102])

    async def test_check_not_passed_keeps_the_block_and_the_queue(self):
        bidder = Mock(close_remote=AsyncMock(return_value=True),
                      check_session=AsyncMock(return_value="Freelancehunt показал проверку Cloudflare."),
                      submit=AsyncMock())
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1")}, bidder)
        bidder.submit.assert_not_awaited()
        self.assertEqual(self.store.data["autopilot_blocked"], "session")
        self.assertEqual(len(self.store.data["autopilot_queue"]), 1)
        self.assertIn("Вход ещё не работает", text)

    async def test_check_again_midway_keeps_the_rest(self):
        bidder = Mock(close_remote=AsyncMock(return_value=False), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock(side_effect=[None, BidSubmitError("session", "Снова проверка.")]))
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1", "2", "3")},
                                 bidder)
        self.assertEqual([i["id"] for i in self.store.data["autopilot_queue"]], ["2", "3"])
        self.assertEqual(self.store.data["autopilot_blocked"], "session")
        self.assertIn("успел отправить: 1", text)

    async def test_limit_stops_and_clears_the_queue(self):
        bidder = Mock(close_remote=AsyncMock(return_value=False), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock(side_effect=BidSubmitError("limit", "Лимит.")))
        text = await self.resume({"autopilot_queue": self.queue("1", "2")}, bidder)
        self.assertNotIn("autopilot_queue", self.store.data)
        self.assertIn("Остались черновиками с кнопкой отправки: 2", text)

    async def test_enqueue_keeps_one_entry_per_project(self):
        store = Store({})
        await bid_queue.enqueue(store, "1", "v1", 5)
        await bid_queue.enqueue(store, "1", "v2", 6)
        self.assertEqual([(i["id"], i["v"], i["msg"]) for i in store.data["autopilot_queue"]], [("1", "v2", 6)])


class RemoteScreenTests(unittest.IsolatedAsyncioTestCase):
    def test_link_keeps_the_password_out_of_the_request(self):
        link = remote_link("https://fh.example/", "Ab12Cd34")
        self.assertTrue(link.startswith("https://fh.example/vnc.html#"))
        self.assertIn("password=Ab12Cd34", link.split("#", 1)[1])

    async def test_no_bid_is_sent_while_the_remote_screen_is_open(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "freelancehunt"
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Cookies").write_text("x")
            bidder = BrowserBidder(profile)
            bidder._remote = Mock(password="Ab12Cd34")
            order = BidOrder(URL.format(1), "Здравствуйте. Сделаю бота за неделю.", Decimal("300"), "USD", 4)
            with patch.object(BrowserBidder, "_run", AsyncMock()) as run:
                with self.assertRaises(BidSubmitError) as caught:
                    await bidder.submit(order)
            run.assert_not_awaited()
            self.assertEqual(caught.exception.reason, "session")
            self.assertEqual(bidder.remote_password(), "Ab12Cd34")
            self.assertEqual(await bidder.check_session(), "браузер для проверки ещё открыт.")


if __name__ == "__main__":
    unittest.main()
