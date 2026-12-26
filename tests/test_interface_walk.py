"""Walk every screen through the real dispatcher and check each outgoing
message against what Telegram accepts: markup, lengths, button data."""

import json
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User

from app.ai import BidGenerator
from app.ai.client import AnthropicClient
from app.ai.policy import AI_OWNER_ID
from app.ai.pricing import AtomicQuoteStore
from app.ai.store import AIStore
from app.config import Settings
from app.storage.users import UserRegistry
from app.telegram.bot import COMMANDS, OWNER_COMMANDS, build_dispatcher
from test_anthropic_client import response
from test_dispatcher_flow import RecordingSession
from functools import partial
from test_public_notifier import project as sample_project

project = partial(sample_project, ts=int(time.time()))

_TAG = re.compile(r'<(/?)(b|i|code|pre|blockquote|a)(?: expandable| href="[^"<>]*")?>')
_ENTITY = re.compile(r"&(?!(?:amp|lt|gt|quot|#x27|#39);)")
SUBSCRIBER = 111


def check_html(text: str) -> str | None:
    """None when Telegram's HTML parser would take the text; else what is wrong."""
    stack = []
    for match in _TAG.finditer(text):
        closing, tag = match.group(1), match.group(2)
        if not closing:
            stack.append(tag)
        elif not stack or stack.pop() != tag:
            return f"unbalanced </{tag}>"
    if stack:
        return f"unclosed <{stack[-1]}>"
    rest = _TAG.sub("", text)
    if "<" in rest or ">" in rest:
        return "raw angle bracket"
    if _ENTITY.search(rest):
        return "raw ampersand"
    return None


class InterfaceWalkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.settings = Settings(_env_file=None, telegram_bot_token="123456:ABC", freelancehunt_token="test",
                                 anthropic_api_key="test", state_file=root / "state.json", skill_ids="180,99")
        self.registry = UserRegistry(self.settings)
        self.owner = await self.registry.get(AI_OWNER_ID)
        self.other = await self.registry.get(SUBSCRIBER)
        tricky = project("43")
        tricky = type(tricky)(**{**tricky.to_dict(), "title": "A <b>& B", "description": "x < y & z > q",
                                 "budget": "5000 UAH"})
        for context in (self.owner, self.other):
            await context.store.add_projects([project(), tricky])
            await context.store.mark_passed(["42", "43"])
        self.store = AIStore(root / "ai.sqlite3")
        self.addCleanup(self.store.close)

        async def transport(request):
            payload = json.loads(request.content)
            data = {"prose": "Сделаю быстро & аккуратно, если a < b"}
            if "scope_tier" in payload["output_config"]["format"]["schema"]["properties"]:
                data["scope_tier"] = "8"
            return response(json.dumps(data, ensure_ascii=False))
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        self.addAsyncCleanup(self.http.aclose)
        client = AnthropicClient("test", "claude-opus-5-5", http=self.http, store=self.store, effort="low")
        generator = BidGenerator(
            client, user_id=AI_OWNER_ID, ai_store=self.store,
            quote_store=AtomicQuoteStore(self.owner.quote_path), system_prompt_path=self.owner.system_prompt_path,
            examples_path=self.owner.prompt_examples_path, profile_provider=self.owner.store.profile)
        self.session = RecordingSession()
        self.bot = Bot("123456:ABC", session=self.session)
        source = Mock(fetch_category=AsyncMock(return_value=[project()]),
                      fetch_project=AsyncMock(return_value=project()),
                      has_my_bid=AsyncMock(return_value=False))
        self.bidder = Mock(submit=AsyncMock(), sent_today=Mock(return_value=3), signed_in=Mock(return_value=True),
                           resume_remote=AsyncMock(return_value=False), check_session=AsyncMock(return_value=""))
        screener = Mock(screen=AsyncMock(return_value=SimpleNamespace(tier="core")))
        self.dp = build_dispatcher(self.settings, self.registry, Mock(return_value=generator), source,
                                   ai_store=self.store, bidder=self.bidder, screener=screener)
        self.sequence = 0

        async def close_dispatcher():
            await self.dp.storage.close()
            await self.dp.fsm.events_isolation.close()
            await self.bot.session.close()
            for router in self.dp.sub_routers:
                router._parent_router = None
            self.dp.sub_routers.clear()
        self.addAsyncCleanup(close_dispatcher)

    async def feed(self, uid, text=None, callback=None):
        self.sequence += 1
        sender = User(id=uid, is_bot=False, first_name="User")
        message = Message(
            message_id=self.sequence if callback is None else 900, date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=sender if callback is None else User(id=123456, is_bot=True, first_name="Bot"), text=text,
            entities=[MessageEntity(type="bot_command", offset=0, length=len(text))]
            if text and text.startswith("/") else None)
        update = Update(
            update_id=self.sequence, message=message if callback is None else None,
            callback_query=CallbackQuery(id=str(self.sequence), from_user=sender, chat_instance="t",
                                         data=callback, message=message) if callback else None)
        before = len(self.session.requests)
        await self.dp.feed_update(self.bot, update)
        return self.session.requests[before:]

    def check(self, step, requests):
        for request in requests:
            where = f"{step} -> {request.__api_method__}"
            text = getattr(request, "text", None) or getattr(request, "caption", None)
            if request.__api_method__ in {"sendMessage", "editMessageText", "sendDocument"} and text:
                self.assertIsNone(check_html(text), f"{where}: {check_html(text)}\n{text}")
                self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096, where)
            if request.__api_method__ == "answerCallbackQuery" and request.text:
                self.assertLessEqual(len(request.text), 200, where)
            markup = getattr(request, "reply_markup", None)
            for row in (markup.inline_keyboard if markup else []):
                self.assertTrue(row, where)
                self.assertLessEqual(len(row), 5, where)
                for button in row:
                    self.assertTrue(button.text.strip(), where)
                    self.assertTrue(button.callback_data or button.url or button.web_app, where)
                    self.assertLessEqual(len((button.callback_data or "").encode()), 64, where)

    async def walk(self, uid, steps):
        for step in steps:
            kind, _, value = step.partition(" ")
            requests = await self.feed(uid, **({"callback": value} if kind == "tap" else {"text": value}))
            self.assertTrue(requests, f"{step}: the bot stayed silent")
            self.check(step, requests)
            if kind == "tap":
                self.assertIn("answerCallbackQuery", [request.__api_method__ for request in requests],
                              f"{step}: the button was left spinning")
        return self.session.requests

    async def test_owner_reaches_every_screen(self):
        cases = '{"profile_facts": [], "offer": {}, "cases": []}'
        await self.walk(AI_OWNER_ID, [
            "say /start", "say /menu", "tap start",
            # projects
            "tap list:all:0", "tap pcat:0", "tap list:180:0", "tap raw:180:0", "tap open:43:a0",
            "tap open:42:c180.0", "tap show:42", "say /projects",
            # categories
            "tap cats", "tap cat:180", "tap cat:mute:180", "tap cat:mute:180", "tap cat:ren:180",
            "say Мои <боты> & скрипты", "tap cat:ren:180:reset", "tap cat:add", "tap cat:add:22",
            "tap cat:add:id", "say не число", "say https://freelancehunt.com/projects?skills[]=777",
            "tap cat:del:777", "tap cat:del:777:ok", "say /categories",
            # profile and bid style
            "tap prof", "tap prof:name", "say Никита <N>", "tap prof:url", "say не ссылка",
            "say https://example.com/?a=1&b=2", "tap prof:name:clear", "tap prof:url:clear",
            "tap prof:rules", "tap prof:rules:edit", "say Пиши <кратко> & по делу", "tap prof:rules:get",
            "tap prof:ex", "tap prof:ex:get", "tap prof:ex:put", "say это не файл",
            'say {"examples": []}', "tap prof:cases", "tap prof:cases:get", "tap prof:cases:put", "say " + cases,
            # autopilot
            "tap ap", "tap ap:mode:off", "tap ap:mode:draft", "tap ap:mode:auto", "tap ap:mode:auto:ok",
            "tap ap:limit", "tap ap:limit:10", "tap ap:cats", "tap ap:cat:180:0", "tap ap:cats:all",
            "tap ap:maybe", "tap ap:maybe:draft", "tap ap:budget", "tap ap:budget:3000", "tap ap:nobudget",
            "tap ap:pause", "tap ap:pause:60", "tap ap", "tap ap:resume", "tap ap:unblock", "say /autopilot",
            # bids
            "tap bids", "tap bids:stats", "tap bids:cost", "tap todo:0", "say /todo", "say /bid_stats",
            "say /ai_usage", "tap bids:bal", "say много", "say $25,5", "tap bids:bal", "tap bids:cost",
            "tap start", "tap bulk", "tap todo:0", "tap bulk:stop",
            # pause
            "tap pause", "tap pause:180", "tap start", "tap resume", "say /pause", "say /stop", "tap resume",
            # buttons of the previous interface
            "tap settings", "tap settings:profile", "tap settings:notifications", "tap settings:toggle_mute:180",
            "tap settings:edit_name:180", "tap settings:remove_category:180", "tap settings:system_prompt",
            "tap settings:prompt_json", "tap settings:cases", "tap settings:add_category", "tap ai_usage",
            "tap noop", "tap hide",
        ])
        prefs = await self.owner.store.prefs()
        self.assertEqual((prefs["autopilot_mode"], prefs["autopilot_limit"], prefs["autopilot_maybe"]),
                         ("auto", 10, "draft"))
        self.assertEqual((prefs["autopilot_min_budget"], prefs["autopilot_no_budget"]), (3000, False))
        self.assertNotIn("autopilot_off_skills", prefs)
        self.assertTrue(await self.owner.store.is_active())
        self.assertEqual(await self.owner.store.skill_ids([]), [180, 99, 22])
        self.assertEqual(prefs["api_balance"], "25.50")

    async def test_balance_is_entered_once_and_shown_on_the_main_screen(self):
        requests = await self.feed(AI_OWNER_ID, text="/menu")
        self.assertIn("Баланс API: <b>не указан</b>", requests[0].text)
        await self.walk(AI_OWNER_ID, ["tap bids:bal", "say 10"])
        await self.walk(AI_OWNER_ID, ["tap gen:42"])  # one paid request: 100 in, 50 out on claude-opus-5-5
        requests = await self.feed(AI_OWNER_ID, callback="start")
        self.assertIn("Баланс API: <b>≈ $10.00</b>", requests[0].text)
        self.assertEqual(self.store.spent_since(0), Decimal("0.0014"))
        requests = await self.feed(AI_OWNER_ID, callback="bids:cost")
        self.assertIn("Указан $10.00", requests[0].text)
        await self.walk(AI_OWNER_ID, ["tap bids:bal:clear"])
        self.assertNotIn("api_balance", await self.owner.store.prefs())

    async def test_one_button_bids_on_every_project_without_a_bid(self):
        from app.telegram.handlers import ai_actions
        requests = await self.walk(AI_OWNER_ID, ["tap todo:0"])
        self.assertIn("bulk", [b.callback_data for r in requests if getattr(r, "reply_markup", None)
                               for row in r.reply_markup.inline_keyboard for b in row])
        before = len(self.session.requests)
        await self.walk(AI_OWNER_ID, ["tap bulk"])
        self.assertIn("Без отклика: <b>2</b>", self.session.requests[-1].text)
        self.bidder.submit.assert_not_awaited()
        before = len(self.session.requests)
        await self.walk(AI_OWNER_ID, ["tap bulk:go"])
        await ai_actions._BULK[AI_OWNER_ID]["task"]
        self.assertEqual(self.bidder.submit.await_count, 2)
        self.assertEqual(ai_actions._BULK, {})
        done = self.session.requests[before:]
        self.check("bulk:go", done)
        summary = [r for r in done if r.__api_method__ == "sendMessage"][-1]
        self.assertIn("Отправлено: <b>2</b>", summary.text)
        self.assertEqual(done[-1].__api_method__, "deleteMessage")
        # Nothing is left, so the next press has nothing to send.
        await self.walk(AI_OWNER_ID, ["tap bulk"])
        self.assertTrue(any("Всё разобрано" in (getattr(r, "text", "") or "") for r in self.session.requests[-2:]))
        self.assertEqual(self.bidder.submit.await_count, 2)

    async def test_owner_bid_goes_through_every_state_in_one_message(self):
        await self.walk(AI_OWNER_ID, [
            "say https://freelancehunt.com/project/sozdat-bota/42.html",
            "tap gen:42", "tap regen:42:" + "x", "tap open:43:a0", "tap cgen:43:a0", "tap cgenplace:42:t0",
        ])
        texts = [getattr(r, "text", "") or "" for r in self.session.requests]
        self.assertTrue(any("Черновик готов" in text and "быстро &amp; аккуратно, если a &lt; b" in text for text in texts))
        self.assertTrue(any("Отклик готовлю ниже" in text for text in texts))
        self.assertTrue(any("Отклик отправлен" in text for text in texts))
        self.bidder.submit.assert_awaited_once()

    async def test_subscriber_sees_only_what_works_for_them(self):
        await self.walk(SUBSCRIBER, [
            "say /start", "say /menu", "tap list:all:0", "tap pcat:0", "tap raw:180:0", "tap open:42:a0",
            "tap cats", "tap cat:180", "tap cat:add", "tap pause", "tap pause:inf", "tap resume", "say /stop",
            "say /projects", "say /categories", "tap prof", "tap prof:name", "say Аня",
        ])
        seen = {button.callback_data for request in self.session.requests
                for row in (getattr(getattr(request, "reply_markup", None), "inline_keyboard", None) or [])
                for button in row if button.callback_data}
        owner_only = [data for data in seen if data.startswith(("ap", "bids", "todo:", "gen", "cgen", "place:",
                                                               "regen:", "sent:", "prof:rules", "prof:ex",
                                                               "prof:cases"))]
        self.assertEqual(owner_only, [])
        # Owner buttons pressed anyway (an old message, a forged callback) are refused.
        for data in ["ap", "ap:mode:auto:ok", "bids:cost", "todo:0", "gen:42", "cgen:42:a0", "prof:rules:edit"]:
            requests = await self.feed(SUBSCRIBER, callback=data)
            self.assertIn("только владельцу", requests[-1].text, data)
        self.assertEqual(await self.other.store.prefs(), {"welcomed": True, "panel_id": (await self.other.store.prefs())["panel_id"]})

    def test_command_menu_is_valid(self):
        for command in [*COMMANDS, *OWNER_COMMANDS]:
            self.assertRegex(command.command, r"^[a-z0-9_]{1,32}$")
            self.assertLessEqual(len(command.description), 256)


if __name__ == "__main__":
    unittest.main()
