"""Owner-only manual bids. Pending corrections and operation IDs survive restart."""
import asyncio
import html
import logging
import json
import re
import time

import httpx
from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.ai import BidGenerator, BidGenerationError
from app.ai.policy import ACCESS_DENIED, ai_allowed
from app.ai.store import AIStore
from app.browser import BidSubmitError, BrowserBidder, bid_gap, order_from_bid
from app.config import Settings
from app.llm import QuotaExceededError
from app.source import FreelancehuntSource
from app.storage import StateStore
from app.projects import Project
from .. import formatting, keyboards
from ..views import projects_page_view
from ..bid_status import FULL_NOTICE, bid_placed

router = Router(name="ai_actions")
log = logging.getLogger(__name__)
_MAX_CORRECTIONS = 2000
# Requests to edit money/time cannot be fulfilled by a prose-only operation.
_CHANGE = r"(?:пересч[иі]т|переоцен|зменш|збільш|измени|изменить|меняй|сниз|повыс|увелич|уменьш|поменя|зміни|оцени|оціни|постав|сделай|зроби|recalculate|change|reduce|increase|set)"
_PRICE = r"\b(?:цен[ауые]|ценник\w*|стоимост\w*|бюджет\w*|час(?:а|ов|ы)?|срок\w*|цін[ауиі]|вартіст\w*|годин\w*|термін\w*|price|cost|hours?|deadline)\b"
_REPRICE = re.compile(rf"(?is){_CHANGE}.{{0,60}}{_PRICE}|{_PRICE}.{{0,60}}{_CHANGE}|(?:дешевле|дороже|cheaper|more expensive)|{_CHANGE}.{{0,40}}(?:\d+\s*(?:USD|UAH|грн|доллар|долар|\$)|\$\s*\d+)")
_PROJECT_LINK = re.compile(r"freelancehunt\.[a-z]+/(?:[a-z]{2}/)?project/(?:[^\s/]+/)?(\d+)\.html", re.I)
# Projects whose bid is being posted now: a second click must not post it twice.
_PLACING: set[tuple[int, str]] = set()
_KEEP_PRICE = re.compile(rf"(?i)(?:не\s+(?:меняй|изменяй|пересчитывай|змінюй)\s+{_PRICE}|{_PRICE}\s+не\s+(?:меняй|изменяй|пересчитывай|змінюй))")


def _identity(event):
    message = event.message if isinstance(event, CallbackQuery) else event
    sender = event.from_user
    return bool(message and sender and not sender.is_bot and message.chat.type == "private"
                and message.chat.id == sender.id and ai_allowed(sender.id))


async def _guard(callback, bid_generator=None, *, need_generator=True):
    if not _identity(callback):
        await callback.answer(ACCESS_DENIED, show_alert=True)
        return False
    if need_generator and bid_generator is None:
        await callback.answer("AI выключен: проверьте ANTHROPIC_API_KEY и AI_ENABLED на сервере.", show_alert=True)
        return False
    return True


async def _find_project(store, settings, project_id):
    project = await store.find_project(project_id)
    if project and project.skill_id in {c.skill_id for c in settings.categories}:
        return project
    return await store.find_project(project_id, manual=True)


@router.message(F.text.func(_PROJECT_LINK.search))
async def project_link(message: Message, store: StateStore, source: FreelancehuntSource,
                       ai_store: AIStore, state: FSMContext):
    """A project link from the owner: no screening, straight to the Generate button."""
    if not _identity(message) or ai_store.waiting_revision(message.from_user.id):
        raise SkipHandler
    await state.clear()
    project_id = _PROJECT_LINK.search(message.text).group(1)
    try:
        project = await source.fetch_project(project_id)
    except (httpx.HTTPError, KeyError, ValueError):
        log.exception("failed to fetch linked project %s", project_id)
        project = False
    if not project:
        await message.answer("Не удалось загрузить проект с Freelancehunt." if project is False
                             else "Проект не найден на Freelancehunt.")
        return
    if project.bids_full:
        await message.answer(FULL_NOTICE, parse_mode=None)
        return
    await store.add_manual_project(project)
    placed = await bid_placed(ai_store, source, message.from_user.id, project)
    await message.answer(formatting.format_project_notification(project, bid_placed=placed),
                         reply_markup=keyboards.project_detail_keyboard(project, ai_enabled=True, bid_placed=placed))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_GEN_PREFIX))
async def handle_generate(callback: CallbackQuery, settings: Settings, store: StateStore,
                          bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext):
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    project_id = callback.data[len(keyboards.CALLBACK_GEN_PREFIX):]
    project = await _find_project(store, settings, project_id)
    if project is None:
        await callback.answer("Проект не найден в истории", show_alert=True)
        return
    await callback.answer("Генерирую…")
    try:
        result = await bid_generator.generate_bid(project, operation_id=f"tg:{callback.from_user.id}:{callback.id}")
    except (BidGenerationError, QuotaExceededError) as exc:
        await callback.message.answer(str(exc), parse_mode=None)
        return
    try:
        await callback.message.reply(formatting.format_bid(result["rendered"]), parse_mode="HTML",
                                     reply_markup=bid_keyboard(project.id, result))
    except TelegramAPIError:
        log.warning("could not send cached bid for project %s", project.id)
        # The persisted result will be returned by the next Generate click.


@router.callback_query(F.data.startswith(keyboards.CALLBACK_REGEN_PREFIX))
async def handle_regen(callback: CallbackQuery, settings: Settings, store: StateStore,
                       bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext):
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    project_id, _, version = callback.data[len(keyboards.CALLBACK_REGEN_PREFIX):].partition(":")
    previous = ai_store.bid(callback.from_user.id, project_id, version)
    project = await _find_project(store, settings, project_id)
    if not previous or project is None:
        await callback.answer("Старая ставка. Сначала нажмите «Сгенерировать ставку» у проекта.", show_alert=True)
        return
    revision = ai_store.begin_revision(callback.from_user.id, callback.id, project_id, previous,
                                       callback.message.message_id)
    if revision["status"] != "waiting" or revision["expires"] <= time.time():
        await callback.answer("Эта операция уже завершена или устарела.")
        return
    await callback.answer()
    await callback.message.answer("Напишите корректировки для AI", reply_markup=keyboards.revision_keyboard(revision["id"]))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_CANCEL_AI_PREFIX))
async def cancel_revision(callback: CallbackQuery, ai_store: AIStore):
    if not await _guard(callback, need_generator=False):
        return
    operation_id = callback.data[len(keyboards.CALLBACK_CANCEL_AI_PREFIX):]
    ai_store.cancel_revision(callback.from_user.id, operation_id)
    await callback.answer("Отменено")


@router.callback_query(F.data.startswith(keyboards.CALLBACK_SKIP_PREFIX))
async def skip_revision(callback: CallbackQuery, settings: Settings, store: StateStore,
                        bid_generator: BidGenerator | None, ai_store: AIStore):
    if not await _guard(callback, bid_generator):
        return
    operation_id = callback.data[len(keyboards.CALLBACK_SKIP_PREFIX):]
    previous = ai_store.revision(callback.from_user.id, operation_id)
    if previous and previous["status"] in {"failed", "delivery_failed"}:
        await callback.answer()
        await callback.message.answer(
            "Предыдущая операция прервалась. Корректировки сохранены; повтор запускается только по кнопке.",
            reply_markup=keyboards.retry_ai_keyboard(operation_id))
        return
    revision = ai_store.consume_revision(callback.from_user.id, operation_id, "")
    if not revision:
        await callback.answer("Эта кнопка устарела или операция уже выполняется.")
        return
    await callback.answer("Генерирую новый вариант…")
    await _run_revision(callback.message, settings, store, bid_generator, ai_store, revision)


@router.callback_query(F.data.startswith(keyboards.CALLBACK_RETRY_AI_PREFIX))
async def retry_revision(callback: CallbackQuery, settings: Settings, store: StateStore,
                         bid_generator: BidGenerator | None, ai_store: AIStore):
    if not await _guard(callback, bid_generator):
        return
    previous = ai_store.revision(callback.from_user.id, callback.data[len(keyboards.CALLBACK_RETRY_AI_PREFIX):])
    if not previous or previous["status"] not in {"failed", "delivery_failed"}:
        await callback.answer("Повтор недоступен; откройте ставку заново.")
        return
    await callback.answer("Повторяю…")
    if previous["result"]:
        await _deliver(callback.message, ai_store, previous, json.loads(previous["result"]))
        return
    retry = ai_store.begin_revision(callback.from_user.id, callback.id, previous["project_id"],
                                   previous["previous"], previous["target"])
    retry = ai_store.consume_revision(callback.from_user.id, retry["id"], previous["corrections"] or "")
    if retry:
        await _run_revision(callback.message, settings, store, bid_generator, ai_store, retry)


@router.message(Command("ai_usage"))
async def usage_command(message: Message, settings: Settings, ai_store: AIStore, state: FSMContext):
    await state.clear()
    if not _identity(message):
        await message.answer(ACCESS_DENIED)
        return
    await message.answer(ai_store.report(message.from_user.id, settings.ai_cost_timezone), parse_mode=None)


@router.callback_query(F.data == keyboards.CALLBACK_AI_USAGE)
async def usage_callback(callback: CallbackQuery, settings: Settings, ai_store: AIStore):
    if not await _guard(callback, need_generator=False):
        return
    await callback.answer()
    await callback.message.answer(ai_store.report(callback.from_user.id, settings.ai_cost_timezone), parse_mode=None)


@router.callback_query(F.data.startswith(keyboards.CALLBACK_BID_SENT_PREFIX))
async def bid_sent(callback: CallbackQuery, ai_store: AIStore):
    if not await _guard(callback, need_generator=False):
        return
    project_id = callback.data[len(keyboards.CALLBACK_BID_SENT_PREFIX):]
    if ai_store.mark_bid_sent(callback.from_user.id, project_id):
        await callback.answer("Отмечено. Сообщу, когда заказчик выберет исполнителя.")
    else:
        await callback.answer("Ставка не найдена в журнале", show_alert=True)


def bid_keyboard(project_id: str, result: dict):
    return keyboards.regen_bid_keyboard(project_id, result["version"], needs_case=result.get("needs_case", False),
                                        can_place=not bid_gap(result))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_PLACE_PREFIX))
async def place_bid(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore,
                    bidder: BrowserBidder | None = None, source: FreelancehuntSource | None = None):
    """Post the generated bid on Freelancehunt through the signed-in browser."""
    if not await _guard(callback, need_generator=False):
        return
    user_id = callback.from_user.id
    project_id, _, version = callback.data[len(keyboards.CALLBACK_PLACE_PREFIX):].partition(":")
    result = ai_store.bid(user_id, project_id, version)
    project = await _find_project(store, settings, project_id)
    if not result or project is None:
        await callback.answer("Ставка не найдена. Сгенерируйте её заново у проекта.", show_alert=True)
        return
    if bidder is None:
        await callback.answer("Отправка через браузер выключена на сервере (FH_AUTO_SUBMIT).", show_alert=True)
        return
    if await bid_placed(ai_store, source, user_id, project):
        await callback.answer("Отклик по этому проекту уже сделан.", show_alert=True)
        return
    gap = bid_gap(result)
    if gap:
        await callback.answer(f"Нельзя отправить автоматически: {gap}.", show_alert=True)
        return
    key = (user_id, project_id)
    if key in _PLACING:
        await callback.answer("Отклик уже отправляется…")
        return
    _PLACING.add(key)
    try:
        await callback.answer("Оставляю отклик…")
        try:
            await bidder.submit(order_from_bid(project.url, result))
        except BidSubmitError as exc:
            hint = " Войдите в Freelancehunt заново через экран браузера на VPS." if exc.reason == "session" else ""
            await callback.message.reply(f"⚠️ Отклик не отправлен: {exc}{hint}", parse_mode=None)
            return
        ai_store.mark_bid_sent(user_id, project_id)
    finally:
        _PLACING.discard(key)
    try:
        await callback.message.edit_text(formatting.BID_PLACED + "\n\n" + formatting.format_bid(result["rendered"]),
                                         parse_mode="HTML", reply_markup=keyboards.hide_keyboard())
    except TelegramAPIError:
        await callback.message.answer(formatting.BID_PLACED, parse_mode="HTML")


@router.callback_query(F.data.startswith(keyboards.CALLBACK_GEN_PLACE_PREFIX))
async def generate_and_place(callback: CallbackQuery, settings: Settings, store: StateStore,
                             bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext,
                             bidder: BrowserBidder | None = None, source: FreelancehuntSource | None = None):
    """Generate a bid and post it right away, unless it has gaps to fill by hand."""
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    user_id = callback.from_user.id
    project = await _find_project(store, settings, callback.data[len(keyboards.CALLBACK_GEN_PLACE_PREFIX):])
    if project is None:
        await callback.answer("Проект не найден в истории", show_alert=True)
        return
    if bidder is None:
        await callback.answer("Отправка через браузер выключена на сервере (FH_AUTO_SUBMIT).", show_alert=True)
        return
    if await bid_placed(ai_store, source, user_id, project):
        await callback.answer("Отклик по этому проекту уже сделан.", show_alert=True)
        return
    key = (user_id, project.id)
    if key in _PLACING:
        await callback.answer("Отклик уже отправляется…")
        return
    _PLACING.add(key)
    try:
        await callback.answer("Генерирую и оставляю отклик…")
        try:
            result = await bid_generator.generate_bid(project, operation_id=f"tg:{user_id}:{callback.id}")
        except (BidGenerationError, QuotaExceededError) as exc:
            await callback.message.reply(str(exc), parse_mode=None)
            return
        note = ""
        gap = bid_gap(result)
        if gap:
            note = f"⚠️ Не отправил автоматически: {gap}."
        else:
            try:
                await bidder.submit(order_from_bid(project.url, result))
            except BidSubmitError as exc:
                note = f"⚠️ Отклик не отправлен: {exc}"
                if exc.reason == "session":
                    note += " Войдите в Freelancehunt заново через экран браузера на VPS."
            else:
                ai_store.mark_bid_sent(user_id, project.id)
    finally:
        _PLACING.discard(key)
    if note:
        await callback.message.reply(html.escape(note) + "\n\n" + formatting.format_bid(result["rendered"]),
                                     parse_mode="HTML", reply_markup=bid_keyboard(project.id, result))
        return
    await callback.message.reply(formatting.BID_PLACED + "\n\n" + formatting.format_bid(result["rendered"]),
                                 parse_mode="HTML", reply_markup=keyboards.hide_keyboard())
    card = callback.message.html_text or ""
    if formatting.BID_NOT_PLACED in card:
        try:
            await callback.message.edit_text(
                card.replace(formatting.BID_NOT_PLACED, formatting.BID_PLACED), parse_mode="HTML",
                reply_markup=keyboards.project_detail_keyboard(project, ai_enabled=True, bid_placed=True))
        except TelegramAPIError:
            log.warning("could not mark project card %s as placed", project.id)


TODO_LIMIT = 60
TODO_LABEL = "🎯 Не сделан отклик"


@router.callback_query(F.data.startswith(keyboards.CALLBACK_TODO_PREFIX))
async def todo_list(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore,
                    source: FreelancehuntSource | None = None, screener=None):
    """Matching ("core") projects from the history that have no bid yet."""
    if not await _guard(callback, need_generator=False):
        return
    if screener is None:
        await callback.answer("AI-проверка выключена: список подходящих проектов недоступен.", show_alert=True)
        return
    try:
        page = max(0, int(callback.data[len(keyboards.CALLBACK_TODO_PREFIX):] or 0))
    except ValueError:
        page = 0
    await callback.answer("Проверяю проекты…")
    todo = await _todo_projects(callback.from_user.id, settings, store, ai_store, source, screener)
    text, markup = projects_page_view(todo, page, settings, label=TODO_LABEL,
                                      nav_prefix=keyboards.CALLBACK_TODO_PREFIX)
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            await callback.message.answer(text, reply_markup=markup)


async def _todo_projects(user_id, settings, store, ai_store, source, screener) -> list[Project]:
    allowed = {category.skill_id for category in settings.categories}
    passed = await store.passed_ids()
    candidates = [p for p in await store.recent_projects()
                  if p.skill_id in allowed and p.id in passed and not p.bids_full][:TODO_LIMIT]
    # The screen result is cached per project and prompt, so only new ones cost a request.
    slots = asyncio.Semaphore(5)

    async def screen(project):
        async with slots:
            return await screener.screen(project)
    verdicts = await asyncio.gather(*(screen(p) for p in candidates), return_exceptions=True)
    core = [p for p, v in zip(candidates, verdicts) if getattr(v, "tier", "") == "core"]
    # Oldest first: one read of the account's bids then covers the newer ones.
    open_ = []
    for project in sorted(core, key=lambda p: p.published_ts):
        if not await bid_placed(ai_store, source, user_id, project):
            open_.append(project)
    return sorted(open_, key=lambda p: p.published_ts, reverse=True)


@router.message(Command("bid_stats"))
async def bid_stats_command(message: Message, ai_store: AIStore, state: FSMContext):
    await state.clear()
    if not _identity(message):
        await message.answer(ACCESS_DENIED)
        return
    await message.answer(ai_store.bid_stats(message.from_user.id), parse_mode=None)


@router.message()
async def correction_message(message: Message, settings: Settings, store: StateStore,
                             bid_generator: BidGenerator | None, ai_store: AIStore):
    if not _identity(message):
        return
    pending = ai_store.waiting_revision(message.from_user.id)
    if not pending:
        return
    if pending["expires"] <= time.time():
        ai_store.cancel_revision(message.from_user.id, pending["id"])
        await message.answer("Время ожидания истекло. Нажмите «Новый вариант» снова.")
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        ai_store.cancel_waiting(message.from_user.id)
        return
    if not text or len(text) > _MAX_CORRECTIONS:
        await message.answer("Отправьте корректировки обычным непустым текстом, до 2000 символов, или нажмите «Пропустить».")
        return
    if _REPRICE.search(_KEEP_PRICE.sub("", text)):
        await message.answer("Эта операция меняет только текст. Цена, часы, курс и сроки остаются прежними. Напишите пожелания к тексту или отмените операцию.")
        return
    if bid_generator is None:
        ai_store.cancel_waiting(message.from_user.id)
        await message.answer("AI выключен. После настройки ключа нажмите «Новый вариант» снова.")
        return
    revision = ai_store.consume_revision(message.from_user.id, pending["id"], text, event=f"message:{message.message_id}")
    if revision:
        await _run_revision(message, settings, store, bid_generator, ai_store, revision)


async def _run_revision(message, settings, store, generator, ai_store, revision):
    try:
        project = await _find_project(store, settings, revision["project_id"])
        if project is None:
            raise BidGenerationError("Проект не найден в вашей истории.")
        result = await generator.generate_bid(project, operation_id=revision["id"],
                    previous=revision["previous"], corrections=revision["corrections"] or "")
    except (BidGenerationError, QuotaExceededError) as exc:
        ai_store.finish_revision(revision["id"], "failed")
        await message.answer(str(exc), parse_mode=None, reply_markup=keyboards.retry_ai_keyboard(revision["id"]))
        return
    await _deliver(message, ai_store, revision, result)


async def _deliver(message, ai_store, revision, result):
    saved = json.dumps(result, ensure_ascii=False)
    # Persist before any Telegram side effect. A delivery retry costs no tokens.
    ai_store.finish_revision(revision["id"], "success", saved)
    try:
        await message.bot.edit_message_text(chat_id=revision["user_id"], message_id=revision["target"],
            text=formatting.format_bid(result["rendered"]), parse_mode="HTML",
            reply_markup=bid_keyboard(revision["project_id"], result))
    except TelegramAPIError as exc:
        if isinstance(exc, TelegramBadRequest) and "message is not modified" in str(exc):
            return
        ai_store.finish_revision(revision["id"], "delivery_failed", saved)
        await message.answer("Новый вариант сохранён, но сообщение не обновилось. Повторная отправка не вызывает AI.",
                             reply_markup=keyboards.retry_ai_keyboard(revision["id"]))
