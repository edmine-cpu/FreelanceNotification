import asyncio
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app import autopilot
from app.ai.policy import AI_OWNER_ID
from app.browser import BidSubmitError, BrowserBidder
from app.browser.freelancehunt import BidOrder
from app.notifier import loop as loop_module
from app.notifier.loop import NotifierLoop
from app.projects import Project
from app.storage import StateStore

URL = "https://freelancehunt.com/project/x/1.html"


def project(skill_id=180):
    return Project("1", URL, "CRM", "", "", "", "", int(time.time()), skill_id=skill_id)


def bid():
    return {"rendered": "Здравствуйте.\n\nЦена 300 $, срок 3-4 дня, начну сегодня. Пишите",
            "version": "v1", "needs_case": False,
            "quote": {"tier": "crm:M", "amount": "300", "currency": "USD", "deadline": "3-4",
                      "fx_snapshot": {"UAH": "41.5"}}}


class ResolveTests(unittest.TestCase):
    def test_defaults_follow_the_server_configuration(self):
        self.assertEqual(autopilot.resolve({}, default_limit=20, can_submit=True).mode, autopilot.MODE_AUTO)
        self.assertEqual(autopilot.resolve({}, default_limit=20, can_submit=False).mode, autopilot.MODE_OFF)
        draft = autopilot.resolve({}, default_limit=20, can_submit=False, draft_default=True)
        self.assertEqual((draft.mode, draft.daily_limit), (autopilot.MODE_DRAFT, 20))

    def test_saved_preferences_win_and_bad_values_are_ignored(self):
        pilot = autopilot.resolve({"autopilot_mode": "draft", "autopilot_limit": 5, "autopilot_off_skills": [99, "x"]},
                                  default_limit=20, can_submit=True)
        self.assertEqual((pilot.mode, pilot.daily_limit, pilot.off_skill_ids), ("draft", 5, frozenset({99})))
        self.assertEqual(pilot.decide(project(180), "core"), autopilot.ACT_DRAFT)
        self.assertEqual(pilot.decide(project(99), "core"), autopilot.ACT_NONE)
        broken = autopilot.resolve({"autopilot_mode": "x", "autopilot_limit": 0, "autopilot_off_skills": 7,
                                    "autopilot_maybe": 1, "autopilot_min_budget": "5", "autopilot_pause_until": True},
                                   default_limit=20, can_submit=True)
        self.assertEqual((broken.mode, broken.daily_limit, broken.off_skill_ids), ("auto", 20, frozenset()))
        self.assertEqual((broken.maybe, broken.min_budget, broken.pause_until), ("notify", 0, 0))

    def test_decision_for_one_project(self):
        auto = autopilot.resolve({}, default_limit=20, can_submit=True)
        self.assertEqual(auto.decide(project(), "core"), autopilot.ACT_AUTO)
        self.assertEqual(auto.decide(project(), "maybe"), autopilot.ACT_NONE)
        self.assertEqual(auto.decide(project(), ""), autopilot.ACT_NONE)
        no_browser = autopilot.resolve({"autopilot_mode": "auto"}, default_limit=20, can_submit=False)
        self.assertEqual(no_browser.decide(project(), "core"), autopilot.ACT_DRAFT)
        off = autopilot.resolve({"autopilot_mode": "off"}, default_limit=20, can_submit=True)
        self.assertEqual(off.decide(project(), "core"), autopilot.ACT_NONE)
        blocked = autopilot.resolve({"autopilot_blocked": "session"}, default_limit=20, can_submit=True)
        self.assertEqual(blocked.decide(project(), "core"), autopilot.ACT_DRAFT)
        maybe = autopilot.resolve({"autopilot_maybe": "draft"}, default_limit=20, can_submit=True)
        self.assertEqual(maybe.decide(project(), "maybe"), autopilot.ACT_DRAFT)

    def test_browser_mode_prepares_for_the_owner_even_when_blocked(self):
        pilot = autopilot.resolve({"autopilot_mode": "browser", "autopilot_blocked": "session"},
                                  default_limit=20, can_submit=True)
        self.assertTrue(pilot.owner_sends)
        self.assertEqual(pilot.decide(project(), "core"), autopilot.ACT_QUEUE)
        self.assertEqual(pilot.decide(project(), "maybe"), autopilot.ACT_NONE)
        no_browser = autopilot.resolve({"autopilot_mode": "browser"}, default_limit=20, can_submit=False)
        self.assertEqual((no_browser.effective_mode, no_browser.owner_sends), (autopilot.MODE_DRAFT, False))

    def test_pause_runs_out(self):
        paused = autopilot.resolve({"autopilot_pause_until": 2000.0}, default_limit=20, can_submit=True)
        self.assertEqual(paused.decide(project(), "core", now=1000), autopilot.ACT_NONE)
        self.assertEqual(paused.decide(project(), "core", now=3000), autopilot.ACT_AUTO)
        forever = autopilot.resolve({"autopilot_pause_until": "inf"}, default_limit=20, can_submit=True)
        self.assertTrue(forever.paused(now=10 ** 12))

    def test_minimum_budget(self):
        def with_budget(budget):
            return Project("1", URL, "CRM", budget, "", "", "", 0, skill_id=180)

        rates = {"UAH": 40.0, "EUR": 0.9}
        pilot = autopilot.resolve({"autopilot_min_budget": 3000}, default_limit=20, can_submit=True)
        self.assertEqual(pilot.decide(with_budget("5000 UAH"), "core", rates=rates), autopilot.ACT_AUTO)
        self.assertEqual(pilot.decide(with_budget("2000 UAH"), "core", rates=rates), autopilot.ACT_NONE)
        self.assertEqual(pilot.decide(with_budget("100 USD"), "core", rates=rates), autopilot.ACT_AUTO)
        self.assertEqual(pilot.decide(with_budget("50 USD"), "core", rates=rates), autopilot.ACT_NONE)
        self.assertEqual(pilot.decide(with_budget(""), "core", rates=rates), autopilot.ACT_AUTO)
        strict = autopilot.resolve({"autopilot_min_budget": 3000, "autopilot_no_budget": False},
                                   default_limit=20, can_submit=True)
        self.assertEqual(strict.decide(with_budget(""), "core", rates=rates), autopilot.ACT_NONE)


class PreferencesStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_preferences_survive_a_restart_and_none_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            await store.update_prefs(autopilot_mode="draft", autopilot_limit=10)
            await store.update_prefs(autopilot_limit=None)
            self.assertEqual(await StateStore(path).prefs(), {"autopilot_mode": "draft"})


class AutopilotLoopTests(unittest.IsolatedAsyncioTestCase):
    async def run_project(self, prefs, bidder, skill_id=180, tier="core"):
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=555)
        generator = Mock(generate_bid=AsyncMock(return_value=bid()), store=Mock())
        screener = Mock(screen=AsyncMock(return_value=SimpleNamespace(allowed=True, tier=tier, reason="стек")))
        self.prefs = dict(prefs)

        async def update(**values):
            self.prefs.update(values)

        store = Mock(prefs=AsyncMock(side_effect=lambda: dict(self.prefs)), update_prefs=AsyncMock(side_effect=update))
        notifier = NotifierLoop(bot, store, Mock(), SimpleNamespace(telegram_chat_id="1", ai_auto_bid=False),
                                screener=screener, bid_generator=generator, user_id=AI_OWNER_ID, bidder=bidder)
        self.allowed = await notifier._passes_primary_check(project(skill_id))
        if self.allowed:
            self.assertTrue(await notifier._send_project(project(skill_id)))
            await asyncio.gather(*list(loop_module._BACKGROUND))
        return bot, generator

    @staticmethod
    def buttons(markup):
        return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]

    async def test_off_mode_only_notifies_with_buttons(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({"autopilot_mode": "off"}, bidder)
        generator.generate_bid.assert_not_awaited()
        bidder.submit.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        sent = bot.send_message.await_args.kwargs
        self.assertIn("🎯 Подходит", sent["text"])
        self.assertEqual(self.buttons(sent["reply_markup"]), ["genplace:1", "gen:1", "hide"])

    async def test_draft_mode_prepares_the_bid_inside_the_notification(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({"autopilot_mode": "draft"}, bidder)
        bidder.submit.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Готовлю отклик", bot.send_message.await_args.kwargs["text"])
        edited = bot.edit_message_text.await_args.kwargs
        self.assertEqual(edited["message_id"], 555)
        self.assertIn("Черновик готов</b> · 300 USD · 3-4 дн.", edited["text"])
        self.assertIn("<pre>Здравствуйте.", edited["text"])
        self.assertIn("place:1:v1", self.buttons(edited["reply_markup"]))
        generator.store.mark_bid_sent.assert_not_called()

    async def test_auto_mode_sends_with_the_owners_limit(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({"autopilot_mode": "auto", "autopilot_limit": 5}, bidder)
        self.assertEqual(bidder.submit.await_args.kwargs, {"daily_limit": 5})
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Отклик отправлен", bot.edit_message_text.await_args.kwargs["text"])
        generator.store.mark_bid_sent.assert_called_once_with(AI_OWNER_ID, "1")

    async def test_category_switched_off_for_autopilot_only_notifies(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({"autopilot_off_skills": [99]}, bidder, skill_id=99)
        generator.generate_bid.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 1)

    async def test_paused_autopilot_only_notifies(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({"autopilot_pause_until": "inf"}, bidder)
        generator.generate_bid.assert_not_awaited()

    async def test_browser_mode_queues_the_bid_and_never_sends_it(self):
        bidder = Mock(submit=AsyncMock(), remote_password=Mock(return_value=None),
                      site_limit_until=Mock(return_value=0), sent_today=Mock(return_value=0))
        bot, _ = await self.run_project({"autopilot_mode": "browser"}, bidder)
        item, = self.prefs["autopilot_queue"]
        self.assertEqual((item["id"], item["why"], item["msg"]), ("1", "browser", 555))
        self.assertIn("он уже будет вписан в форму", bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(bot.send_message.await_count, 1)  # no alert about the sign-in
        notifier = NotifierLoop(bot, Mock(prefs=AsyncMock(return_value=dict(self.prefs))), Mock(),
                                SimpleNamespace(telegram_chat_id="1"), bid_generator=Mock(store=Mock()),
                                user_id=AI_OWNER_ID, bidder=bidder)
        with patch("app.telegram.bid_queue.send_queue", AsyncMock()) as send, \
                patch("app.telegram.bid_queue.recheck", AsyncMock()) as recheck:
            await notifier.send_queue()
        send.assert_not_called()
        recheck.assert_not_called()
        bidder.submit.assert_not_awaited()

    async def test_maybe_projects_follow_the_owners_choice(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_project({}, bidder, tier="maybe")
        generator.generate_bid.assert_not_awaited()
        self.assertIn("🤔 Под вопросом: стек", bot.send_message.await_args.kwargs["text"])
        bot, generator = await self.run_project({"autopilot_maybe": "draft"}, bidder, tier="maybe")
        generator.generate_bid.assert_awaited_once()
        bidder.submit.assert_not_awaited()
        bot, generator = await self.run_project({"autopilot_maybe": "skip"}, bidder, tier="maybe")
        self.assertFalse(self.allowed)
        bot.send_message.assert_not_awaited()

    async def test_lost_sign_in_stops_the_autopilot_and_says_so_once(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("session", "Сессия Freelancehunt истекла.")))
        bot, generator = await self.run_project({}, bidder)
        self.assertEqual(self.prefs["autopilot_blocked"], "session")
        alert = bot.send_message.await_args_list[1].kwargs
        self.assertIn("Автопилот остановлен", alert["text"])
        self.assertIn("Сессия Freelancehunt истекла.", alert["text"])
        self.assertIn("ap:unblock", self.buttons(alert["reply_markup"]))
        draft = bot.edit_message_text.await_args.kwargs
        self.assertIn("нужен вход", draft["text"])
        self.assertIn("В очереди", draft["text"])
        self.assertIn("place:1:v1", self.buttons(draft["reply_markup"]))
        self.assertEqual([(i["id"], i["v"], i["msg"]) for i in self.prefs["autopilot_queue"]], [("1", "v1", 555)])
        # The next project is prepared without another browser start or alert.
        bot, generator = await self.run_project(self.prefs, bidder)
        self.assertEqual(bidder.submit.await_count, 1)
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("нужен вход", bot.edit_message_text.await_args.kwargs["text"])

    async def test_cloudflare_check_is_named_in_the_alert(self):
        bidder = Mock(submit=AsyncMock(
            side_effect=BidSubmitError("session", "Freelancehunt показал проверку Cloudflare.")))
        bot, generator = await self.run_project({}, bidder)
        self.assertEqual(self.prefs["autopilot_blocked"], "session")
        alert = bot.send_message.await_args_list[1].kwargs
        self.assertIn("проверку Cloudflare", alert["text"])
        self.assertIn("пройди проверку", alert["text"])
        self.assertNotIn("ap:remote", self.buttons(alert["reply_markup"]))

    async def test_alert_offers_the_phone_browser_when_it_is_set_up(self):
        bidder = Mock(submit=AsyncMock(
            side_effect=BidSubmitError("session", "Freelancehunt показал проверку Cloudflare.")))
        bot = AsyncMock()
        self.prefs = {}

        async def update(**values):
            self.prefs.update(values)

        store = Mock(prefs=AsyncMock(side_effect=lambda: dict(self.prefs)), update_prefs=AsyncMock(side_effect=update))
        notifier = NotifierLoop(bot, store, Mock(), SimpleNamespace(telegram_chat_id="1", fh_remote_url="https://x"),
                                user_id=AI_OWNER_ID, bidder=bidder)
        await notifier._stop_autopilot("Freelancehunt показал проверку Cloudflare.")
        alert = bot.send_message.await_args.kwargs
        self.assertIn("с телефона", alert["text"])
        self.assertEqual(self.buttons(alert["reply_markup"])[:2], ["ap:remote", "ap:unblock"])

    async def test_site_limit_queues_the_bid_and_is_announced_once(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError(
            "site_limit", "Freelancehunt не принимает больше ставок: лимит (20 в сутки).", 4_000_000_000)))
        bot, generator = await self.run_project({}, bidder)
        self.assertIn("Лимит ставок Freelancehunt", bot.send_message.await_args_list[1].kwargs["text"])
        self.assertIn("В очереди", bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual([i["id"] for i in self.prefs["autopilot_queue"]], ["1"])
        self.assertNotIn("autopilot_blocked", self.prefs)
        bot, _ = await self.run_project(self.prefs, bidder)
        self.assertEqual(bot.send_message.await_count, 1)

    async def test_queue_waits_for_the_cap_and_goes_out_after_it(self):
        self.prefs = {"autopilot_queue": [{"id": "1", "v": "v1", "msg": 5, "published_ts": int(time.time()), "at": 2_000_000_000}]}

        async def update(**values):
            self.prefs.update(values)

        store = Mock(prefs=AsyncMock(side_effect=lambda: dict(self.prefs)), update_prefs=AsyncMock(side_effect=update))
        bidder = Mock(remote_password=Mock(return_value=None), site_limit_until=Mock(return_value=4_000_000_000),
                      sent_today=Mock(return_value=0), signed_in=Mock(return_value=True))
        generator = Mock(store=Mock())
        notifier = NotifierLoop(AsyncMock(), store, Mock(), SimpleNamespace(telegram_chat_id="1"),
                                bid_generator=generator, user_id=AI_OWNER_ID, bidder=bidder)
        with patch("app.telegram.bid_queue.send_queue", AsyncMock()) as send:
            await notifier.send_queue()
            send.assert_not_called()
            bidder.site_limit_until.return_value = 0
            await notifier.send_queue()
            await asyncio.sleep(0)
            send.assert_awaited_once()
            self.prefs["autopilot_blocked"] = "session"
            await notifier.send_queue()
            send.assert_called_once()

    async def test_browser_failure_queues_the_bid_for_a_retry(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("failed", "Браузер не смог заполнить форму ставки.")))
        bot, _ = await self.run_project({}, bidder)
        draft = bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Браузер не смог заполнить форму ставки. В очереди, повторю сам через 15 мин.", draft)
        item, = self.prefs["autopilot_queue"]
        self.assertEqual((item["id"], item["why"], item["tries"], item["src"]), ("1", "failed", 1, "auto"))
        self.assertGreater(item["next"], item["at"])
        # The bot retries on its own: no "this one is yours" message.
        self.assertEqual(bot.send_message.await_count, 1)

    async def test_blocked_sign_in_is_checked_again_on_its_own(self):
        from app.telegram import bid_queue
        self.prefs = {"autopilot_blocked": "session"}

        async def update(**values):
            self.prefs.update(values)

        store = Mock(prefs=AsyncMock(side_effect=lambda: dict(self.prefs)), update_prefs=AsyncMock(side_effect=update))
        bidder = Mock(remote_password=Mock(return_value=None), site_limit_until=Mock(return_value=0),
                      sent_today=Mock(return_value=0), signed_in=Mock(return_value=True))
        notifier = NotifierLoop(AsyncMock(), store, Mock(), SimpleNamespace(telegram_chat_id="1"),
                                bid_generator=Mock(store=Mock()), user_id=AI_OWNER_ID, bidder=bidder)
        bid_queue._RECHECKED.pop(AI_OWNER_ID, None)
        with patch("app.telegram.bid_queue.recheck", AsyncMock()) as recheck, \
                patch("app.telegram.bid_queue.send_queue", AsyncMock()) as send, \
                patch("app.telegram.bid_queue.time.time", return_value=1_000_000):
            await notifier.send_queue()
            recheck.assert_not_called()
        with patch("app.telegram.bid_queue.recheck", AsyncMock()) as recheck, \
                patch("app.telegram.bid_queue.send_queue", AsyncMock()) as send, \
                patch("app.telegram.bid_queue.time.time", return_value=1_000_000 + 30 * 60):
            await notifier.send_queue()
            await asyncio.sleep(0)
            recheck.assert_awaited_once()
            send.assert_not_called()
        bid_queue._RECHECKED.pop(AI_OWNER_ID, None)

    async def test_a_failed_bid_is_retried_after_its_pause(self):
        self.prefs = {"autopilot_queue": [{"id": "1", "v": "v1", "msg": 5, "published_ts": int(time.time()), "at": 2_000_000_000,
                                           "why": "failed", "tries": 1, "next": 4_000_000_000}]}
        store = Mock(prefs=AsyncMock(side_effect=lambda: dict(self.prefs)), update_prefs=AsyncMock())
        bidder = Mock(remote_password=Mock(return_value=None), site_limit_until=Mock(return_value=0),
                      sent_today=Mock(return_value=0), signed_in=Mock(return_value=True))
        notifier = NotifierLoop(AsyncMock(), store, Mock(), SimpleNamespace(telegram_chat_id="1"),
                                bid_generator=Mock(store=Mock()), user_id=AI_OWNER_ID, bidder=bidder)
        with patch("app.telegram.bid_queue.send_queue", AsyncMock()) as send:
            await notifier.send_queue()
            send.assert_not_called()
            self.prefs["autopilot_queue"][0]["next"] = 1
            await notifier.send_queue()
            await asyncio.sleep(0)
            send.assert_awaited_once()
            self.assertTrue(send.await_args.kwargs["quiet"])

    async def test_daily_limit_is_announced_once_a_day(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("limit", "Достигнут дневной лимит.")))
        bot, _ = await self.run_project({"autopilot_limit": 5}, bidder)
        self.assertIn("Лимит на сегодня исчерпан</b>: 5 из 5", bot.send_message.await_args_list[1].kwargs["text"])
        self.assertIn("лимит на сегодня исчерпан", bot.edit_message_text.await_args.kwargs["text"])
        bot, _ = await self.run_project(self.prefs, bidder)
        self.assertEqual(bot.send_message.await_count, 1)

    async def test_failed_preparation_leaves_a_retry_button(self):
        from app.ai import BidGenerationError
        bidder = Mock(submit=AsyncMock())
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=555)
        generator = Mock(generate_bid=AsyncMock(side_effect=BidGenerationError("ИИ не ответил.")), store=Mock())
        screener = Mock(screen=AsyncMock(return_value=SimpleNamespace(allowed=True, tier="core", reason="")))
        store = Mock(prefs=AsyncMock(return_value={}))
        notifier = NotifierLoop(bot, store, Mock(), SimpleNamespace(telegram_chat_id="1"),
                                screener=screener, bid_generator=generator, user_id=AI_OWNER_ID, bidder=bidder)
        await notifier._passes_primary_check(project())
        await notifier._send_project(project())
        await asyncio.gather(*list(loop_module._BACKGROUND))
        edited = bot.edit_message_text.await_args.kwargs
        self.assertIn("Не получилось подготовить отклик: ИИ не ответил.", edited["text"])
        self.assertEqual(self.buttons(edited["reply_markup"]), ["gen:1", "hide"])
        self.assertIn("Не получилось подготовить", bot.send_message.await_args_list[1].kwargs["text"])

    async def test_rejected_bid_is_reported_with_a_retry_button(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("rejected", "Биржа не приняла отклик.")))
        bot, generator = await self.run_project({}, bidder)
        failed = bot.edit_message_text.await_args.kwargs
        self.assertIn("Отклик не отправлен</b>: Биржа не приняла отклик.", failed["text"])
        self.assertEqual(self.buttons(failed["reply_markup"])[0], "place:1:v1")
        self.assertIn("не отправился", bot.send_message.await_args_list[1].kwargs["text"])
        self.assertNotIn("autopilot_blocked", self.prefs)
        generator.store.mark_bid_sent.assert_not_called()


class DailyCounterTests(unittest.IsolatedAsyncioTestCase):
    async def test_counter_survives_a_restart_and_respects_the_given_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "freelancehunt"
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Cookies").write_text("x")
            order = BidOrder(URL, "Здравствуйте. Сделаю бота за неделю.", Decimal("300"), "USD", 4)

            async def submit(bidder, **kwargs):
                with patch.object(BrowserBidder, "_run", AsyncMock()), \
                        patch.dict("os.environ", {"DISPLAY": ":1"}):
                    await bidder.submit(order, **kwargs)

            first = BrowserBidder(profile, daily_limit=20)
            await submit(first)
            await submit(first)
            restarted = BrowserBidder(profile, daily_limit=20)
            self.assertEqual(restarted.sent_today(), 2)
            with self.assertRaises(BidSubmitError) as raised:
                await submit(restarted, daily_limit=2)
            self.assertEqual(raised.exception.reason, "limit")
            await submit(restarted, daily_limit=3)
            self.assertEqual(restarted.sent_today(), 3)

    async def test_button_sends_are_counted_apart_inside_the_daily_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "freelancehunt"
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Cookies").write_text("x")
            order = BidOrder(URL, "Здравствуйте! Сделаю бота за четыре дня.", Decimal("300"), "USD", 4)
            bidder = BrowserBidder(profile, daily_limit=20)
            with patch.object(BrowserBidder, "_run", AsyncMock()), patch.dict("os.environ", {"DISPLAY": ":1"}):
                await bidder.submit(order)
                await bidder.submit(order, manual=True)
                await bidder.submit(order)
            restarted = BrowserBidder(profile, daily_limit=20)
            self.assertEqual((restarted.sent_today(), restarted.manual_today()), (3, 1))

    def test_main_screen_splits_today_into_autopilot_and_button(self):
        from app.telegram import formatting
        pilot = autopilot.resolve({}, default_limit=20, can_submit=True)
        text = formatting.format_main(categories=2, muted=0, active=True, pilot=pilot, sent_today=7, manual_today=3)
        self.assertIn("Сегодня отправлено: <b>7 из 20</b>", text)
        self.assertIn("автопилот сам: <b>4</b> · по кнопке: <b>3</b>", text)
        quiet = formatting.format_main(categories=2, muted=0, active=True, pilot=pilot, sent_today=0, manual_today=0)
        self.assertNotIn("по кнопке", quiet)


if __name__ == "__main__":
    unittest.main()
