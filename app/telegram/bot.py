from collections.abc import Callable

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand, BotCommandScopeChat

from app.config import Settings
from app.ai import BidGenerator
from app.source import FreelancehuntSource
from app.storage.users import UserContext, UserRegistry

from .handlers import ai_actions, autopilot, callbacks, commands
from app.ai.store import AIStore
from .user_context import UserContextMiddleware

# The "Menu" button of the chat. Other commands (/start, /stop, /bid_stats,
# /ai_usage, /settings) keep working without being listed.
COMMANDS = [
    BotCommand(command="menu", description="Главный экран"),
    BotCommand(command="projects", description="Проекты"),
    BotCommand(command="categories", description="Категории"),
    BotCommand(command="pause", description="Пауза и возобновление"),
    BotCommand(command="cancel", description="Отменить ввод"),
]
OWNER_COMMANDS = [
    BotCommand(command="menu", description="Главный экран"),
    BotCommand(command="projects", description="Проекты"),
    BotCommand(command="todo", description="Проекты без отклика"),
    BotCommand(command="autopilot", description="Автопилот"),
    BotCommand(command="pause", description="Пауза и возобновление"),
    BotCommand(command="cancel", description="Отменить ввод"),
]


async def setup_commands(bot: Bot, owner_id: int | None) -> None:
    """Fill the chat's command menu; the owner gets the bid commands too."""
    await bot.set_my_commands(COMMANDS)
    if owner_id:
        await bot.set_my_commands(OWNER_COMMANDS, scope=BotCommandScopeChat(chat_id=owner_id))


def build_bot(token: str) -> Bot:
    return Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


def build_dispatcher(
    settings: Settings,
    registry: UserRegistry,
    generator_factory: Callable[[UserContext], BidGenerator | None],
    source: FreelancehuntSource,
    *, ai_store: AIStore | None = None,
    bidder=None,
    screener=None,
) -> Dispatcher:
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp["source"] = source
    dp["ai_store"] = ai_store or AIStore(settings.state_file.parent / "ai.sqlite3")
    # The signed-in browser that posts bids; None when off.
    dp["bidder"] = bidder
    # The primary check, for the owner's "Без отклика" list; None with AI off.
    dp["screener"] = screener
    middleware = UserContextMiddleware(registry, generator_factory, dp["ai_store"])
    dp.message.outer_middleware(middleware)
    dp.callback_query.outer_middleware(middleware)
    dp.include_router(commands.router)
    dp.include_router(callbacks.router)
    dp.include_router(autopilot.router)
    dp.include_router(ai_actions.router)
    return dp
