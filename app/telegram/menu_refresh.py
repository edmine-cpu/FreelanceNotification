"""Redraw the open main screens every minute.

Everything the main screen shows is local: the user's prefs, the browser's
counters of sent bids and the AI ledger in SQLite. A refresh sends no request
to Freelancehunt, only one editMessageText to Telegram per open main screen.
"""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError

from app.storage.users import UserRegistry

from .handlers import common

log = logging.getLogger(__name__)

INTERVAL_SEC = 60


class MenuRefresher:
    def __init__(self, bot: Bot, registry: UserRegistry, *, bidder=None, ai_store=None,
                 interval: float = INTERVAL_SEC) -> None:
        self._bot = bot
        self._registry = registry
        self._bidder = bidder
        self._ai_store = ai_store
        self._interval = interval

    async def run(self, stop_event: asyncio.Event) -> None:
        await self.load()
        try:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self._interval)
                    break
                except asyncio.TimeoutError:
                    pass
                await self.tick()
        finally:
            await self.save()

    async def load(self) -> None:
        """Pick up the main screens that were open before a restart."""
        for context in await self._registry.users():
            message_id = (await context.store.prefs()).get(common.MAIN_PANEL_PREF)
            # A chat in DIRTY_PANELS changed its screen since the start: that is newer.
            if (isinstance(message_id, int) and not isinstance(message_id, bool)
                    and context.user_id not in common.DIRTY_PANELS):
                common.MAIN_PANELS.setdefault(context.user_id, message_id)

    async def save(self) -> None:
        for chat_id in list(common.DIRTY_PANELS):
            common.DIRTY_PANELS.discard(chat_id)
            try:
                context = await self._registry.get(chat_id)
                await context.store.update_prefs(**{common.MAIN_PANEL_PREF: common.MAIN_PANELS.get(chat_id)})
            except Exception:
                common.DIRTY_PANELS.add(chat_id)
                log.warning("could not save the main panel of chat %s", chat_id, exc_info=True)

    async def tick(self) -> None:
        for chat_id, message_id in list(common.MAIN_PANELS.items()):
            try:
                await self._refresh(chat_id, message_id)
            except Exception:
                log.warning("could not refresh the main screen of chat %s", chat_id, exc_info=True)
        await self.save()

    async def _refresh(self, chat_id: int, message_id: int) -> None:
        context = await self._registry.get(chat_id)
        settings = await context.settings()
        text, markup = await common.main_view(settings, context.store, self._bidder, chat_id, self._ai_store)
        if common.MAIN_PANELS.get(chat_id) != message_id:
            return  # the user opened another screen meanwhile
        try:
            await self._bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                              reply_markup=markup, parse_mode="HTML",
                                              disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
            # Deleted by the user, or cannot be edited any more: stop refreshing it.
            log.info("stopped refreshing the main screen of chat %s: %s", chat_id, exc)
            common.forget_main(chat_id, message_id)
        except TelegramForbiddenError as exc:
            log.info("stopped refreshing the main screen of chat %s: %s", chat_id, exc)
            common.forget_main(chat_id, message_id)
        except TelegramAPIError as exc:
            # Telegram is unavailable or rate-limits the bot: try again next minute.
            log.warning("could not refresh the main screen of chat %s: %s", chat_id, exc)
