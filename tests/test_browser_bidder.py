import asyncio
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.ai.policy import AI_OWNER_ID
from app.browser import BidSubmitError, bid_gap, order_from_bid
from app.browser.freelancehunt import BidOrder, form_amount
from app.notifier import loop as loop_module
from app.notifier.loop import NotifierLoop
from app.projects import Project

URL = "https://freelancehunt.com/project/x/1.html"


def project():
    return Project("1", URL, "CRM", "", "", "", "", 0)


def result(**changes):
    data = {"rendered": "Здравствуйте.\n\nЦена 300 $, срок 3-4 дня, начну сегодня. Пишите",
            "version": "v1", "needs_case": False,
            "quote": {"tier": "crm:M", "amount": "300", "currency": "USD", "deadline": "3-4",
                      "fx_snapshot": {"UAH": "41.5", "EUR": "0.9", "PLN": "4"}}}
    data.update(changes)
    return data


class BidGapTests(unittest.TestCase):
    def test_complete_bid_has_no_gap(self):
        self.assertEqual(bid_gap(result()), "")

    def test_gaps(self):
        omitted = {"tier": "omit", "amount": None, "currency": None, "deadline": None}
        for case in [result(needs_case=True), result(quote=omitted),
                     result(rendered="Здравствуйте.\n\n[Делал похожую CRM]\n\nЦена"),
                     result(rendered="Цена {price}")]:
            with self.subTest(case=case["rendered"][:20]):
                self.assertTrue(bid_gap(case))

    def test_order_uses_upper_deadline(self):
        order = order_from_bid(URL, result())
        self.assertEqual((order.amount, order.currency, order.days), (Decimal("300"), "USD", 4))


class FormAmountTests(unittest.TestCase):
    def order(self, amount, currency):
        return BidOrder(URL, "text", Decimal(amount), currency, 4, {"UAH": "41.5"})

    def test_same_currency(self):
        self.assertEqual(form_amount(self.order("12000", "UAH"), "UAH"), Decimal("12000"))

    def test_converts_with_quote_rates_and_rounds_up(self):
        self.assertEqual(form_amount(self.order("12000", "UAH"), "USD"), Decimal("290"))
        self.assertEqual(form_amount(self.order("300", "USD"), "UAH"), Decimal("12500"))

    def test_unknown_currency(self):
        with self.assertRaises(BidSubmitError):
            form_amount(self.order("300", "USD"), "GBP")


class AutoSubmitTests(unittest.IsolatedAsyncioTestCase):
    async def run_core(self, bid, bidder, uid=AI_OWNER_ID):
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=555)
        generator = Mock(generate_bid=AsyncMock(return_value=bid), store=Mock())
        screener = Mock(screen=AsyncMock(return_value=SimpleNamespace(allowed=True, tier="core", reason="")))
        notifier = NotifierLoop(bot, Mock(), Mock(), SimpleNamespace(telegram_chat_id="1", ai_auto_bid=False),
                                screener=screener, bid_generator=generator, user_id=uid, bidder=bidder)
        await notifier._passes_primary_check(project())
        self.assertTrue(await notifier._send_project(project()))
        await asyncio.gather(*list(loop_module._BACKGROUND))
        return bot, generator

    async def test_complete_bid_is_placed_and_reported(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_core(result(), bidder)
        order = bidder.submit.await_args.args[0]
        self.assertEqual((order.url, order.amount, order.days), (URL, Decimal("300"), 4))
        reply = bot.send_message.await_args_list[1].kwargs
        self.assertTrue(reply["text"].startswith("✅ <b>Отклик сделан</b>"))
        self.assertEqual(reply["reply_to_message_id"], 555)
        generator.store.mark_bid_sent.assert_called_once_with(AI_OWNER_ID, "1")

    async def test_bid_with_gap_is_not_placed(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_core(result(needs_case=True), bidder)
        bidder.submit.assert_not_awaited()
        reply = bot.send_message.await_args_list[1].kwargs
        self.assertIn("Автоотклик не отправлен", reply["text"])
        generator.store.mark_bid_sent.assert_not_called()

    async def test_browser_failure_falls_back_to_manual_bid(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("session", "Сессия Freelancehunt истекла.")))
        bot, generator = await self.run_core(result(), bidder)
        reply = bot.send_message.await_args_list[1].kwargs
        self.assertIn("Сессия Freelancehunt истекла", reply["text"])
        self.assertIn("Войдите", reply["text"])
        buttons = [b.callback_data for row in reply["reply_markup"].inline_keyboard for b in row]
        self.assertIn("sent:1", buttons)
        generator.store.mark_bid_sent.assert_not_called()

    async def test_other_users_never_submit(self):
        bidder = Mock(submit=AsyncMock())
        bot, _ = await self.run_core(result(), bidder, uid=101)
        bidder.submit.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 1)


if __name__ == "__main__":
    unittest.main()
