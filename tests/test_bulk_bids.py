"""Bidding on everything with one button, and the last check before a bid is sent."""
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


from app.ai import BidGenerationError
from app.ai.policy import AI_OWNER_ID
from app.browser import BidSubmitError, BrowserBidder, bid_gap, order_from_bid, order_problem
from app.browser.freelancehunt import BidOrder
from app.projects import Project
from app.telegram import formatting
from app.telegram.handlers import ai_actions, common

URL = "https://freelancehunt.com/project/x/{}.html"
TEXT = "Здравствуйте. Сделаю бота за неделю.\n\nЦена 300 $, срок 3-4 дня, начну сегодня. Пишите"


def project(number: int) -> Project:
    return Project(str(number), URL.format(number), f"Проект <{number}>", "", "", "", "", int(time.time()) - 100 + number)


def bid(rendered=TEXT, **quote):
    priced = {"tier": "crm:M", "amount": "300", "currency": "USD", "deadline": "3-4", "fx_snapshot": {"UAH": "41.5"}}
    return {"rendered": rendered, "version": "v1", "needs_case": False, "quote": {**priced, **quote}}


OMITTED = {"tier": "omit", "amount": None, "currency": None, "deadline": None}


class SendGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_anything_left_to_fill_in_is_a_gap(self):
        for text in ["Цена {price}", "Здравствуйте, {name}!", "Сделаю.\n[допиши кейс]", "Опыт: []", "Привет, <имя>!",
                     "Срок: ___ дней", "Стоимость XXX грн", "TODO: описать опыт", "Здравствуйте, client_name!"]:
            with self.subTest(text=text):
                self.assertTrue(bid_gap(bid(text + "\n\nСделаю бота за неделю, начну сегодня.")), text)
        self.assertTrue(bid_gap(bid("  \n ")))
        for text in ["Если a < b, а c > d, то сделаю.", "Массив arr[0] не трогаю… хотя", "Работаю с API (REST).",
                     "Номер приведу к виду XXXXXXXXXX:XX:XXX:XXXX."]:
            with self.subTest(text=text):
                gap = bid_gap(bid(text + " Сделаю бота за неделю, начну сегодня."))
                self.assertEqual(bool(gap), "[" in text, text)

    def test_incomplete_bid_never_becomes_an_order(self):
        for result in [bid(**OMITTED), bid("Цена {price}, срок {deadline}. Сделаю бота за неделю."),
                       bid("Сделаю бота за неделю.\n\n[похожий кейс]"), bid("К сожалению, я не могу помочь с этим.")]:
            with self.assertRaises(BidSubmitError) as raised:
                order_from_bid(URL.format(1), result)
            self.assertEqual(raised.exception.reason, "gap")
        self.assertEqual(order_from_bid(URL.format(1), bid()).days, 4)

    def test_bid_without_a_price_takes_the_clients_budget(self):
        from app.ai.pricing import PricingEngine, budget_quote
        engine, rates = PricingEngine(Decimal("8")), {"UAH": 40, "EUR": 0.9, "PLN": 4}

        def fallback(budget):
            item = Project("1", URL.format(1), "Бот", budget, "", "", "", 0)
            return budget_quote(item, engine.quote(item, "omit", rates))
        self.assertEqual(fallback("27000 UAH"), {"amount": "27000", "currency": "UAH", "days": 11})
        self.assertEqual(fallback("350 PLN"), {"amount": "350", "currency": "PLN", "days": 2})
        self.assertEqual(fallback("40 USD"), {"amount": "40", "currency": "USD", "days": 1})
        self.assertEqual(fallback("900000 UAH")["days"], 30)
        for budget in ["", "договорная", "100 XYZ"]:
            self.assertIsNone(fallback(budget), budget)
        filled = {**bid("Сделаю бота за неделю.\n\nПишите, обсудим детали", **OMITTED),
                  "budget_quote": fallback("27000 UAH")}
        self.assertEqual(bid_gap(filled), "")
        order = order_from_bid(URL.format(1), filled)
        self.assertEqual((order.amount, order.currency, order.days), (Decimal("27000"), "UAH", 11))
        self.assertEqual(order_problem(order), "")
        self.assertIn("27000 UAH · 11 дн. · по бюджету заказчика", formatting.status_draft(filled))
        self.assertIn("не указал бюджет", bid_gap({**filled, "budget_quote": None}))

    async def test_browser_refuses_an_order_with_a_gap_before_opening_the_site(self):
        good = BidOrder(URL.format(1), TEXT, Decimal("300"), "USD", 4)
        self.assertEqual(order_problem(good), "")
        bidder = BrowserBidder.__new__(BrowserBidder)
        bidder._daily_limit = 20
        for order in [BidOrder(good.url, "", good.amount, "USD", 4), BidOrder(good.url, "Цена {price}. " + TEXT, good.amount, "USD", 4),
                      BidOrder(good.url, TEXT, Decimal("0"), "USD", 4), BidOrder(good.url, TEXT, good.amount, "USD", 0)]:
            self.assertTrue(order_problem(order))
            with patch.object(BrowserBidder, "_run", AsyncMock()) as run, self.assertRaises(BidSubmitError) as raised:
                await bidder.submit(order)
            self.assertEqual(raised.exception.reason, "gap")
            run.assert_not_awaited()


class BulkRunTests(unittest.IsolatedAsyncioTestCase):
    async def run_bulk(self, projects, results, *, submit=None, placed=()):
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=777)
        self.bidder = Mock(submit=submit or AsyncMock(), sent_today=Mock(return_value=0))
        self.generator = Mock(generate_bid=AsyncMock(side_effect=results))
        self.ai_store = Mock(bid_sent=Mock(side_effect=lambda user, pid: pid in placed))
        self.store = Mock(prefs=AsyncMock(return_value={}), update_prefs=AsyncMock())
        settings = SimpleNamespace(fh_auto_submit_daily_limit=20, ai_auto_bid=False, ai_cost_timezone="Europe/Kyiv")
        run = ai_actions._BULK[AI_OWNER_ID] = {"stop": False}
        await ai_actions._bulk_run(self.bot, AI_OWNER_ID, 900, projects, run, settings=settings, store=self.store,
                                   generator=self.generator, ai_store=self.ai_store, bidder=self.bidder, source=None)
        self.assertNotIn(AI_OWNER_ID, ai_actions._BULK)
        self.assertEqual(common.PLACING, set())
        return self.bot.send_message.await_args.kwargs["text"]

    async def test_complete_bids_are_sent_and_incomplete_ones_are_left_to_the_owner(self):
        summary = await self.run_bulk(
            [project(1), project(2), project(3), project(4), project(5)],
            [bid(), bid(**OMITTED), BidGenerationError("ИИ занят"), bid("Сделаю бота за неделю.\n\n[кейс]"), bid()],
            placed={"5"})
        self.assertEqual(self.bidder.submit.await_count, 1)
        self.assertEqual(self.bidder.submit.await_args.args[0].url, URL.format(1))
        self.ai_store.mark_bid_sent.assert_called_once_with(AI_OWNER_ID, "1")
        self.assertIn("Отправлено: <b>1</b>", summary)
        self.assertIn("Нужен ты: <b>2</b>", summary)
        self.assertIn("заказчик не указал бюджет", summary)
        self.assertIn("Не получилось: <b>1</b>", summary)
        self.assertIn("Отклик уже был: 1", summary)
        self.assertIn("Проект &lt;2&gt;", summary)
        self.store.update_prefs.assert_awaited_with(panel_id=777)
        self.bot.delete_message.assert_awaited_once()

    async def test_daily_limit_ends_the_pass(self):
        submit = AsyncMock(side_effect=[None, BidSubmitError("limit", "Достигнут дневной лимит.")])
        summary = await self.run_bulk([project(1), project(2), project(3)], [bid(), bid(), bid()], submit=submit)
        self.assertEqual(self.generator.generate_bid.await_count, 2)
        self.assertIn("Отправлено: <b>1</b>", summary)
        self.assertIn("Остановился: дневной лимит", summary)
        # The bid the limit stopped is ready: it waits in the queue, the last project was not reached.
        self.assertIn("В очереди, отправлю сам: <b>1</b>", summary)
        self.assertIn("Не дошёл до 1 проекта", summary)
        queue = self.store.update_prefs.await_args_list[0].kwargs["autopilot_queue"]
        self.assertEqual([(i["id"], i["why"], i["src"]) for i in queue], [("2", "limit", "manual")])

    async def test_a_silent_ai_ends_the_pass_instead_of_failing_on_every_project(self):
        summary = await self.run_bulk([project(n) for n in range(1, 7)], [BidGenerationError("нет ответа")] * 6)
        self.assertEqual(self.generator.generate_bid.await_count, 3)
        self.bidder.submit.assert_not_awaited()
        self.assertIn("Ни один отклик не ушёл", summary)
        self.assertIn("ИИ не ответил несколько раз подряд", summary)

    async def test_stop_button_ends_the_pass_before_the_next_project(self):
        async def submit(order, **kwargs):
            ai_actions._BULK[AI_OWNER_ID]["stop"] = True
        summary = await self.run_bulk([project(1), project(2)], [bid(), bid()], submit=AsyncMock(side_effect=submit))
        self.assertEqual(self.bidder.submit.await_count, 1)
        self.assertIn("ты нажал «Остановить»", summary)


if __name__ == "__main__":
    unittest.main()
