"""Commands: each one opens a screen as a fresh panel."""

import logging

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.config import Settings
from app.storage import StateStore

from .. import formatting, keyboards, views
from . import callbacks, common

router = Router(name="commands")
log = logging.getLogger(__name__)


@router.message(CommandStart())
async def handle_start(
    message: Message, settings: Settings, store: StateStore, state: FSMContext, bidder=None, ai_store=None,
) -> None:
    await state.clear()
    await store.set_active(True)
    if store.is_fresh() and not (await store.prefs()).get("welcomed"):
        # The very first /start stays in the chat; the welcome is shown once.
        await store.update_prefs(welcomed=True)
        await common.send_panel(message, store, views.welcome_view(settings), keep_command=True)
    else:
        await common.send_panel(
            message, store, await common.main_view(settings, store, bidder, message.chat.id, ai_store), main=True)
    log.info("sent the main screen to chat %s", message.chat.id)


@router.message(Command("menu", "help", "settings", "cancel"))
async def handle_menu(
    message: Message, settings: Settings, store: StateStore, state: FSMContext, bidder=None, ai_store=None,
) -> None:
    await state.clear()
    await common.send_panel(
        message, store, await common.main_view(settings, store, bidder, message.chat.id, ai_store), main=True)


handle_help = handle_settings = handle_menu


@router.message(Command("stop"))
async def handle_stop(message: Message, store: StateStore, state: FSMContext) -> None:
    await state.clear()
    await store.pause(None)
    await message.answer(formatting.STOPPED, reply_markup=keyboards.stopped_keyboard())


@router.message(Command("pause"))
async def handle_pause(
    message: Message, settings: Settings, store: StateStore, state: FSMContext, bidder=None, ai_store=None,
) -> None:
    await state.clear()
    if await store.is_active():
        await common.send_panel(message, store, (formatting.PAUSE_SCREEN, keyboards.pause_keyboard()))
    else:
        await common.send_panel(
            message, store, await common.main_view(settings, store, bidder, message.chat.id, ai_store), main=True)


@router.message(Command("projects"))
async def handle_projects(message: Message, settings: Settings, store: StateStore, state: FSMContext,
                          ai_store=None) -> None:
    await state.clear()
    projects = await store.recent_projects()
    passed = await store.passed_ids() if views.is_filtered(settings) else None
    view = views.projects_page_view(
        projects, 0, settings, passed_ids=passed,
        sent_ids=callbacks._sent_ids(ai_store, message.chat.id, projects))
    await common.send_panel(message, store, view)


@router.message(Command("categories"))
async def handle_categories(message: Message, settings: Settings, store: StateStore, state: FSMContext) -> None:
    await state.clear()
    await common.send_panel(message, store, await callbacks.categories_view(settings, store))
