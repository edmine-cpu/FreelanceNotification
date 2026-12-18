"""What every handler needs: showing a screen, the owner check, shared state."""

import logging
import time
from decimal import Decimal

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from app import autopilot
from app.ai.policy import ai_allowed
from app.config import Settings
from app.storage import StateStore

from .. import keyboards, views

log = logging.getLogger(__name__)

OWNER_ONLY = "Это доступно только владельцу бота."
NOT_YOURS = "Эта кнопка тебе недоступна."
OPEN_FAILED = "Не получилось открыть. Попробуй ещё раз."

# Projects whose bid is being posted now: a second click, or the autopilot
# working on the same project, must not post it twice.
PLACING: set[tuple[int, str]] = set()

# The owner's count of matching projects without a bid, from the last time the
# list was built. Building it asks the AI filter and the site, so the main
# screen shows the remembered number rather than recount on every open.
_TODO: dict[int, tuple[float, int]] = {}
_TODO_TTL = 30 * 60


# Messages that show the main screen now, chat id -> message id: they are
# redrawn every minute from local data. Kept in prefs too (MAIN_PANEL_PREF),
# so the refresh goes on after a restart; DIRTY holds chats not saved yet.
MAIN_PANELS: dict[int, int] = {}
DIRTY_PANELS: set[int] = set()
MAIN_PANEL_PREF = "main_panel_id"


def mark_main(chat_id: int, message_id: int | None) -> None:
    if isinstance(message_id, int) and MAIN_PANELS.get(chat_id) != message_id:
        MAIN_PANELS[chat_id] = message_id
        DIRTY_PANELS.add(chat_id)


def forget_main(chat_id: int, message_id: int | None = None) -> None:
    """The message shows another screen now; without message_id, any panel of the chat."""
    if chat_id in MAIN_PANELS and (message_id is None or MAIN_PANELS[chat_id] == message_id):
        del MAIN_PANELS[chat_id]
        DIRTY_PANELS.add(chat_id)


def remember_todo(user_id: int, count: int) -> None:
    _TODO[user_id] = (time.monotonic(), count)


def todo_count(user_id: int) -> int | None:
    saved = _TODO.get(user_id)
    if not saved or time.monotonic() - saved[0] > _TODO_TTL:
        return None
    return saved[1]


def bid_sent_now(user_id: int) -> None:
    saved = _TODO.get(user_id)
    if saved and saved[1] > 0:
        _TODO[user_id] = (saved[0], saved[1] - 1)


def balance_info(prefs: dict, ai_store) -> dict | None:
    """The API balance as the bot knows it. Anthropic has no balance endpoint,
    so it is the amount the owner entered minus what the bot spent since.
    left is None until the owner enters it; empty: the API refused for lack of money."""
    if ai_store is None:
        return None
    try:
        start, since = Decimal(str(prefs["api_balance"])), float(prefs["api_balance_at"])
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return {"left": None, "empty": ai_store.out_of_credit()}
    spent = ai_store.spent_since(since)
    return {"left": start - spent, "start": start, "spent": spent, "since": since,
            "empty": ai_store.out_of_credit(since)}


def is_owner(event: CallbackQuery | Message) -> bool:
    return bool(event.from_user) and ai_allowed(event.from_user.id)


def sent_today(bidder) -> int | None:
    """Bids posted through the browser today; None when the browser is off."""
    if bidder is None:
        return None
    try:
        return int(bidder.sent_today())
    except (AttributeError, TypeError, ValueError):
        return None


def manual_today(bidder) -> int | None:
    """How many of today's bids the owner sent with a button; None when unknown."""
    if bidder is None:
        return None
    try:
        return int(bidder.manual_today())
    except (AttributeError, TypeError, ValueError):
        return None


async def edit(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None,
               *, parse_mode: str | None = "HTML") -> bool:
    """Redraw the message the button belongs to. The caller marks it with
    mark_main when the new screen is the main one."""
    forget_main(callback.message.chat.id, callback.message.message_id)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode,
                                         disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            return True
        log.exception("editMessageText failed")
        return False
    except TelegramAPIError:
        log.exception("editMessageText failed")
        return False
    return True


async def delete(message: Message) -> bool:
    try:
        await message.delete()
    except TelegramAPIError:
        return False
    return True


async def send_panel(message: Message, store: StateStore, view: views.View, *, keep_command: bool = False,
                     main: bool = False) -> int | None:
    """Answer a command with a fresh panel and remove the previous one, so the
    chat keeps a single navigation message. main: the panel is the main screen."""
    text, markup = view
    try:
        sent = await message.answer(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramAPIError:
        log.exception("failed to send the panel")
        return None
    forget_main(message.chat.id)
    if main:
        mark_main(message.chat.id, sent.message_id)
    previous = (await store.prefs()).get("panel_id")
    await store.update_prefs(panel_id=sent.message_id)
    if isinstance(previous, int) and previous != sent.message_id:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=previous)
        except TelegramAPIError:
            pass
    if not keep_command:
        await delete(message)
    return sent.message_id


async def show(event: CallbackQuery | Message, store: StateStore, view: views.View) -> None:
    """A button redraws its message; a command gets a new panel."""
    if isinstance(event, CallbackQuery):
        await edit(event, *view)
    else:
        await send_panel(event, store, view)


async def main_view(settings: Settings, store: StateStore, bidder, user_id: int, ai_store=None) -> views.View:
    prefs = await store.prefs()
    active = await store.is_active()
    owner = ai_allowed(user_id)
    watched = {category.skill_id for category in settings.categories}
    return views.main_view(
        settings,
        active=active,
        pause_until=prefs.get("pause_until") if not active else None,
        muted=len(await store.muted_skill_ids() & watched),
        pilot=await autopilot.load(store, settings, bidder) if owner else None,
        sent_today=sent_today(bidder) if owner else None,
        manual_today=manual_today(bidder) if owner else None,
        todo=todo_count(user_id) if owner else None,
        balance=balance_info(prefs, ai_store) if owner and settings.ai_active else None,
        updated=time.time(),
    )


async def edit_main(callback: CallbackQuery, view: views.View) -> None:
    """Redraw the button's message as the main screen and keep it refreshed."""
    if await edit(callback, *view):
        mark_main(callback.message.chat.id, callback.message.message_id)


async def ensure_allowed(callback: CallbackQuery, settings: Settings) -> bool:
    """The button belongs to this user's private chat, and to their role."""
    data = callback.data or ""
    if data.startswith(keyboards.OWNER_ONLY_PREFIXES) and not ai_allowed(callback.from_user.id):
        await callback.answer(OWNER_ONLY, show_alert=True)
        return False
    if (
        callback.message is not None
        and str(callback.message.chat.id) == str(settings.telegram_chat_id)
        and str(callback.from_user.id) == str(settings.telegram_chat_id)
    ):
        return True
    await callback.answer(NOT_YOURS, show_alert=True)
    return False


async def render(bot, chat_id, message_id: int | None, view: views.View, *, fallback: bool = True,
                 reply_to: int | None = None) -> bool:
    """Redraw a project's message. When it cannot be edited (deleted by the
    user, too old), the same state is sent as a new message instead."""
    text, markup = view
    if message_id is not None:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                        reply_markup=markup, parse_mode="HTML",
                                        disable_web_page_preview=True)
            return True
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return True
            log.warning("could not redraw message %s: %s", message_id, exc)
        except TelegramAPIError as exc:
            log.warning("could not redraw message %s: %s", message_id, exc)
    if not fallback:
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, parse_mode="HTML",
                               disable_web_page_preview=True,
                               **({"reply_to_message_id": reply_to} if reply_to else {}))
    except TelegramAPIError:
        log.exception("could not send the message again")
        return False
    return True
