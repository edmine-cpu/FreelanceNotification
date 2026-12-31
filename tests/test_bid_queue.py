import asyncio
import json
import time
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app import autopilot
from app.ai.policy import AI_OWNER_ID
from app.browser import BidSubmitError, BrowserBidder, order_from_bid, prepared_bid, remote_link, site_limit
from app.browser.freelancehunt import BidOrder
from app.browser.prefill import prefill_script
from app.projects import Project
from app.telegram import bid_queue, formatting, keyboards

URL = "https://freelancehunt.com/project/x/{}.html"


def project(pid):
    return Project(pid, URL.format(pid), f"CRM {pid}", "", "", "", "", int(time.time()), skill_id=180)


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
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7, owner_sends=False))):
            await bid_queue.resume(self.bot, 1, user_id=AI_OWNER_ID, store=self.store, settings=settings,
                                   bidder=bidder, ai_store=self.ai_store)
        return self.bot.send_message.await_args.kwargs["text"]

    @staticmethod
    def queue(*ids):
        return [{"id": pid, "v": f"v{pid}", "msg": 100 + n, "at": 2_000_000_000} for n, pid in enumerate(ids)]

    async def test_passed_check_lifts_the_block_and_sends_the_queue(self):
        bidder = Mock(resume_remote=AsyncMock(return_value=True), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock())
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1", "gone", "2")},
                                 bidder)
        self.assertNotIn("autopilot_blocked", self.store.data)
        # A bid whose project cannot be found is not thrown away: it is held.
        self.assertEqual([(i["id"], i["hold"]) for i in self.store.data["autopilot_queue"]], [("gone", True)])
        self.assertEqual([c.args[0].url for c in bidder.submit.await_args_list], [URL.format(1), URL.format(2)])
        self.assertEqual(bidder.submit.await_args.kwargs, {"daily_limit": 7})
        self.assertEqual(self.ai_store.mark_bid_sent.call_count, 2)
        self.assertIn("Из очереди отправлено: <b>2</b>", text)
        self.assertIn("Сам больше не повторяю: 1", text)
        edited = [c.kwargs["message_id"] for c in self.bot.edit_message_text.await_args_list]
        self.assertEqual(edited, [100, 102])

    async def test_check_not_passed_keeps_the_block_and_the_queue(self):
        bidder = Mock(resume_remote=AsyncMock(return_value=True),
                      check_session=AsyncMock(return_value="Freelancehunt показал проверку Cloudflare."),
                      submit=AsyncMock())
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1")}, bidder)
        bidder.submit.assert_not_awaited()
        self.assertEqual(self.store.data["autopilot_blocked"], "session")
        self.assertEqual(len(self.store.data["autopilot_queue"]), 1)
        self.assertIn("Не удалось подтвердить вход", text)

    async def test_check_again_midway_keeps_the_rest(self):
        bidder = Mock(resume_remote=AsyncMock(return_value=False), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock(side_effect=[None, BidSubmitError("session", "Снова проверка.")]))
        text = await self.resume({"autopilot_blocked": "session", "autopilot_queue": self.queue("1", "2", "3")},
                                 bidder)
        self.assertEqual([i["id"] for i in self.store.data["autopilot_queue"]], ["2", "3"])
        self.assertEqual(self.store.data["autopilot_blocked"], "session")
        self.assertIn("успел отправить: 1", text)

    async def test_a_limit_keeps_the_rest_for_later(self):
        bidder = Mock(resume_remote=AsyncMock(return_value=False), check_session=AsyncMock(return_value=""),
                      submit=AsyncMock(side_effect=[None, BidSubmitError("site_limit", "Лимит Freelancehunt.", 1)]))
        text = await self.resume({"autopilot_queue": self.queue("1", "2", "3")}, bidder)
        self.assertEqual([i["id"] for i in self.store.data["autopilot_queue"]], ["2", "3"])
        self.assertNotIn("autopilot_blocked", self.store.data)
        self.assertIn("Остались в очереди: 2", text)

    async def test_send_queue_reports_without_a_sign_in_check(self):
        self.store = Store({"autopilot_queue": self.queue("1")})
        bot = AsyncMock()
        bidder = Mock(check_session=AsyncMock(), submit=AsyncMock())
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)), bid_sent=Mock(return_value=False))
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7, owner_sends=False))):
            await bid_queue.send_queue(bot, 1, user_id=AI_OWNER_ID, store=self.store,
                                       settings=SimpleNamespace(fh_remote_url=""), bidder=bidder, ai_store=ai_store)
        bidder.check_session.assert_not_awaited()
        bidder.submit.assert_awaited_once()
        self.assertNotIn("autopilot_queue", self.store.data)
        self.assertIn("Отправил отклики из очереди", bot.send_message.await_args.kwargs["text"])

    async def test_enqueue_keeps_one_entry_per_project(self):
        store = Store({})
        await bid_queue.enqueue(store, "1", "v1", 5)
        await bid_queue.enqueue(store, "1", "v2", 6)
        self.assertEqual([(i["id"], i["v"], i["msg"]) for i in store.data["autopilot_queue"]], [("1", "v2", 6)])


class SiteLimitTests(unittest.IsolatedAsyncioTestCase):
    NOTICE = "Достигнут лимит: 20 ставок в сутки. Добавить новую можно после 17 декабря, 18:11."

    def test_the_notice_gives_the_time_in_kyiv(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        kyiv = ZoneInfo("Europe/Kyiv")
        now = datetime(2026, 12, 16, 21, 40, tzinfo=kyiv).timestamp()
        exc = site_limit(self.NOTICE, now)
        self.assertEqual(exc.reason, "site_limit")
        self.assertEqual(datetime.fromtimestamp(exc.until, kyiv), datetime(2026, 12, 17, 18, 12, tzinfo=kyiv))
        self.assertIn("после 17 декабря, 18:11", str(exc))
        new_year = site_limit("Достигнут лимит. Добавить новую можно после 1 января, 09:05",
                              datetime(2026, 12, 31, 22, 0, tzinfo=kyiv).timestamp())
        self.assertEqual(datetime.fromtimestamp(new_year.until, kyiv).year, 2027)
        self.assertIsNone(site_limit("Сделать ставку", now))
        self.assertAlmostEqual(site_limit("Достигнут лимит", now).until, now + 3600)

    def test_patchright_accepts_the_notice_pattern(self):
        from patchright._impl._str_utils import escape_regex_flags
        from app.browser.freelancehunt import _SITE_LIMIT_RE
        self.assertEqual(escape_regex_flags(_SITE_LIMIT_RE), "i")

    async def test_the_cap_is_remembered_across_a_restart(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "freelancehunt"
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Cookies").write_text("x")
            order = BidOrder(URL.format(1), "Здравствуйте. Сделаю бота за неделю.", Decimal("300"), "USD", 4)
            limit = site_limit(self.NOTICE.replace("17 декабря", "17 декабря"), now=1)
            limit.until = 4_000_000_000
            with patch.object(BrowserBidder, "_run", AsyncMock(side_effect=limit)), \
                    patch.dict("os.environ", {"DISPLAY": ":1"}):
                with self.assertRaises(BidSubmitError):
                    await BrowserBidder(profile).submit(order)
            restarted = BrowserBidder(profile)
            self.assertEqual(restarted.site_limit_until(), 4_000_000_000)
            with patch.object(BrowserBidder, "_run", AsyncMock()) as run:
                with self.assertRaises(BidSubmitError) as caught:
                    await restarted.submit(order)
            run.assert_not_awaited()
            self.assertEqual(caught.exception.reason, "site_limit")


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def drain(self, queue, submit, *, force=False, quiet=True, prefs=None):
        self.store = Store({**(prefs or {}), "autopilot_queue": queue})
        self.bot = AsyncMock()
        bidder = Mock(submit=submit, check_session=AsyncMock(return_value=""))
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)), bid_sent=Mock(return_value=False))
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7, owner_sends=False))):
            await bid_queue.send_queue(self.bot, 1, user_id=AI_OWNER_ID, store=self.store,
                                       settings=SimpleNamespace(fh_remote_url=""), bidder=bidder, ai_store=ai_store,
                                       force=force, quiet=quiet)
        return self.store.data.get("autopilot_queue", [])

    @staticmethod
    def item(pid, **extra):
        return {"id": pid, "v": f"v{pid}", "msg": 100, "at": 2_000_000_000, **extra}

    async def test_a_browser_failure_is_retried_then_held(self):
        error = BidSubmitError("failed", "Браузер не смог заполнить форму ставки.")
        left = await self.drain([self.item("1")], AsyncMock(side_effect=error))
        self.assertEqual((left[0]["tries"], left[0]["why"]), (1, "failed"))
        self.bot.send_message.assert_not_awaited()
        left = await self.drain(left, AsyncMock(side_effect=error), force=True)
        self.assertEqual(left[0]["tries"], 2)
        left = await self.drain(left, AsyncMock(side_effect=error), force=True)
        self.assertEqual([(i["id"], i["hold"], i["tries"]) for i in left], [("1", True, 3)])
        report = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Попыток было: 3, больше не повторяю.", report)
        self.assertIn("Отклик не отправлен", self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_unconfirmed_missing_form_holds_the_bid_until_manual_retry(self):
        old = self.item("1", at=1)
        self.assertEqual([i["id"] for i in await self.drain([old], AsyncMock(
            side_effect=BidSubmitError("site_limit", "Лимит Freelancehunt.", 1)))], ["1"])
        refused = AsyncMock(side_effect=BidSubmitError("unavailable", "На странице нет формы ставки."))
        held = await self.drain([old], refused)
        self.assertEqual((held[0]["hold"], held[0]["err"]), (True, "На странице нет формы ставки."))
        # Held: the bot does not try again on its own, the owner's button does.
        self.assertFalse(bid_queue.due({"autopilot_queue": held}))
        refused.reset_mock()
        self.assertEqual(await self.drain(held, refused), held)
        refused.assert_not_awaited()
        sent = AsyncMock()
        self.assertFalse(await self.drain(held, sent, force=True))
        sent.assert_awaited_once()

        store = Store({})
        for n in range(70):
            await bid_queue.enqueue(store, str(n), f"v{n}", n)
        self.assertEqual(len(store.data["autopilot_queue"]), 70)

    async def test_a_project_missing_from_the_lists_is_read_from_the_site(self):
        source = Mock(fetch_project=AsyncMock(return_value=project("gone")))
        self.assertEqual((await bid_queue.find_project(Store({}), {"id": "gone"}, source)).id, "gone")
        source.fetch_project.side_effect = RuntimeError("API is down")
        self.assertIsNone(await bid_queue.find_project(Store({}), {"id": "gone"}, source))

    async def test_a_bid_waiting_out_its_pause_is_not_tried(self):
        submit = AsyncMock()
        left = await self.drain([self.item("1", why="failed", tries=1, next=4_000_000_000), self.item("2")], submit)
        self.assertEqual([c.args[0].url for c in submit.await_args_list], [URL.format(2)])
        self.assertEqual([i["id"] for i in left], ["1"])
        self.assertIn("Повторю сам", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("ap:queue", str(self.bot.send_message.await_args.kwargs["reply_markup"]))

    async def test_a_quiet_pass_with_nothing_new_says_nothing(self):
        left = await self.drain([self.item("1"), self.item("2")],
                                AsyncMock(side_effect=BidSubmitError("site_limit", "Лимит Freelancehunt.", 1)))
        self.assertEqual([(i["id"], i.get("why")) for i in left], [("1", "site_limit"), ("2", None)])
        self.bot.send_message.assert_not_awaited()
        await self.drain(left, AsyncMock(side_effect=BidSubmitError("site_limit", "Лимит Freelancehunt.", 1)),
                         quiet=False)
        self.assertIn("Остановился: Лимит Freelancehunt.", self.bot.send_message.await_args.kwargs["text"])

    async def test_a_bid_added_during_a_pass_is_kept(self):
        store = Store({"autopilot_queue": [self.item("1"), self.item("2")]})

        async def submit(order, **kwargs):
            if order.url == URL.format(1):
                # Meanwhile the autopilot queues a new bid and the owner removes "2".
                await bid_queue.enqueue(store, "9", "v9", 7, BidSubmitError("site_limit", "Лимит.", 1))
                await bid_queue.remove(store, "2")
                raise BidSubmitError("failed", "Сбой браузера.")

        bidder = Mock(submit=AsyncMock(side_effect=submit))
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)), bid_sent=Mock(return_value=False))
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7, owner_sends=False))):
            await bid_queue.send_queue(AsyncMock(), 1, user_id=AI_OWNER_ID, store=store,
                                       settings=SimpleNamespace(fh_remote_url=""), bidder=bidder, ai_store=ai_store,
                                       quiet=True)
        bidder.submit.assert_awaited_once()
        self.assertEqual([i["id"] for i in store.data["autopilot_queue"]], ["1", "9"])

    async def test_recheck_stays_silent_while_the_check_holds_and_sends_after(self):
        store = Store({"autopilot_blocked": "session", "autopilot_queue": [self.item("1")]})
        bot = AsyncMock()
        bidder = Mock(check_session=AsyncMock(return_value="Freelancehunt показал проверку Cloudflare."),
                      submit=AsyncMock())
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)), bid_sent=Mock(return_value=False))
        deps = dict(user_id=AI_OWNER_ID, store=store, settings=SimpleNamespace(fh_remote_url=""), bidder=bidder,
                    ai_store=ai_store)
        with patch("app.autopilot.load", AsyncMock(return_value=SimpleNamespace(daily_limit=7, owner_sends=False))):
            await bid_queue.recheck(bot, 1, **deps)
            bot.send_message.assert_not_awaited()
            bidder.check_session.assert_awaited_once_with(background=True)
            self.assertEqual(store.data["autopilot_blocked"], "session")
            bidder.check_session.return_value = ""
            await bid_queue.recheck(bot, 1, **deps)
        bidder.submit.assert_awaited_once()
        self.assertNotIn("autopilot_blocked", store.data)
        self.assertNotIn("autopilot_queue", store.data)
        self.assertIn("Проверил сам", bot.send_message.await_args.kwargs["text"])
        self.assertIsNone(bid_queue.recheck_at(AI_OWNER_ID))


class QueueScreenTests(unittest.TestCase):
    def test_each_bid_says_why_it_waits_and_what_comes_next(self):
        from app.telegram import formatting, keyboards
        now = 2_000_000_000
        entries = [({"id": "1", "v": "v1", "at": now - 600, "why": "site_limit", "src": "auto"}, project("1")),
                   ({"id": "2", "v": "v2", "at": now - 60, "why": "failed", "tries": 2, "next": now + 900,
                     "err": "Браузер не смог заполнить форму ставки.", "src": "manual"}, project("2")),
                   ({"id": "3", "v": "v3", "at": now}, None)]
        status = formatting.queue_status(now=now, tz="Europe/Kyiv", auto=True, paused=False, blocked=False,
                                         recheck_at=None, recheck_minutes=30, site_until=now + 3600,
                                         sent_today=3, daily_limit=20)
        text = formatting.format_queue(entries, status=status, now=now, tz="Europe/Kyiv", max_tries=3)
        self.assertIn("Очередь откликов</b>: 3", text)
        self.assertIn("Лимит ставок Freelancehunt: отправлю после", text)
        self.assertIn("CRM 1", text)
        self.assertIn("попытка 2 из 3, следующая в", text)
        self.assertIn("· кнопкой", text)
        self.assertIn("Проект 3: на бирже его не нашёл. Отклик остаётся", text)
        buttons = [b.callback_data for row in keyboards.queue_keyboard(["1", "2"]).inline_keyboard for b in row]
        self.assertEqual(buttons[:6], ["ap:queue:go", "ap:queue", "ap:queue:pick", "ap:queue:archive:0",
                                       "ap:queue:del:1", "ap:queue:del:2"])
        main = keyboards.main_keyboard(owner=True, active=True, queued=2)
        self.assertIn("⏳ Очередь · 2", [b.text for row in main.inline_keyboard for b in row])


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
            bidder._remote = Mock(password="Ab12Cd34", observing=False)
            order = BidOrder(URL.format(1), "Здравствуйте. Сделаю бота за неделю.", Decimal("300"), "USD", 4)
            with patch.object(BrowserBidder, "_run", AsyncMock()) as run:
                with self.assertRaises(BidSubmitError) as caught:
                    await bidder.submit(order)
            run.assert_not_awaited()
            self.assertEqual(caught.exception.reason, "session")
            self.assertEqual(bidder.remote_password(), "Ab12Cd34")
            self.assertEqual(await bidder.check_session(), "браузер для проверки ещё открыт.")

    async def test_remote_handoff_keeps_tab_and_profile_until_shutdown(self):
        from app.browser.freelancehunt import _Remote, _Session
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            cookies = profile / "Default" / "Network" / "Cookies"
            cookies.parent.mkdir(parents=True)
            cookies.write_bytes(b"saved profile")
            bidder = BrowserBidder(profile)
            self.assertTrue(bidder.signed_in())
            page = Mock(is_closed=Mock(return_value=False), url="https://freelancehunt.com/my/portfolio",
                        wait_for_load_state=AsyncMock(), goto=AsyncMock())
            resources = AsyncMock()
            bidder._session = _Session(Mock(returncode=None), page, resources, connected=True)
            helpers = [Mock(), Mock()]
            prefill = AsyncMock()
            bidder._remote = _Remote("password", helpers, prefill)
            with patch("app.browser.freelancehunt._stop", new_callable=AsyncMock) as stop:
                self.assertTrue(await bidder.close_remote())
                self.assertFalse(await bidder.close_remote())
                self.assertEqual([call.args[0] for call in stop.await_args_list], helpers[::-1])
            prefill.detach.assert_awaited_once()
            self.assertIsNone(bidder.remote_password())
            page.locator.return_value.count = AsyncMock(return_value=1)
            with patch.object(bidder, "_check_page", new_callable=AsyncMock) as checked:
                self.assertEqual(await bidder.check_session(), "")
                checked.assert_awaited_once_with(page)
            page.goto.assert_not_awaited()
            resources.aclose.assert_not_awaited()
            self.assertEqual(cookies.read_bytes(), b"saved profile")
            await bidder.shutdown()
            resources.aclose.assert_awaited_once()

    async def test_resume_keeps_access_and_expiry_does_not_send_twice(self):
        from app.browser.freelancehunt import _Remote
        with TemporaryDirectory() as tmp:
            bidder = BrowserBidder(Path(tmp))
            (Path(tmp) / "Default").mkdir()
            (Path(tmp) / "Default" / "Cookies").touch()
            prefill = AsyncMock()
            bidder._remote = _Remote("password", [Mock(), Mock()], prefill)
            with patch("app.browser.freelancehunt._stop", new_callable=AsyncMock) as stop:
                self.assertTrue(await bidder.resume_remote())
                prefill.detach.assert_awaited_once()
                self.assertFalse(bidder.remote_busy())
                self.assertEqual(bidder.remote_password(), "password")
                with patch.object(bidder, "_browse", new_callable=AsyncMock) as browse:
                    # No live tab remains in this fixture. A cookie file is not proof of login.
                    self.assertIn("Открой браузер", await bidder.check_session())
                    browse.assert_not_awaited()
                self.assertFalse(await bidder.close_remote(password="stale"))
                stop.assert_not_awaited()
                with patch.object(bid_queue, "REMOTE_MINUTES", 0), patch.object(bid_queue, "resume") as resume:
                    async with bidder._lock:
                        await asyncio.wait_for(bid_queue._close_on_time(AsyncMock(), 7, "password", 55,
                                                                       bidder=bidder), 2)
                    resume.assert_not_awaited()
                self.assertIsNone(bidder.remote_password())
                self.assertEqual(stop.await_count, 2)

    async def test_dead_link_is_removed_when_the_browser_closes_on_time(self):
        bot = Mock(edit_message_text=AsyncMock())
        bidder = Mock(remote_busy=Mock(return_value=True),
                      close_remote=AsyncMock(side_effect=lambda password: password == "Ab12Cd34"))
        with patch.object(bid_queue, "REMOTE_MINUTES", 0), patch.object(bid_queue, "resume", AsyncMock()) as resume:
            await bid_queue._close_on_time(bot, 7, "Ab12Cd34", 55, bidder=bidder)
            self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 55)
            self.assertNotIn("reply_markup", bot.edit_message_text.await_args.kwargs)
            resume.assert_awaited_once()
            await bid_queue._close_on_time(bot, 7, "closed earlier", 56, bidder=bidder)
        bot.edit_message_text.assert_awaited_once()

    async def test_owner_finds_the_queue_in_the_form_and_sent_bids_are_marked(self):
        now = int(bid_queue.time.time())
        store = Store({"autopilot_blocked": "session", "autopilot_queue": [
            {"id": pid, "v": f"v{pid}", "msg": 100 + n, "at": now - age} for n, (pid, age) in enumerate(
                [("1", 0), ("2", 0), ("3", 0), ("old", 4 * 86400), ("gone", 0)])]})
        on_site = {"1"}
        marked = set()
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)),
                        bid_sent=Mock(side_effect=lambda user, pid: pid in marked),
                        mark_bid_sent=Mock(side_effect=lambda user, pid: marked.add(pid)))
        source = Mock(has_my_bid=AsyncMock(side_effect=lambda pid, ts: pid in on_site),
                      fetch_project=AsyncMock(return_value=None))
        bidder = Mock(open_remote=AsyncMock(return_value="Ab12Cd34"), resume_remote=AsyncMock(return_value=True),
                      check_session=AsyncMock(return_value="Freelancehunt показал проверку Cloudflare."))
        settings = SimpleNamespace(fh_remote_url="https://fh.example", ai_cost_timezone="Europe/Kyiv")
        deps = dict(user_id=AI_OWNER_ID, store=store, settings=settings, bidder=bidder, ai_store=ai_store,
                    source=source)
        bot = AsyncMock()
        with patch.object(bid_queue, "start", lambda coro: coro.close()):
            await bid_queue.open_screen(bot, 7, **deps)
        # "1" was already on the site: neither offered nor counted as sent in this visit.
        self.assertEqual([b["id"] for b in bidder.open_remote.await_args.args[0]], ["2", "3", "old"])
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Откликов готово: <b>3</b>", text)
        self.assertIn("Через 15 мин.", text)
        on_site.add("2")
        await bid_queue.resume(bot, 7, **deps)
        bidder.note_manual.assert_called_once_with(1)
        self.assertEqual([i["id"] for i in store.data["autopilot_queue"]], ["3", "old", "gone"])
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Отправлено тобой: 1", text)
        self.assertIn("Ждут отправки: <b>3</b>", text)
        self.assertEqual(marked, {"1", "2"})

    async def test_browser_mode_reports_the_visit_without_a_check_of_its_own(self):
        store = Store({"autopilot_mode": "browser", "autopilot_blocked": "session", "autopilot_queue": [
            {"id": pid, "v": f"v{pid}", "msg": 100, "at": 0} for pid in ("1", "2")]})
        ai_store = Mock(bid=Mock(side_effect=lambda user, pid, version: bid(pid)), bid_sent=Mock(return_value=False))
        source = Mock(has_my_bid=AsyncMock(side_effect=lambda pid, ts: pid == "1"))
        bidder = Mock(resume_remote=AsyncMock(return_value=True), check_session=AsyncMock(), submit=AsyncMock())
        settings = SimpleNamespace(fh_remote_url="https://fh.example", ai_cost_timezone="Europe/Kyiv")
        bot = AsyncMock()
        await bid_queue.resume(bot, 7, user_id=AI_OWNER_ID, store=store, settings=settings, bidder=bidder,
                               ai_store=ai_store, source=source)
        bidder.check_session.assert_not_awaited()
        bidder.submit.assert_not_awaited()
        bidder.note_manual.assert_called_once_with(1)
        self.assertNotIn("autopilot_blocked", store.data)
        self.assertEqual([i["id"] for i in store.data["autopilot_queue"]], ["2"])
        report = bot.send_message.await_args.kwargs
        self.assertIn("Отправлено тобой: 1", report["text"])
        self.assertIn("Ждут отправки: <b>1</b>", report["text"])
        self.assertEqual(report["reply_markup"].inline_keyboard[0][0].callback_data, "ap:remote")

    async def test_browser_mode_stops_every_sender_before_the_site(self):
        store = Store({"autopilot_mode": "browser"})
        bidder = Mock(submit=AsyncMock())
        pilot = await autopilot.load(store, SimpleNamespace(), bidder)
        with self.assertRaises(BidSubmitError) as caught:
            bid_queue.leave_to_owner(pilot)
        item = await bid_queue.enqueue(store, "1", "v1", 5, caught.exception, manual=True)
        self.assertEqual((item["why"], item["src"]), ("browser", "manual"))
        self.assertIn("он уже будет вписан", formatting.queued_note(item, 15))
        rows = keyboards.queue_keyboard(["1"], owner_sends=True).inline_keyboard
        self.assertEqual(rows[0][0].callback_data, "ap:remote")

    def test_prepared_bid_has_a_price_for_every_form_currency(self):
        order = order_from_bid(URL.format(1), bid("1"))
        prepared = prepared_bid("1", "</script> CRM", order)
        self.assertEqual((prepared["amounts"]["USD"], prepared["days"]), ("300", 4))
        self.assertEqual(prepared["amounts"]["UAH"], "12500")
        self.assertNotIn("EUR", prepared["amounts"])  # no rate in the snapshot
        fill = prefill_script([prepared])
        self.assertIn(json.dumps([prepared]), fill)
        self.assertIn('location.origin === "https://freelancehunt.com"', fill)
        self.assertIn('window === window.top', fill)
        # The owner sends the bid, not the helper.
        for forbidden in (".submit(", "requestSubmit"):
            self.assertNotIn(forbidden, fill)
        # Its only click slides the form in, on a button outside any form.
        self.assertEqual(fill.count(".click("), 1)
        self.assertIn('!element.form && !element.closest("form")', fill)

    def test_an_expired_sign_in_still_asks_to_open_the_browser(self):
        self.assertIn("Открой браузер ещё раз", formatting.resume_failed("Сессия Freelancehunt истекла."))


if __name__ == "__main__":
    unittest.main()


class ArchiveAndSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_projects_including_held_bids_leave_queue_once(self):
        now = int(time.time())
        queue = [RetryTests.item(str(i), published_ts=now, hold=True, title=f"Test {i}") for i in range(6)]
        store = Store({"autopilot_queue": queue, "autopilot_archive": [{"id": "older"}]})
        source = SimpleNamespace(project_status=AsyncMock(side_effect=[22, 33, 11, 0, RuntimeError("429"), 999]))
        self.assertEqual(await bid_queue.archive_expired(store, source), 2)
        self.assertEqual(await bid_queue.archive_expired(store, source), 0)
        self.assertEqual(source.project_status.await_count, 6)
        self.assertEqual([x["id"] for x in bid_queue.items(store.data)], ["2", "3", "4", "5"])
        archive = bid_queue.archived(store.data)
        self.assertEqual([x["id"] for x in archive], ["0", "1", "older"])
        self.assertEqual([x["closed_status"] for x in archive[:2]], [22, 33])
        self.assertEqual(archive[1]["title"], "Test 1")
        self.assertTrue(all(x["hold"] for x in bid_queue.items(store.data)))

    async def test_unavailable_status_is_rechecked_after_cooldown(self):
        now = 2_000_000_000
        store = Store({"autopilot_queue": [RetryTests.item("1", published_ts=now, hold=True)]})
        source = SimpleNamespace(project_status=AsyncMock(side_effect=[RuntimeError("503"), 22]))
        with patch("time.time", return_value=now):
            self.assertEqual(await bid_queue.archive_expired(store, source), 0)
            self.assertEqual(await bid_queue.archive_expired(store, source), 0)
        with patch("time.time", return_value=now + bid_queue.STATUS_INTERVAL):
            self.assertEqual(await bid_queue.archive_expired(store, source), 1)
        self.assertFalse(bid_queue.items(store.data))
        self.assertEqual(source.project_status.await_count, 2)

    async def test_closed_skipped_before_browser_and_rechecked_if_form_disappears(self):
        store = Store({"autopilot_queue": [RetryTests.item("1"), RetryTests.item("2")]})
        source = SimpleNamespace(project_status=AsyncMock(side_effect=[22, 11, 33]),
                                 has_my_bid=AsyncMock(return_value=False))
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("unavailable", "Нет формы")))
        ai = Mock(bid=Mock(side_effect=lambda user, pid, v: bid(pid)), bid_sent=Mock(return_value=False))
        bot = AsyncMock()
        await bid_queue.send_queue(bot, 1, user_id=AI_OWNER_ID, store=store, settings=SimpleNamespace(fh_remote_url=""),
                                   bidder=bidder, ai_store=ai, source=source, force=True)
        self.assertEqual([c.args[0].url for c in bidder.submit.await_args_list], [URL.format(2)])
        self.assertEqual([c.args[0] for c in source.project_status.await_args_list], ["1", "2", "2"])
        self.assertFalse(bid_queue.items(store.data))
        self.assertEqual({i["id"] for i in bid_queue.archived(store.data)}, {"1", "2"})
        self.assertIn("закрытые проекты", bot.send_message.await_args.kwargs["text"])
        ai.mark_bid_sent.assert_not_called()

    async def test_signed_in_with_three_closed_and_one_ongoing_skips_browser(self):
        now = int(time.time())
        queue = [RetryTests.item(str(i), published_ts=now, status_after=now + 600) for i in range(4)]
        store = Store({"autopilot_queue": queue, "autopilot_mode": "auto", "autopilot_blocked": "session"})
        source = SimpleNamespace(project_status=AsyncMock(side_effect=[22, 33, 33, 14]),
                                 has_my_bid=AsyncMock(return_value=False))
        bidder = Mock(manual_handoff=True, resume_remote=AsyncMock(return_value=True),
                      check_session=AsyncMock(return_value=""), submit=AsyncMock())
        ai = Mock(bid=Mock(side_effect=lambda user, pid, v: bid(pid)), bid_sent=Mock(return_value=False))
        bot = AsyncMock()
        await bid_queue.resume(bot, 1, user_id=AI_OWNER_ID, store=store, settings=SimpleNamespace(fh_remote_url=""),
                               bidder=bidder, ai_store=ai, source=source)
        bidder.check_session.assert_awaited_once()
        bidder.submit.assert_not_awaited()
        self.assertNotIn("autopilot_blocked", store.data)
        self.assertEqual(len(bid_queue.archived(store.data)), 3)
        self.assertEqual([i["suspended_status"] for i in bid_queue.items(store.data)], [14])
        self.assertFalse(bid_queue.due(store.data))
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Вход подтверждён", text)
        self.assertIn("закрытые проекты — 3", text)
        self.assertIn("не принимают ставки — 1", text)
        self.assertFalse(bid_queue.busy(AI_OWNER_ID))
        source.project_status.side_effect = [RuntimeError(), 11]
        await bid_queue.archive_expired(store, source, refresh=True)
        self.assertFalse(bid_queue.due(store.data))
        await bid_queue.archive_expired(store, source, refresh=True)
        self.assertTrue(bid_queue.due(store.data))

    async def test_repeat_button_reports_queue_progress_without_a_second_submit(self):
        from app.telegram.handlers.autopilot import _check_flow
        callback = Mock(answer=AsyncMock())
        callback.from_user.id = AI_OWNER_ID
        async def submit(*args, **kwargs):
            await _check_flow(callback, "unblock", "", bidder=bidder, settings=SimpleNamespace())
        bidder = Mock(check_session=AsyncMock(return_value=""), resume_remote=AsyncMock(return_value=False),
                      submit=AsyncMock(side_effect=submit))
        await ResumeTests().resume({"autopilot_queue": ResumeTests.queue("1")}, bidder)
        callback.answer.assert_awaited_once()
        self.assertIn("Вход подтверждён. Обрабатываю проект 1 из 1", callback.answer.await_args.args[0])
        bidder.submit.assert_awaited_once()
        self.assertFalse(bid_queue.busy(AI_OWNER_ID))

    async def test_status_check_cannot_archive_a_replaced_version(self):
        store = Store({"autopilot_queue": [RetryTests.item("1")]})
        async def change(pid):
            await bid_queue.enqueue(store, pid, "new", 23)
            return 22
        await bid_queue.archive_expired(store, SimpleNamespace(project_status=change))
        self.assertEqual([bid_queue.identity(i) for i in bid_queue.items(store.data)], [("1", "new")])
        self.assertFalse(bid_queue.archived(store.data))

    async def test_exact_boundary_and_late_draft(self):
        now = 2_000_000_000
        queue = [{"id": str(i), "v": "v", "at": now, "published_ts": now - age, "hold": True}
                 for i, age in enumerate((72 * 3600, 72 * 3600 + 1))]
        store = Store({"autopilot_queue": queue})
        with patch("time.time", return_value=now):
            await bid_queue.archive_expired(store)
            await bid_queue.archive_expired(store)
        self.assertEqual(bid_queue.items(store.data), queue[:1])
        self.assertEqual(bid_queue.archived(store.data), queue[1:])
        await bid_queue.clear(store)
        self.assertEqual(bid_queue.archived(store.data), queue[1:])
        with self.assertRaises(BidSubmitError):
            order_from_bid(URL.format(1), bid("1"), published_ts=0)

    async def test_only_selected_versions_even_on_forced_retry(self):
        queue = [RetryTests.item(str(i)) for i in range(3)]
        store = Store({"autopilot_queue": queue})
        self.assertFalse(await bid_queue.choose(store, {("1", "different")}))
        self.assertTrue(await bid_queue.choose(store, {("0", "v0"), ("2", "v2")}))
        submit = AsyncMock()
        left = await RetryTests().drain(bid_queue.items(store.data), submit, force=True)
        self.assertEqual([call.args[0].url for call in submit.await_args_list], [URL.format(0), URL.format(2)])
        self.assertEqual([item["id"] for item in left], ["1"])
        self.assertFalse(bid_queue.due({"autopilot_queue": left}))

    async def test_picker_across_pages_and_stale_buttons(self):
        from app.telegram.handlers import autopilot as handler
        store = Store({"autopilot_queue": [RetryTests.item(str(i)) for i in range(10)]})
        callback = Mock(from_user=SimpleNamespace(id=AI_OWNER_ID), answer=AsyncMock())
        self.addCleanup(bid_queue.PICKERS.pop, AI_OWNER_ID, None)
        with patch.object(handler, "edit", new_callable=AsyncMock) as edit:
            async def click(*args):
                await handler._queue_list(callback, args, store, None, None)
            await click("pick")
            token = bid_queue.PICKERS[AI_OWNER_ID][0]
            await click("toggle", token, "0")
            await click("page", token, "1")
            await click("toggle", token, "9")
            keys = edit.await_args.args[2].inline_keyboard
            self.assertIn(f"ap:queue:send:{token}", [b.callback_data for row in keys for b in row])
            await click("toggle", "stale", "2")
            self.assertEqual(bid_queue.PICKERS[AI_OWNER_ID][3], {("0", "v0"), ("9", "v9")})
