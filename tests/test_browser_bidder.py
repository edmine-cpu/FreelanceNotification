import asyncio
import time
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
    return Project("1", URL, "CRM", "", "", "", "", int(time.time()))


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

    def test_refusals_are_not_sent(self):
        for text in ["К сожалению, я не могу помочь с таким проектом, могу предложить другое.",
                     "Не буду браться за это: это нарушает правила площадки.",
                     "Вибачте, не можу допомогти з цим завданням.",
                     "I'm sorry, but I can't help with that request."]:
            with self.subTest(text=text):
                self.assertIn("отказался", bid_gap(result(rendered=text + "\n\nЦена 300 $")))

    def test_ordinary_bids_are_not_refusals(self):
        for text in ["Не могу гарантировать сроки без доступа к API, уточню после созвона.",
                     "Сделаю бота, который не будет помогать спамерам: добавлю антиспам.",
                     "Готов взяться сегодня, сначала проверю текущий код."]:
            with self.subTest(text=text):
                self.assertEqual(bid_gap(result(rendered=text + "\n\nЦена 300 $")), "")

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
    async def run_core(self, bid, bidder, uid=AI_OWNER_ID, prefs=None):
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=555)
        generator = Mock(generate_bid=AsyncMock(return_value=bid), store=Mock())
        screener = Mock(screen=AsyncMock(return_value=SimpleNamespace(allowed=True, tier="core", reason="")))
        store = Mock(prefs=AsyncMock(return_value=prefs or {}), update_prefs=AsyncMock())
        notifier = NotifierLoop(bot, store, Mock(), SimpleNamespace(telegram_chat_id="1", ai_auto_bid=False),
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
        generator.store.mark_bid_sent.assert_called_once_with(AI_OWNER_ID, "1")
        # One message for the project: the notification says the bid is on its way...
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Готовлю и отправляю отклик", bot.send_message.await_args.kwargs["text"])
        # ...and is then redrawn with the sent bid.
        edited = bot.edit_message_text.await_args.kwargs
        self.assertEqual(edited["message_id"], 555)
        self.assertIn("✅ <b>Отклик отправлен</b>", edited["text"])
        self.assertIn("автопилот", edited["text"])
        self.assertIn("<pre>Здравствуйте.", edited["text"])

    async def test_bid_with_gap_is_not_placed(self):
        bidder = Mock(submit=AsyncMock())
        bot, generator = await self.run_core(result(needs_case=True), bidder)
        bidder.submit.assert_not_awaited()
        draft = bot.edit_message_text.await_args.kwargs
        self.assertIn("Нет похожего кейса", draft["text"])
        buttons = [b.callback_data for row in draft["reply_markup"].inline_keyboard for b in row]
        self.assertIn("sent:1", buttons)
        self.assertFalse([b for b in buttons if (b or "").startswith("place:")])
        generator.store.mark_bid_sent.assert_not_called()
        # An edit makes no sound, so the owner is told that this bid waits for them.
        ping = bot.send_message.await_args_list[1].kwargs
        self.assertIn("нужно дописать", ping["text"])
        self.assertEqual(ping["reply_to_message_id"], 555)

    async def test_browser_failure_falls_back_to_manual_bid(self):
        bidder = Mock(submit=AsyncMock(side_effect=BidSubmitError("session", "Сессия Freelancehunt истекла.")))
        bot, generator = await self.run_core(result(), bidder)
        draft = bot.edit_message_text.await_args.kwargs
        self.assertIn("Черновик готов", draft["text"])
        self.assertIn("нужен вход в Freelancehunt", draft["text"])
        buttons = [b.callback_data for row in draft["reply_markup"].inline_keyboard for b in row]
        self.assertIn("place:1:v1", buttons)
        generator.store.mark_bid_sent.assert_not_called()

    async def test_other_users_never_submit(self):
        bidder = Mock(submit=AsyncMock())
        bot, _ = await self.run_core(result(), bidder, uid=101)
        bidder.submit.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertNotIn("Отклик", bot.send_message.await_args.kwargs["text"])


class BidKeyboardTests(unittest.TestCase):
    def callbacks(self, **kwargs):
        from app.telegram import keyboards
        return [b.callback_data for row in keyboards.regen_bid_keyboard("7", "v", **kwargs).inline_keyboard
                for b in row]

    def test_complete_bid_gets_place_button(self):
        self.assertIn("place:7:v", self.callbacks(can_place=True))
        self.assertNotIn("sent:7", self.callbacks(can_place=True))

    def test_bid_with_gap_keeps_manual_button(self):
        self.assertIn("sent:7", self.callbacks(needs_case=True))
        self.assertFalse([c for c in self.callbacks(needs_case=True) if c.startswith("place:")])

    def test_project_card_status_and_generate_button(self):
        from app.telegram import formatting, keyboards
        self.assertIn("Отклик отправлен", formatting.format_project_notification(project(), bid_placed=True))
        self.assertNotIn("Отклик", formatting.format_project_notification(project(), bid_placed=False))
        self.assertNotIn("Отклик", formatting.format_project_notification(project()))
        def gen(**kw):
            return [b.callback_data for row in keyboards.project_detail_keyboard(project(), ai_enabled=True, **kw)
                    .inline_keyboard for b in row if b.callback_data]
        self.assertIn("gen:1", gen())
        self.assertNotIn("gen:1", gen(bid_placed=True))


if __name__ == "__main__":
    unittest.main()
