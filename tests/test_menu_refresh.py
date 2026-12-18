"""The main screen redraws itself every minute from local data only."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramBadRequest

from app.config import Settings
from app.storage.users import UserRegistry
from app.telegram import formatting
from app.telegram.handlers import common
from app.telegram.menu_refresh import MenuRefresher

CHAT = 555


class MenuRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(_env_file=None, telegram_bot_token="123456:ABC", freelancehunt_token="test",
                                 state_file=Path(self.temp.name) / "state.json", skill_ids="180")
        self.registry = UserRegistry(self.settings)
        await self.registry.get(CHAT)
        common.MAIN_PANELS.clear()
        common.DIRTY_PANELS.clear()
        self.addCleanup(common.MAIN_PANELS.clear)
        self.addCleanup(common.DIRTY_PANELS.clear)
        self.bot = Mock(edit_message_text=AsyncMock())

    def refresher(self):
        return MenuRefresher(self.bot, self.registry, interval=0.01)

    def test_main_screen_says_when_it_was_updated(self):
        text = formatting.format_main(categories=1, muted=0, active=True, updated=0, tz="UTC")
        self.assertIn("Обновлено в 00:00:00", text)
        self.assertNotIn("Обновлено", formatting.format_main(categories=1, muted=0, active=True))

    async def test_tick_redraws_only_the_open_main_screen(self):
        await self.refresher().tick()
        self.bot.edit_message_text.assert_not_awaited()

        common.mark_main(CHAT, 42)
        await self.refresher().tick()
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((kwargs["chat_id"], kwargs["message_id"]), (CHAT, 42))
        self.assertIn("Обновлено в", kwargs["text"])

        self.bot.edit_message_text.reset_mock()
        common.forget_main(CHAT, 42)  # the user opened another screen
        await self.refresher().tick()
        self.bot.edit_message_text.assert_not_awaited()

    async def test_button_edit_stops_the_refresh_and_main_edit_starts_it(self):
        callback = Mock(message=Mock(chat=Mock(id=CHAT), message_id=7, edit_text=AsyncMock()))
        common.mark_main(CHAT, 7)
        await common.edit(callback, "Проекты", None)
        self.assertNotIn(CHAT, common.MAIN_PANELS)
        await common.edit_main(callback, ("Главная", None))
        self.assertEqual(common.MAIN_PANELS[CHAT], 7)

    async def test_deleted_message_is_forgotten(self):
        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=Mock(), message="Bad Request: message to edit not found")
        common.mark_main(CHAT, 42)
        await self.refresher().tick()
        self.assertNotIn(CHAT, common.MAIN_PANELS)

    async def test_open_main_screen_survives_a_restart(self):
        common.mark_main(CHAT, 42)
        await self.refresher().save()
        common.MAIN_PANELS.clear()
        await self.refresher().load()
        self.assertEqual(common.MAIN_PANELS, {CHAT: 42})

        common.forget_main(CHAT)
        stop = asyncio.Event()
        stop.set()
        await self.refresher().run(stop)  # saves on shutdown
        context = await self.registry.get(CHAT)
        self.assertNotIn(common.MAIN_PANEL_PREF, await context.store.prefs())


if __name__ == "__main__":
    unittest.main()
