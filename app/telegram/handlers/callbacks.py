"""Navigation inside the panel: main screen, projects, categories, profile, pause."""

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message

from app import autopilot
from app.ai import BidGenerator
from app.ai.cases import MAX_CASES_BYTES, CasesJsonError, write_cases_json
from app.ai.policy import ai_allowed
from app.ai.prompt_store import PromptJsonError, write_prompt_json
from app.ai.store import AIStore
from app.config import SKILL_NAMES, Settings, build_category, parse_skill_ids
from app.source import FreelancehuntSource
from app.storage import StateStore
from app.telegram.bid_status import FULL_NOTICE, bid_placed, bids_full_now

from .. import formatting, keyboards, views
from . import common
from .common import OWNER_ONLY, edit, ensure_allowed, is_owner

router = Router(name="callbacks")
log = logging.getLogger(__name__)

_MAX_CATEGORY_NAME_LENGTH = 80
_MAX_CATEGORIES = 30
_MAX_SKILL_ID = 2147483647
_MAX_PROMPT_LENGTH = 3500
_TOO_MANY = "Категорий уже 30, это максимум. Удали лишнюю и попробуй снова."
_NO_CATEGORY = "Этой категории у тебя уже нет."
_SKILL_LINK = re.compile(r"skills\[\]=(\d+)")


class SettingsFlow(StatesGroup):
    awaiting_category_id = State()
    awaiting_category_name = State()
    awaiting_prompt_json = State()
    awaiting_system_prompt = State()
    awaiting_profile_name = State()
    awaiting_profile_portfolio = State()
    awaiting_cases = State()


# --- Main screen, removing a message, pause ---


@router.callback_query(F.data == keyboards.CALLBACK_NOOP)
async def handle_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == keyboards.CALLBACK_HIDE)
async def handle_hide(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    common.forget_main(callback.message.chat.id, callback.message.message_id)
    try:
        await callback.message.delete()
    except TelegramAPIError:
        # Telegram lets a bot delete only messages younger than 48 hours.
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        await callback.answer(
            "Сообщение слишком старое, удалить его может только сам Telegram. Кнопки убрал.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data == keyboards.CALLBACK_START)
async def handle_start_menu(callback: CallbackQuery, settings: Settings, store: StateStore,
                            state: FSMContext, bidder=None, ai_store=None) -> None:
    if not await ensure_allowed(callback, settings):
        return
    await state.clear()
    await common.edit_main(callback, await common.main_view(settings, store, bidder, callback.from_user.id, ai_store))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^(pause(:\w+)?|resume)$"))
async def handle_pause(callback: CallbackQuery, settings: Settings, store: StateStore,
                       state: FSMContext, bidder=None, ai_store=None) -> None:
    if not await ensure_allowed(callback, settings):
        return
    await state.clear()
    data = callback.data or ""
    if data == keyboards.CALLBACK_PAUSE:
        await edit(callback, formatting.PAUSE_SCREEN, keyboards.pause_keyboard())
        await callback.answer()
        return
    if data == keyboards.CALLBACK_RESUME:
        await store.set_active(True)
        notice = "Снова слежу за проектами"
    else:
        value = data.partition(":")[2]
        if value == "inf":
            await store.pause(None)
            notice = "Пауза, пока не включишь"
        else:
            minutes = _positive_int(value)
            if not minutes:
                await callback.answer()
                return
            await store.pause(time.time() + minutes * 60)
            notice = "Пауза: " + formatting.duration(minutes * 60)
    await common.edit_main(callback, await common.main_view(settings, store, bidder, callback.from_user.id, ai_store))
    await callback.answer(notice)


# --- Projects ---


@router.callback_query(F.data.startswith(keyboards.CALLBACK_LIST_PREFIX))
async def handle_list_page(callback: CallbackQuery, settings: Settings, store: StateStore,
                           ai_store: AIStore | None = None) -> None:
    if not await ensure_allowed(callback, settings):
        return
    filter_key, page = _parse_list_data(callback.data or "")
    if filter_key != keyboards.LIST_FILTER_ALL and filter_key not in {
        str(category.skill_id) for category in settings.categories
    }:
        await callback.answer(_NO_CATEGORY, show_alert=True)
        return
    projects = await store.recent_projects()
    # With AI off there's no primary check, so nothing is ever marked passed —
    # fall back to showing everything (passed_ids=None disables the filter).
    passed = await store.passed_ids() if views.is_filtered(settings) else None
    text, markup = views.projects_page_view(projects, page, settings, filter_key, passed_ids=passed,
                                            sent_ids=_sent_ids(ai_store, callback.from_user.id, projects))
    await edit(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith(keyboards.CALLBACK_RAW_PREFIX))
async def handle_raw_page(
    callback: CallbackQuery,
    settings: Settings,
    store: StateStore,
    source: FreelancehuntSource,
    ai_store: AIStore | None = None,
) -> None:
    if not await ensure_allowed(callback, settings):
        return
    skill_id, page = _parse_raw_data(callback.data or "")
    category = _find_category(settings, skill_id)
    if category is None:
        await callback.answer(_NO_CATEGORY, show_alert=True)
        return
    # Live, unfiltered view: fetch the category fresh and merge new projects
    # into the cache so the card and the bid can find them later. On a fetch
    # error, fall back to the cached history rather than failing the tap.
    try:
        fetched = await source.fetch_category(skill_id)
        fetched = [
            replace(project, category_name=category.name, category_url=category.listing_url)
            for project in fetched if project.skill_id == skill_id
        ]
        full = {project.id for project in fetched if project.bids_full}
        fetched = [project for project in fetched if not project.bids_full]
        if full:
            await store.remove_projects(full)
        await store.add_projects(fetched)
        projects = fetched
    except Exception:
        log.exception("raw fetch failed for skill %s", skill_id)
        projects = [p for p in await store.recent_projects() if p.skill_id == skill_id]
    text, markup = views.projects_page_view(projects, page, settings, str(skill_id), unfiltered=True,
                                            sent_ids=_sent_ids(ai_store, callback.from_user.id, projects))
    await edit(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith(keyboards.CALLBACK_PICK_CATEGORY_PREFIX))
async def handle_pick_category(callback: CallbackQuery, settings: Settings) -> None:
    if not await ensure_allowed(callback, settings):
        return
    page = _positive_int((callback.data or "").partition(":")[2])
    await edit(callback, *views.category_picker_view(settings, page))
    await callback.answer()


@router.callback_query(F.data.startswith(keyboards.CALLBACK_OPEN_PREFIX))
@router.callback_query(F.data.startswith(keyboards.CALLBACK_SHOW_PREFIX))
async def handle_show_project(
    callback: CallbackQuery,
    settings: Settings,
    store: StateStore,
    ai_store: AIStore | None = None,
    source: FreelancehuntSource | None = None,
    bidder=None,
) -> None:
    """A project's card, drawn in place of the list it was opened from."""
    if not await ensure_allowed(callback, settings):
        return
    _, _, body = (callback.data or "").partition(":")
    project_id, _, origin = body.partition(":")
    owner = is_owner(callback)
    project = await store.find_project(project_id)
    if project is None or _find_category(settings, project.skill_id) is None:
        await callback.answer(
            "Проекта уже нет в истории." + (" Пришли ссылку на него, и я открою." if owner else ""),
            show_alert=True)
        return
    if await bids_full_now(source, project):
        await store.remove_projects({project.id})
        await callback.answer(FULL_NOTICE + " Убрал его из списка.", show_alert=True)
        return
    placed = owner and await bid_placed(ai_store, source, callback.from_user.id, project)
    text, markup = views.project_card_view(project, origin or keyboards.source_all(0), owner=owner,
                                           placed=placed, can_submit=bidder is not None)
    if not await edit(callback, text, markup):
        await callback.answer(common.OPEN_FAILED, show_alert=True)
        return
    await callback.answer()


def _sent_ids(ai_store: AIStore | None, user_id: int, projects) -> set[str] | None:
    """Which of the listed projects already have the owner's bid (local record only)."""
    if ai_store is None or not ai_allowed(user_id):
        return None
    return {project.id for project in projects if ai_store.bid_sent(user_id, project.id)}


# --- Categories ---


async def categories_view(settings: Settings, store: StateStore, page: int = 0) -> views.View:
    return (formatting.format_categories(len(settings.categories), _MAX_CATEGORIES),
            keyboards.categories_keyboard(settings.categories, await store.muted_skill_ids(), page))


def _known_to_add(settings: Settings):
    watched = {category.skill_id for category in settings.categories}
    return [build_category(skill_id) for skill_id in SKILL_NAMES if skill_id not in watched]


def _add_view(settings: Settings, page: int = 0) -> views.View:
    known = _known_to_add(settings)
    return (formatting.format_category_add(len(settings.categories), _MAX_CATEGORIES, has_known=bool(known)),
            keyboards.category_add_keyboard(known, page))


async def _category_view(settings: Settings, store: StateStore, skill_id: int, *, owner: bool,
                         bidder=None, notice: str = "") -> views.View | None:
    category = _find_category(settings, skill_id)
    if category is None:
        return None
    muted = skill_id in await store.muted_skill_ids()
    line = ""
    if owner:
        pilot = await autopilot.load(store, settings, bidder)
        if pilot.effective_mode != autopilot.MODE_OFF:
            line = "не работает" if muted or skill_id in pilot.off_skill_ids else "работает"
    return (formatting.format_category(category, muted=muted, autopilot_line=line, notice=notice),
            keyboards.category_keyboard(category, muted=muted, filtered=views.is_filtered(settings)))


async def _refresh_categories(settings: Settings, store: StateStore) -> None:
    """Bring this request's settings snapshot in line with what was just saved."""
    fallback = parse_skill_ids(settings.skill_ids)
    settings.skill_ids = ",".join(str(item) for item in await store.skill_ids(fallback))
    settings.category_names = await store.category_names()


@router.callback_query(F.data.regexp(r"^cats?(:|$)"))
async def handle_categories(callback: CallbackQuery, settings: Settings, store: StateStore,
                            state: FSMContext, bidder=None) -> None:
    if not await ensure_allowed(callback, settings):
        return
    await state.clear()
    parts = (callback.data or "").split(":")
    owner = is_owner(callback)
    if parts[0] == keyboards.CALLBACK_CATEGORIES:
        await edit(callback, *await categories_view(settings, store, _positive_int(parts[1] if len(parts) > 1 else "")))
        await callback.answer()
        return
    action = parts[1] if len(parts) > 1 else ""
    if action == "add":
        await _handle_category_add(callback, settings, store, state, parts[2:], owner, bidder)
        return
    skill_id = _skill_id(parts[2] if action in {"mute", "ren", "del"} and len(parts) > 2 else action)
    category = _find_category(settings, skill_id)
    if category is None:
        await edit(callback, *await categories_view(settings, store))
        await callback.answer(_NO_CATEGORY, show_alert=True)
        return
    notice = toast = ""
    if action == "mute":
        muted = await store.toggle_muted_skill_id(skill_id)
        toast = "Уведомления выключены" if muted else "Уведомления включены"
    elif action == "ren":
        if parts[3:] == ["reset"]:
            await store.reset_category_name(skill_id)
            await _refresh_categories(settings, store)
            notice = "Вернул стандартное название."
        else:
            await state.set_state(SettingsFlow.awaiting_category_name)
            await state.update_data(category_name_skill_id=skill_id)
            await _remember_menu_message(callback, state)
            custom = skill_id in await store.category_names()
            await edit(callback, formatting.format_category_rename(category.name),
                       keyboards.category_rename_keyboard(skill_id, custom=custom))
            await callback.answer()
            return
    elif action == "del":
        if parts[3:] != ["ok"]:
            await edit(callback, formatting.format_category_delete(category.name),
                       keyboards.category_delete_keyboard(skill_id))
            await callback.answer()
            return
        await store.remove_skill_id(skill_id, parse_skill_ids(settings.skill_ids))
        await _refresh_categories(settings, store)
        await edit(callback, *await categories_view(settings, store))
        await callback.answer(f"Удалил: {category.name}"[:190])
        return
    await edit(callback, *await _category_view(settings, store, skill_id, owner=owner, bidder=bidder, notice=notice))
    await callback.answer(toast)


async def _handle_category_add(callback: CallbackQuery, settings: Settings, store: StateStore,
                               state: FSMContext, rest: list[str], owner: bool, bidder) -> None:
    if not rest or rest[0] == "p":
        await edit(callback, *_add_view(settings, _positive_int(rest[1] if len(rest) > 1 else "")))
        await callback.answer()
        return
    if len(settings.categories) >= _MAX_CATEGORIES:
        await callback.answer(_TOO_MANY, show_alert=True)
        return
    if rest[0] == "id":
        await state.set_state(SettingsFlow.awaiting_category_id)
        await _remember_menu_message(callback, state)
        await edit(callback, formatting.format_category_by_id(),
                   keyboards.cancel_keyboard(keyboards.CALLBACK_ADD_CATEGORY))
        await callback.answer()
        return
    skill_id = _skill_id(rest[0])
    if not skill_id:
        await callback.answer()
        return
    await store.add_skill_id(skill_id, parse_skill_ids(settings.skill_ids))
    await _refresh_categories(settings, store)
    await edit(callback, *_add_view(settings))
    await callback.answer(f"Добавил: {build_category(skill_id, settings.category_names).name}"[:190])


@router.message(SettingsFlow.awaiting_category_id)
async def handle_category_id_message(
    message: Message,
    settings: Settings,
    store: StateStore,
    state: FSMContext,
    bidder=None,
) -> None:
    if not _is_allowed_chat(message.chat.id, settings):
        await common.delete(message)
        return
    await common.delete(message)
    cancel = keyboards.cancel_keyboard(keyboards.CALLBACK_ADD_CATEGORY)

    async def again(error: str) -> None:
        await _edit_menu_from_state(message, state, formatting.format_category_by_id(error), cancel)

    raw = (message.text or "").strip()
    link = _SKILL_LINK.search(unquote(raw))
    try:
        skill_id = int(link.group(1) if link else raw)
    except ValueError:
        await again("⚠️ Не нашёл номер. Пришли число, например 180, или ссылку на категорию.")
        return
    if not 0 < skill_id <= _MAX_SKILL_ID:
        await again("⚠️ Такого номера быть не может. Проверь и пришли ещё раз.")
        return
    fallback = parse_skill_ids(settings.skill_ids)
    if skill_id not in fallback and len(fallback) >= _MAX_CATEGORIES:
        await again("⚠️ " + _TOO_MANY)
        return
    added = await store.add_skill_id(skill_id, fallback)
    await _refresh_categories(settings, store)
    if not added:
        notice = "Эта категория уже добавлена."
    elif skill_id in SKILL_NAMES or skill_id in settings.category_names:
        notice = "Добавил."
    else:
        notice = "Добавил. Дай категории название, чтобы не путаться."
    view = await _category_view(settings, store, skill_id, owner=ai_allowed(settings.ai_user_id),
                                bidder=bidder, notice=notice)
    await _edit_menu_from_state(message, state, *view)
    await state.clear()


@router.message(SettingsFlow.awaiting_category_name)
async def handle_category_name_message(
    message: Message,
    settings: Settings,
    store: StateStore,
    state: FSMContext,
    bidder=None,
) -> None:
    if not _is_allowed_chat(message.chat.id, settings):
        await common.delete(message)
        return
    await common.delete(message)
    data = await state.get_data()
    try:
        skill_id = int(data.get("category_name_skill_id", 0))
    except (TypeError, ValueError):
        skill_id = 0
    category = _find_category(settings, skill_id)
    if category is None:
        await _edit_menu_from_state(message, state, *await categories_view(settings, store))
        await state.clear()
        return

    name = _normalize_category_name(message.text or "")
    error = ""
    if not name:
        error = "⚠️ Название не может быть пустым. Пришли ещё раз."
    elif len(name) > _MAX_CATEGORY_NAME_LENGTH:
        error = f"⚠️ Слишком длинно: максимум {_MAX_CATEGORY_NAME_LENGTH} знаков, у тебя {len(name)}."
    if error:
        custom = skill_id in await store.category_names()
        await _edit_menu_from_state(message, state, formatting.format_category_rename(category.name, error),
                                    keyboards.category_rename_keyboard(skill_id, custom=custom))
        return

    await store.set_category_name(skill_id, name)
    await _refresh_categories(settings, store)
    view = await _category_view(settings, store, skill_id, owner=ai_allowed(settings.ai_user_id),
                                bidder=bidder, notice="Название изменил.")
    await _edit_menu_from_state(message, state, *view)
    await state.clear()


# --- Profile and bid style ---


def _count(path: Path | None, key: str) -> int | None:
    """How many examples or cases the file holds; None when it cannot be read."""
    if path is None:
        return None
    try:
        items = json.loads(path.read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    return len(items) if isinstance(items, list) else None


def _rules(path: Path | None) -> str:
    try:
        return path.read_text(encoding="utf-8").strip() if path else ""
    except OSError:
        return ""


async def _profile_view(store: StateStore, *, owner: bool, system_prompt_path: Path | None = None,
                        prompt_examples_path: Path | None = None, cases_path: Path | None = None,
                        notice: str = "") -> views.View:
    text = formatting.format_profile(
        await store.profile(), owner=owner, notice=notice,
        rules=formatting.telegram_length(_rules(system_prompt_path)) if owner and system_prompt_path else None,
        examples=_count(prompt_examples_path, "examples") if owner else None,
        cases=_count(cases_path, "cases") if owner else None,
    )
    return text, keyboards.profile_keyboard(owner=owner)


async def _send_file(callback: CallbackQuery, path: Path | None, filename: str, caption: str,
                     empty: bytes) -> None:
    try:
        raw = path.read_bytes() if path and path.exists() else empty
        await callback.message.answer_document(
            BufferedInputFile(raw, filename=filename), caption=caption, reply_markup=keyboards.hide_keyboard())
    except (OSError, TelegramAPIError):
        log.exception("failed to send %s", filename)
        await callback.answer("Не получилось отправить файл. Попробуй ещё раз.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.regexp(r"^prof(:|$)"))
async def handle_profile(
    callback: CallbackQuery, settings: Settings, store: StateStore, state: FSMContext,
    system_prompt_path: Path | None = None, prompt_examples_path: Path | None = None,
    cases_path: Path | None = None,
) -> None:
    if not await ensure_allowed(callback, settings):
        return
    await state.clear()
    owner = is_owner(callback)
    paths = dict(system_prompt_path=system_prompt_path, prompt_examples_path=prompt_examples_path,
                 cases_path=cases_path)
    parts = (callback.data or "").split(":")[1:]
    section = parts[0] if parts else ""
    action = parts[1] if len(parts) > 1 else ""
    profile = await store.profile()

    if section in {"name", "url"}:
        key = "name" if section == "name" else "portfolio_url"
        if action == "clear":
            await store.set_profile(**{key: ""})
            await edit(callback, *await _profile_view(store, owner=owner, notice="Очистил.", **paths))
            await callback.answer()
            return
        await state.set_state(SettingsFlow.awaiting_profile_name if section == "name"
                              else SettingsFlow.awaiting_profile_portfolio)
        await _remember_menu_message(callback, state)
        await edit(callback, *_profile_field_view(section == "name", profile.get(key, "")))
    elif section == "rules":
        if action == "get":
            await _send_file(callback, system_prompt_path, "rules.txt", "Правила откликов целиком.", b"")
            return
        if action == "edit":
            await state.set_state(SettingsFlow.awaiting_system_prompt)
            await _remember_menu_message(callback, state)
            await edit(callback, formatting.format_rules_edit(),
                       keyboards.cancel_keyboard(keyboards.CALLBACK_SYSTEM_PROMPT))
        else:
            await edit(callback, formatting.format_rules(_rules(system_prompt_path)), keyboards.rules_keyboard())
    elif section in {"ex", "cases"}:
        examples = section == "ex"
        path = prompt_examples_path if examples else cases_path
        if action == "get":
            await _send_file(
                callback, path, "bids_examples.json" if examples else "cases.json",
                formatting.EXAMPLES_FILE_CAPTION if examples else formatting.CASES_FILE_CAPTION,
                b'{"examples": []}' if examples else b'{"profile_facts": [], "offer": {}, "cases": []}')
            return
        if action == "put":
            await state.set_state(SettingsFlow.awaiting_prompt_json if examples else SettingsFlow.awaiting_cases)
            await _remember_menu_message(callback, state)
            await edit(callback, formatting.format_upload("примеры откликов" if examples else "кейсы"),
                       keyboards.cancel_keyboard(keyboards.CALLBACK_PROMPT_JSON if examples else keyboards.CALLBACK_CASES))
        else:
            await edit(callback, *_file_view(examples, path))
    else:
        await edit(callback, *await _profile_view(store, owner=owner, **paths))
    await callback.answer()


def _profile_field_view(is_name: bool, current: str, error: str = "") -> views.View:
    if is_name:
        return (formatting.format_profile_name(current, error),
                keyboards.profile_field_keyboard("prof:name:clear", filled=bool(current)))
    return (formatting.format_profile_url(current, error),
            keyboards.profile_field_keyboard("prof:url:clear", filled=bool(current)))


def _file_view(examples: bool, path: Path | None, notice: str = "") -> views.View:
    if examples:
        return (formatting.format_examples(_count(path, "examples"), notice),
                keyboards.file_keyboard(keyboards.CALLBACK_PROMPT_JSON))
    return formatting.format_cases(_count(path, "cases"), notice), keyboards.file_keyboard(keyboards.CALLBACK_CASES)


@router.message(SettingsFlow.awaiting_profile_name)
@router.message(SettingsFlow.awaiting_profile_portfolio)
async def handle_profile_message(
    message: Message, settings: Settings, store: StateStore, state: FSMContext,
    system_prompt_path: Path | None = None, prompt_examples_path: Path | None = None,
    cases_path: Path | None = None,
) -> None:
    if not _is_allowed_chat(message.chat.id, settings):
        return
    is_name = await state.get_state() == SettingsFlow.awaiting_profile_name.state
    key = "name" if is_name else "portfolio_url"
    raw = (message.text or "").strip()
    await common.delete(message)
    try:
        value = _validate_profile_name(raw) if is_name else _validate_portfolio_url(raw)
    except ValueError as exc:
        current = (await store.profile()).get(key, "")
        await _edit_menu_from_state(message, state, *_profile_field_view(is_name, current, f"⚠️ {exc}"))
        return
    await store.set_profile(**{key: value})
    view = await _profile_view(
        store, owner=ai_allowed(settings.ai_user_id), notice="Сохранил." if value else "Очистил.",
        system_prompt_path=system_prompt_path, prompt_examples_path=prompt_examples_path, cases_path=cases_path)
    await _edit_menu_from_state(message, state, *view)
    await state.clear()


@router.message(SettingsFlow.awaiting_system_prompt)
async def handle_system_prompt_message(
    message: Message, settings: Settings, bid_generator: BidGenerator | None,
    system_prompt_path: Path, state: FSMContext,
) -> None:
    if not message.from_user or not ai_allowed(message.from_user.id):
        await state.clear()
        await message.answer(OWNER_ONLY)
        return
    if not _is_allowed_chat(message.chat.id, settings):
        return
    cancel = keyboards.cancel_keyboard(keyboards.CALLBACK_SYSTEM_PROMPT)
    prompt = (message.text or "").strip()
    await common.delete(message)
    length = _telegram_length(prompt)
    if not prompt or length > _MAX_PROMPT_LENGTH:
        error = (f"⚠️ Текст пустой или длиннее {_MAX_PROMPT_LENGTH} знаков (у тебя {length}). "
                 "Сократи и пришли ещё раз.")
        await _edit_menu_from_state(message, state, formatting.format_rules_edit(error), cancel)
        return
    try:
        _write_personal_prompt(system_prompt_path, prompt)
        if bid_generator is not None:
            bid_generator.reload_prompt()
    except OSError:
        log.exception("failed to save personal prompt")
        await _edit_menu_from_state(
            message, state, formatting.format_rules_edit("⚠️ Не получилось сохранить. Пришли текст ещё раз."), cancel)
        return
    await _edit_menu_from_state(
        message, state, formatting.format_rules(prompt, "Сохранил. Применю со следующего отклика."),
        keyboards.rules_keyboard())
    await state.clear()


@router.message(SettingsFlow.awaiting_prompt_json)
@router.message(SettingsFlow.awaiting_cases)
async def handle_file_message(
    message: Message,
    settings: Settings,
    bid_generator: BidGenerator | None,
    prompt_examples_path: Path,
    cases_path: Path,
    state: FSMContext,
) -> None:
    """A new examples or cases file, as a document or as text."""
    if not message.from_user or not ai_allowed(message.from_user.id):
        await state.clear()
        await message.answer(OWNER_ONLY)
        return
    if not _is_allowed_chat(message.chat.id, settings):
        await common.delete(message)
        return
    examples = await state.get_state() == SettingsFlow.awaiting_prompt_json.state
    what = "примеры откликов" if examples else "кейсы"
    back = keyboards.CALLBACK_PROMPT_JSON if examples else keyboards.CALLBACK_CASES

    async def again(error: str) -> None:
        await _edit_menu_from_state(message, state, formatting.format_upload(what, error),
                                    keyboards.cancel_keyboard(back))

    try:
        if message.document is not None:
            if (message.document.file_size or 0) > MAX_CASES_BYTES:
                await common.delete(message)
                await again("⚠️ Файл слишком большой. Сократи его и пришли ещё раз.")
                return
            buffer = await message.bot.download(message.document)
            raw = buffer.read()
        elif (message.text or "").strip():
            raw = message.text
        else:
            await common.delete(message)
            await again("⚠️ Жду файл. Пришли его документом.")
            return
    except TelegramAPIError:
        log.exception("failed to download the uploaded file")
        await again("⚠️ Не получилось скачать файл. Пришли его ещё раз.")
        return
    await common.delete(message)
    try:
        if examples:
            write_prompt_json(raw.decode("utf-8") if isinstance(raw, bytes) else raw, prompt_examples_path)
            notice = f"Примеры обновлены: {_count(prompt_examples_path, 'examples') or 0} шт."
        else:
            data = write_cases_json(raw, cases_path)
            notice = f"Кейсы обновлены: {len(data['cases'])} шт."
    except (PromptJsonError, CasesJsonError, UnicodeDecodeError) as exc:
        reason = "это не текстовый файл" if isinstance(exc, UnicodeDecodeError) else str(exc).rstrip(".")
        await again(f"⚠️ В файле ошибка: {reason}. Исправь и пришли ещё раз.")
        return
    if bid_generator is not None:
        bid_generator.reload_prompt()
    await _edit_menu_from_state(message, state, *_file_view(examples, prompt_examples_path if examples else cases_path, notice))
    await state.clear()


# --- Helpers ---


def _is_allowed_chat(chat_id: int, settings: Settings) -> bool:
    return str(chat_id) == str(settings.telegram_chat_id)


async def _remember_menu_message(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(
        menu_chat_id=callback.message.chat.id,
        menu_message_id=callback.message.message_id,
    )


async def _edit_menu_from_state(
    message: Message,
    state: FSMContext,
    text: str,
    markup: InlineKeyboardMarkup,
    *,
    parse_mode: str | None = "HTML",
) -> None:
    """Redraw the panel the input screen was opened in; the user's own message
    is already gone, so the answer appears where the question was."""
    data = await state.get_data()
    chat_id = data.get("menu_chat_id")
    message_id = data.get("menu_message_id")
    if chat_id is not None and message_id is not None:
        try:
            await message.bot.edit_message_text(
                chat_id=int(chat_id),
                message_id=int(message_id),
                text=text,
                reply_markup=markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
            log.exception("editMessageText failed for an input screen")
    try:
        await message.answer(text, reply_markup=markup, parse_mode=parse_mode, disable_web_page_preview=True)
    except TelegramAPIError:
        log.exception("failed to send an input screen")


def _positive_int(raw: str) -> int:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _skill_id(raw: str) -> int:
    value = _positive_int(raw)
    return value if value <= _MAX_SKILL_ID else 0


def _parse_list_data(data: str) -> tuple[str, int]:
    """Parse a `list:<filter>:<page>` callback into (filter_key, page)."""
    parts = data[len(keyboards.CALLBACK_LIST_PREFIX):].split(":")
    filter_key = parts[0] if parts and parts[0] else keyboards.LIST_FILTER_ALL
    return filter_key, _positive_int(parts[1]) if len(parts) > 1 else 0


def _parse_raw_data(data: str) -> tuple[int, int]:
    """Parse a `raw:<skill_id>:<page>` callback into (skill_id, page)."""
    parts = data[len(keyboards.CALLBACK_RAW_PREFIX):].split(":")
    return _skill_id(parts[0]), _positive_int(parts[1]) if len(parts) > 1 else 0


def _find_category(settings: Settings, skill_id: int):
    if not 0 < skill_id <= _MAX_SKILL_ID:
        return None
    return next((category for category in settings.categories if category.skill_id == skill_id), None)


def _normalize_category_name(raw: str) -> str:
    return " ".join(raw.split())


def _validate_profile_name(raw: str) -> str:
    if raw == "-":
        return ""
    value = " ".join(raw.split())
    if not value or len(value) > 80 or any(ord(char) < 32 for char in value):
        raise ValueError("Имя должно быть от 1 до 80 знаков. Пришли ещё раз.")
    return value


def _validate_portfolio_url(raw: str) -> str:
    if raw == "-":
        return ""
    error = "Это не похоже на ссылку. Нужен адрес вида https://example.com, до 500 знаков."
    if not raw or len(raw) > 500 or any(char.isspace() or ord(char) < 32 or char in '<>"\\' for char in raw):
        raise ValueError(error)
    try:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https"} or parsed.username is not None or parsed.password is not None:
            raise ValueError(error)
        host = (parsed.hostname or "").encode("idna").decode("ascii")
        parsed.port  # Reject malformed or out-of-range ports.
        labels = host.rstrip(".").split(".")
        if len(host) > 253 or len(labels) < 2 or any(
            not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in labels
        ):
            raise ValueError(error)
    except (ValueError, UnicodeError):
        raise ValueError(error) from None
    return raw


def _telegram_length(text: str) -> int:
    return formatting.telegram_length(text)


def _write_personal_prompt(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_path = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
