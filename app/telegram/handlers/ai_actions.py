"""Owner-only bids. A project lives in one message that goes through every
state: new, being prepared, draft, sent. Pending corrections and operation IDs
survive restart."""
import asyncio
import json
import logging
import re
import time
import uuid
from decimal import Decimal, InvalidOperation

import httpx
from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app import autopilot
from app.projects.age import can_bid
from app.ai import BidGenerator, BidGenerationError
from app.ai.policy import ai_allowed
from app.ai.store import AIStore
from app.browser import BidSubmitError, BrowserBidder, bid_gap, order_from_bid
from app.config import Settings
from app.llm import QuotaExceededError
from app.source import FreelancehuntSource
from app.storage import StateStore
from app.projects import Project
from .. import bid_queue, formatting, keyboards, views
from ..bid_status import FULL_NOTICE, bid_placed
from . import common
from .callbacks import _edit_menu_from_state, _remember_menu_message
from .common import OWNER_ONLY, PLACING, render

router = Router(name="ai_actions")
log = logging.getLogger(__name__)
_MAX_CORRECTIONS = 2000
# Requests to edit money/time cannot be fulfilled by a prose-only operation.
_CHANGE = r"(?:пересч[иі]т|переоцен|зменш|збільш|измени|изменить|меняй|сниз|повыс|увелич|уменьш|поменя|зміни|оцени|оціни|постав|сделай|зроби|recalculate|change|reduce|increase|set)"
_PRICE = r"\b(?:цен[ауые]|ценник\w*|стоимост\w*|бюджет\w*|час(?:а|ов|ы)?|срок\w*|цін[ауиі]|вартіст\w*|годин\w*|термін\w*|price|cost|hours?|deadline)\b"
_REPRICE = re.compile(rf"(?is){_CHANGE}.{{0,60}}{_PRICE}|{_PRICE}.{{0,60}}{_CHANGE}|(?:дешевле|дороже|cheaper|more expensive)|{_CHANGE}.{{0,40}}(?:\d+\s*(?:USD|UAH|грн|доллар|долар|\$)|\$\s*\d+)")
_PROJECT_LINK = re.compile(r"freelancehunt\.[a-z]+/(?:[a-z]{2}/)?project/(?:[^\s/]+/)?(\d+)\.html", re.I)
_KEEP_PRICE = re.compile(rf"(?i)(?:не\s+(?:меняй|изменяй|пересчитывай|змінюй)\s+{_PRICE}|{_PRICE}\s+не\s+(?:меняй|изменяй|пересчитывай|змінюй))")
# Kept for callers that used the old name of the shared guard.
_PLACING = PLACING
# revision id -> the "what to fix?" message, removed once the revision is over.
_PROMPTS: dict[str, int] = {}

_AI_OFF = "ИИ отключён на сервере: проверь ключ доступа в настройках сервера."
_NO_BROWSER = "Отправка откликов на сервере не включена. Скопируй текст и отправь на бирже."
_NOT_FOUND = "Проекта уже нет в истории. Пришли ссылку на него, и я открою."
_STALE = "Этот вариант устарел. Нажми «Черновик» у проекта ещё раз."
_ALREADY = "На этот проект ты уже откликнулся."
_BUSY = "Уже отправляю, подожди немного."


def _identity(event):
    message = event.message if isinstance(event, CallbackQuery) else event
    sender = event.from_user
    return bool(message and sender and not sender.is_bot and message.chat.type == "private"
                and message.chat.id == sender.id and ai_allowed(sender.id))


async def _guard(callback, bid_generator=None, *, need_generator=True):
    if not _identity(callback):
        await callback.answer(OWNER_ONLY, show_alert=True)
        return False
    if need_generator and bid_generator is None:
        await callback.answer(_AI_OFF, show_alert=True)
        return False
    return True


async def _find_project(store, settings, project_id):
    project = await store.find_project(project_id)
    if project and project.skill_id in {c.skill_id for c in settings.categories}:
        return project
    return await store.find_project(project_id, manual=True)


def _draft(project: Project | None, project_id: str, result: dict, bidder, **kwargs) -> views.View:
    """The draft's view; without the project (it left the history) only the bid is shown."""
    if project is not None:
        return views.draft_view(project, result, can_submit=bidder is not None, **kwargs)
    return (formatting.format_bid(result["rendered"]),
            keyboards.draft_keyboard(project_id, result["version"], can_place=False,
                                     retry_operation=kwargs.get("retry_operation", "")))


async def _drop_prompt(bot, user_id: int, revision_id: str) -> None:
    message_id = _PROMPTS.pop(revision_id, None)
    if message_id is not None:
        try:
            await bot.delete_message(chat_id=user_id, message_id=message_id)
        except TelegramAPIError:
            pass


@router.message(F.text.func(_PROJECT_LINK.search))
async def project_link(message: Message, store: StateStore, source: FreelancehuntSource,
                       ai_store: AIStore, state: FSMContext, bidder: BrowserBidder | None = None):
    """A project link from the owner: no screening, straight to the bid buttons."""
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
        await message.answer(formatting.LINK_LOAD_FAILED if project is False else formatting.LINK_NOT_FOUND,
                             reply_markup=keyboards.hide_keyboard())
        return
    if project.bids_full:
        await message.answer(FULL_NOTICE, parse_mode=None, reply_markup=keyboards.hide_keyboard())
        return
    await store.add_manual_project(project)
    placed = await bid_placed(ai_store, source, message.from_user.id, project)
    text, markup = views.linked_project_view(project, placed=placed, can_submit=bidder is not None)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def _target(callback: CallbackQuery, project: Project, origin: str | None, status: str) -> int | None:
    """The message the bid will live in, already showing "preparing". From a
    card inside the panel the project moves to its own message; a notification
    or a linked project is redrawn in place."""
    view = views.busy_view(project, status)
    if origin is None:
        await common.edit(callback, *view)
        return callback.message.message_id
    try:
        sent = await callback.message.answer(view[0], reply_markup=view[1], disable_web_page_preview=True)
    except TelegramAPIError:
        log.exception("could not open a message for project %s", project.id)
        return callback.message.message_id
    await common.edit(callback, *views.project_card_view(project, origin, owner=True,
                                                         status=formatting.STATUS_BELOW))
    return sent.message_id


def _split(data: str) -> tuple[str, str | None]:
    """`gen:<id>` from a project's own message, `cgen:<id>:<source>` from a card."""
    _, _, body = data.partition(":")
    project_id, _, origin = body.partition(":")
    return project_id, (origin or keyboards.source_all(0)) if data.startswith("c") else None


async def _submit(bot, bidder, store: StateStore, settings: Settings, ai_store: AIStore, user_id: int,
                  target: int | None, project: Project, result: dict) -> None:
    """Post a complete bid through the browser and show the outcome in the message.
    The check, a cap or a browser failure puts it in the queue, tried again on its own."""
    pilot = await autopilot.load(store, settings, bidder)
    try:
        order = order_from_bid(project.url, result, published_ts=project.published_ts)
        bid_queue.leave_to_owner(pilot)
        await bidder.submit(order, daily_limit=pilot.daily_limit, manual=True)
    except BidSubmitError as exc:
        if exc.reason in bid_queue.REASONS:
            item = await bid_queue.enqueue(store, project.id, str(result.get("version", "")), target, exc,
                                           manual=True, project=project)
            if exc.reason == "session":
                await store.update_prefs(autopilot_blocked="session")
            await render(bot, user_id, target, views.draft_view(
                project, result, can_submit=True, note=formatting.queued_note(item, bid_queue.RETRY_MINUTES)))
            return
        await render(bot, user_id, target, views.send_failed_view(project, result, formatting.submit_error(exc)))
        return
    ai_store.mark_bid_sent(user_id, project.id)
    common.bid_sent_now(user_id)
    await bid_queue.remove(store, project.id)
    if pilot.blocked:
        # A bid went through, so the sign-in works again.
        await store.update_prefs(autopilot_blocked=None)
    await render(bot, user_id, target, views.sent_view(project, result, settings.ai_cost_timezone))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_GEN_PREFIX))
@router.callback_query(F.data.startswith(keyboards.CALLBACK_CARD_GEN_PREFIX))
async def handle_generate(callback: CallbackQuery, settings: Settings, store: StateStore,
                          bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext,
                          bidder: BrowserBidder | None = None):
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    project_id, origin = _split(callback.data)
    project = await _find_project(store, settings, project_id)
    if project is None:
        await callback.answer(_NOT_FOUND, show_alert=True)
        return
    await callback.answer("Готовлю отклик…")
    user_id = callback.from_user.id
    target = await _target(callback, project, origin, formatting.STATUS_PREPARING)
    try:
        result = await bid_generator.generate_bid(project, operation_id=f"tg:{user_id}:{callback.id}")
    except (BidGenerationError, QuotaExceededError) as exc:
        await render(callback.bot, user_id, target, views.prepare_failed_view(project, str(exc)))
        return
    # The result is saved: if this message fails, the next press shows it without the AI.
    await render(callback.bot, user_id, target, _draft(project, project.id, result, bidder))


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
        await callback.answer(_STALE, show_alert=True)
        return
    revision = ai_store.begin_revision(callback.from_user.id, callback.id, project_id, previous,
                                       callback.message.message_id)
    if revision["status"] != "waiting" or revision["expires"] <= time.time():
        await callback.answer("Эта кнопка уже не работает. Нажми «Переписать» ещё раз.")
        return
    await callback.answer()
    prompt = await callback.message.reply(formatting.REVISION_PROMPT,
                                          reply_markup=keyboards.revision_keyboard(revision["id"]))
    _PROMPTS[revision["id"]] = prompt.message_id


@router.callback_query(F.data.startswith(keyboards.CALLBACK_CANCEL_AI_PREFIX))
async def cancel_revision(callback: CallbackQuery, ai_store: AIStore):
    if not await _guard(callback, need_generator=False):
        return
    operation_id = callback.data[len(keyboards.CALLBACK_CANCEL_AI_PREFIX):]
    ai_store.cancel_revision(callback.from_user.id, operation_id)
    _PROMPTS.pop(operation_id, None)
    await common.delete(callback.message)
    await callback.answer("Отменил")


@router.callback_query(F.data.startswith(keyboards.CALLBACK_SKIP_PREFIX))
async def skip_revision(callback: CallbackQuery, settings: Settings, store: StateStore,
                        bid_generator: BidGenerator | None, ai_store: AIStore,
                        bidder: BrowserBidder | None = None):
    if not await _guard(callback, bid_generator):
        return
    operation_id = callback.data[len(keyboards.CALLBACK_SKIP_PREFIX):]
    previous = ai_store.revision(callback.from_user.id, operation_id)
    if previous and previous["status"] in {"failed", "delivery_failed"}:
        await callback.answer()
        await callback.message.answer(formatting.RETRY_INTERRUPTED,
                                      reply_markup=keyboards.retry_ai_keyboard(operation_id))
        return
    revision = ai_store.consume_revision(callback.from_user.id, operation_id, "")
    if not revision:
        await callback.answer("Эта кнопка уже не работает. Нажми «Переписать» ещё раз.")
        return
    await callback.answer("Пишу другой вариант…")
    _PROMPTS.pop(operation_id, None)
    await common.delete(callback.message)
    await _run_revision(callback.bot, settings, store, bid_generator, ai_store, revision, bidder)


@router.callback_query(F.data.startswith(keyboards.CALLBACK_RETRY_AI_PREFIX))
async def retry_revision(callback: CallbackQuery, settings: Settings, store: StateStore,
                         bid_generator: BidGenerator | None, ai_store: AIStore,
                         bidder: BrowserBidder | None = None):
    if not await _guard(callback, bid_generator):
        return
    previous = ai_store.revision(callback.from_user.id, callback.data[len(keyboards.CALLBACK_RETRY_AI_PREFIX):])
    if not previous or previous["status"] not in {"failed", "delivery_failed"}:
        await callback.answer("Повторить не получится. Нажми «Черновик» у проекта.")
        return
    await callback.answer("Повторяю…")
    if previous["result"]:
        project = await _find_project(store, settings, previous["project_id"])
        await _deliver(callback.bot, ai_store, previous, json.loads(previous["result"]), project, bidder)
        return
    retry = ai_store.begin_revision(callback.from_user.id, callback.id, previous["project_id"],
                                   previous["previous"], previous["target"])
    retry = ai_store.consume_revision(callback.from_user.id, retry["id"], previous["corrections"] or "")
    if retry:
        await _run_revision(callback.bot, settings, store, bid_generator, ai_store, retry, bidder)


# --- The bids section: what waits for a bid, statistics, AI costs ---


def _bids_view(settings: Settings, pilot: autopilot.Autopilot, bidder, user_id: int) -> views.View:
    todo = common.todo_count(user_id)
    return (formatting.format_bids(sent_today=common.sent_today(bidder), limit=pilot.daily_limit, todo=todo),
            keyboards.bids_keyboard(todo))


def _stats_view(ai_store: AIStore, user_id: int) -> views.View:
    return (formatting.format_report(formatting.STATS_TITLE, ai_store.bid_stats(user_id)),
            keyboards.report_keyboard(keyboards.CALLBACK_BIDS_STATS))


class BalanceFlow(StatesGroup):
    awaiting = State()


async def _costs_view(ai_store: AIStore, settings: Settings, store: StateStore, user_id: int,
                      notice: str = "") -> views.View:
    tz = settings.ai_cost_timezone
    balance = common.balance_info(await store.prefs(), ai_store)
    return formatting.format_costs(ai_store.report(user_id, tz), balance, tz, notice), keyboards.costs_keyboard()


async def _balance_view(ai_store: AIStore, settings: Settings, store: StateStore, error: str = "") -> views.View:
    balance = common.balance_info(await store.prefs(), ai_store)
    return (formatting.format_balance_input(balance, settings.ai_cost_timezone, error),
            keyboards.balance_keyboard(filled=bool(balance) and balance["left"] is not None))


def _money(raw: str) -> Decimal | None:
    """"$12,50" -> 12.50; None when it is not a sane amount of dollars."""
    try:
        value = Decimal(raw.replace("$", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None
    return value.quantize(Decimal("0.01")) if value.is_finite() and 0 <= value <= 100_000 else None


@router.callback_query(F.data.regexp(r"^bids(:|$)"))
async def bids_section(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore,
                       state: FSMContext, bidder: BrowserBidder | None = None):
    if not await _guard(callback, need_generator=False):
        return
    await state.clear()
    user_id = callback.from_user.id
    if callback.data == keyboards.CALLBACK_BIDS_STATS:
        view = _stats_view(ai_store, user_id)
    elif callback.data == keyboards.CALLBACK_BIDS_COSTS:
        view = await _costs_view(ai_store, settings, store, user_id)
    elif callback.data == keyboards.CALLBACK_BIDS_BALANCE:
        await state.set_state(BalanceFlow.awaiting)
        await _remember_menu_message(callback, state)
        view = await _balance_view(ai_store, settings, store)
    elif callback.data == keyboards.CALLBACK_BIDS_BALANCE + ":clear":
        await store.update_prefs(api_balance=None, api_balance_at=None)
        view = await _costs_view(ai_store, settings, store, user_id, "Сбросил.")
    else:
        view = _bids_view(settings, await autopilot.load(store, settings, bidder), bidder, user_id)
    await common.edit(callback, *view)
    await callback.answer()


@router.message(Command("ai_usage"))
async def usage_command(message: Message, settings: Settings, store: StateStore, ai_store: AIStore,
                        state: FSMContext):
    await state.clear()
    if not _identity(message):
        await message.answer(OWNER_ONLY)
        return
    await common.send_panel(message, store, await _costs_view(ai_store, settings, store, message.from_user.id))


@router.message(BalanceFlow.awaiting)
async def balance_message(message: Message, settings: Settings, store: StateStore, ai_store: AIStore,
                          state: FSMContext):
    """The owner's answer to "what is the balance in the console?"."""
    if not _identity(message):
        await state.clear()
        return
    value = _money((message.text or "").strip())
    await common.delete(message)
    if value is None:
        await _edit_menu_from_state(message, state,
                                    *await _balance_view(ai_store, settings, store, formatting.BALANCE_BAD))
        return
    await store.update_prefs(api_balance=str(value), api_balance_at=time.time())
    view = await _costs_view(ai_store, settings, store, message.from_user.id, "Сохранил.")
    await _edit_menu_from_state(message, state, *view)
    await state.clear()


@router.message(Command("bid_stats"))
async def bid_stats_command(message: Message, store: StateStore, ai_store: AIStore, state: FSMContext):
    await state.clear()
    if not _identity(message):
        await message.answer(OWNER_ONLY)
        return
    await common.send_panel(message, store, _stats_view(ai_store, message.from_user.id))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_BID_SENT_PREFIX))
async def bid_sent(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore):
    """The owner posted the bid on the site by hand."""
    if not await _guard(callback, need_generator=False):
        return
    project_id = callback.data[len(keyboards.CALLBACK_BID_SENT_PREFIX):]
    if not ai_store.mark_bid_sent(callback.from_user.id, project_id):
        await callback.answer("Не нашёл этот отклик. Подготовь его заново.", show_alert=True)
        return
    common.bid_sent_now(callback.from_user.id)
    await callback.answer("Отметил. Сообщу, когда заказчик выберет исполнителя.")
    project = await _find_project(store, settings, project_id)
    status = formatting.status_marked(settings.ai_cost_timezone)
    block = formatting.bid_block_from(callback.message.html_text or "")
    if project is not None:
        text = formatting.format_project_message(project, status=status, bid_html=block or "")
    else:
        text = "\n\n".join(part for part in (status, block) if part)
    await common.edit(callback, text, keyboards.hide_keyboard())


def bid_keyboard(project_id: str, result: dict, *, can_submit: bool = True, url: str = ""):
    return keyboards.draft_keyboard(project_id, result["version"], url=url,
                                    can_place=can_submit and not bid_gap(result))


@router.callback_query(F.data.startswith(keyboards.CALLBACK_PLACE_PREFIX))
async def place_bid(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore,
                    bidder: BrowserBidder | None = None, source: FreelancehuntSource | None = None):
    """Post the prepared bid on Freelancehunt through the signed-in browser."""
    if not await _guard(callback, need_generator=False):
        return
    user_id = callback.from_user.id
    project_id, _, version = callback.data[len(keyboards.CALLBACK_PLACE_PREFIX):].partition(":")
    result = ai_store.bid(user_id, project_id, version)
    project = await _find_project(store, settings, project_id)
    if not result or project is None:
        await callback.answer(_STALE, show_alert=True)
        return
    if bidder is None:
        await callback.answer(_NO_BROWSER, show_alert=True)
        return
    if await bid_placed(ai_store, source, user_id, project):
        await callback.answer(_ALREADY, show_alert=True)
        return
    gap = bid_gap(result)
    if gap:
        await callback.answer(f"Сам отправить не могу: {gap}. Допиши текст и отправь на бирже.", show_alert=True)
        return
    key = (user_id, project_id)
    if key in PLACING:
        await callback.answer(_BUSY)
        return
    PLACING.add(key)
    try:
        await callback.answer("Отправляю отклик…")
        target = callback.message.message_id
        await render(callback.bot, user_id, target, views.busy_view(project, formatting.STATUS_SENDING, result),
                     fallback=False)
        await _submit(callback.bot, bidder, store, settings, ai_store, user_id, target, project, result)
    finally:
        PLACING.discard(key)


@router.callback_query(F.data.startswith(keyboards.CALLBACK_GEN_PLACE_PREFIX))
@router.callback_query(F.data.startswith(keyboards.CALLBACK_CARD_GEN_PLACE_PREFIX))
async def generate_and_place(callback: CallbackQuery, settings: Settings, store: StateStore,
                             bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext,
                             bidder: BrowserBidder | None = None, source: FreelancehuntSource | None = None):
    """Prepare a bid and post it right away, unless it has gaps to fill by hand."""
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    user_id = callback.from_user.id
    project_id, origin = _split(callback.data)
    project = await _find_project(store, settings, project_id)
    if project is None:
        await callback.answer(_NOT_FOUND, show_alert=True)
        return
    if bidder is None:
        await callback.answer(_NO_BROWSER, show_alert=True)
        return
    if await bid_placed(ai_store, source, user_id, project):
        await callback.answer(_ALREADY, show_alert=True)
        return
    key = (user_id, project.id)
    if key in PLACING:
        await callback.answer(_BUSY)
        return
    PLACING.add(key)
    try:
        await callback.answer("Готовлю и отправляю…")
        target = await _target(callback, project, origin, formatting.STATUS_PREPARING_AUTO)
        try:
            result = await bid_generator.generate_bid(project, operation_id=f"tg:{user_id}:{callback.id}")
        except (BidGenerationError, QuotaExceededError) as exc:
            await render(callback.bot, user_id, target, views.prepare_failed_view(project, str(exc)))
            return
        if bid_gap(result):
            await render(callback.bot, user_id, target, _draft(project, project.id, result, bidder))
            return
        await _submit(callback.bot, bidder, store, settings, ai_store, user_id, target, project, result)
    finally:
        PLACING.discard(key)


TODO_LIMIT = 60
TODO_LABEL = "🎯 Без отклика"

# --- One button: bid on every matching project that has no bid yet ---

# user -> the pass that is running now ({"stop": bool, "task": Task}).
_BULK: dict[int, dict] = {}
# user -> the projects the confirmation screen counted, so "go" sends exactly those.
_BULK_PLAN: dict[int, list[Project]] = {}
_BULK_AI_FAILS = 3  # AI failures in a row that end the pass
_NO_FILTER = "Фильтр ИИ выключен, поэтому списка подходящих проектов нет."


@router.callback_query(F.data.regexp(r"^bulk(:|$)"))
async def bulk_bids(callback: CallbackQuery, settings: Settings, store: StateStore,
                    bid_generator: BidGenerator | None, ai_store: AIStore, state: FSMContext,
                    bidder: BrowserBidder | None = None, source: FreelancehuntSource | None = None,
                    screener=None):
    if not await _guard(callback, bid_generator):
        return
    await state.clear()
    user_id = callback.from_user.id
    action = callback.data.partition(":")[2]
    run = _BULK.get(user_id)
    if action == "stop":
        if run:
            run["stop"] = True
        await callback.answer("Остановлюсь после текущего отклика." if run else "Уже остановлено.")
        return
    if run:
        await callback.answer(_BUSY, show_alert=True)
        return
    if bidder is None or screener is None:
        await callback.answer(_NO_BROWSER if bidder is None else _NO_FILTER, show_alert=True)
        return
    projects = _BULK_PLAN.pop(user_id, None) if action == "go" else None
    if projects is None:
        await callback.answer("Проверяю проекты…")
        projects = await _todo_projects(user_id, settings, store, ai_store, source, screener)
        common.remember_todo(user_id, len(projects))
        if not projects:
            await common.edit(callback, *views.projects_page_view(
                [], 0, settings, label=TODO_LABEL, nav_prefix=keyboards.CALLBACK_TODO_PREFIX))
            return
    else:
        await callback.answer("Начинаю…")
    if action != "go":
        _BULK_PLAN[user_id] = projects
        pilot = await autopilot.load(store, settings, bidder)
        sent_today = common.sent_today(bidder)
        await common.edit(
            callback, formatting.format_bulk_confirm(len(projects), sent_today, pilot.daily_limit,
                                                     owner_sends=pilot.owner_sends),
            keyboards.bulk_confirm_keyboard(len(projects),
                                            can_go=sent_today is None or sent_today < pilot.daily_limit))
        return
    run = _BULK[user_id] = {"stop": False}
    run["task"] = asyncio.create_task(_bulk_run(
        callback.bot, user_id, callback.message.message_id, projects, run,
        settings=settings, store=store, generator=bid_generator, ai_store=ai_store, bidder=bidder, source=source))


async def _bulk_run(bot, user_id: int, message_id: int, projects: list[Project], run: dict, *,
                    settings: Settings, store: StateStore, generator: BidGenerator, ai_store: AIStore,
                    bidder: BrowserBidder, source) -> None:
    """Prepare and post the bids one by one. A bid that is not complete is never
    posted: it is listed in the summary for the owner."""
    sent, skipped, ai_fails, stopped = 0, 0, 0, ""
    needs: list[tuple[Project, str]] = []
    failed: list[tuple[Project, str]] = []
    queued: list[tuple[Project, str]] = []
    run_id = uuid.uuid4().hex[:8]
    progress = keyboards.bulk_progress_keyboard()
    try:
        for number, project in enumerate(projects, start=1):
            if run["stop"]:
                stopped = "ты нажал «Остановить»."
                break
            await render(bot, user_id, message_id,
                         (formatting.format_bulk_progress(number, len(projects), sent, project.title), progress),
                         fallback=False)
            key = (user_id, project.id)
            if not can_bid(project.published_ts) or key in PLACING or await bid_placed(ai_store, source, user_id, project):
                skipped += 1
                continue
            PLACING.add(key)
            try:
                try:
                    result = await generator.generate_bid(project, operation_id=f"bulk:{run_id}:{project.id}")
                except (BidGenerationError, QuotaExceededError) as exc:
                    failed.append((project, str(exc)))
                    ai_fails += 1
                    if ai_fails >= _BULK_AI_FAILS:
                        stopped = "ИИ не ответил несколько раз подряд."
                        break
                    continue
                ai_fails = 0
                gap = bid_gap(result)
                if gap:
                    needs.append((project, gap))
                    continue
                pilot = await autopilot.load(store, settings, bidder)
                try:
                    bid_queue.leave_to_owner(pilot)
                    await bidder.submit(order_from_bid(project.url, result, published_ts=project.published_ts), daily_limit=pilot.daily_limit,
                                        manual=True)
                except BidSubmitError as exc:
                    if exc.reason in bid_queue.REASONS:
                        item = await bid_queue.enqueue(store, project.id, str(result.get("version", "")), None,
                                                       exc, manual=True, project=project)
                        queued.append((project, formatting.QUEUE_WHY[item["why"]]))
                        if exc.reason == "session":
                            await store.update_prefs(autopilot_blocked="session")
                    else:
                        failed.append((project, formatting.submit_error(exc)))
                    if exc.reason in {"limit", "site_limit", "session"}:
                        stopped = formatting.bulk_stop_reason(exc)
                        break
                    continue
                ai_store.mark_bid_sent(user_id, project.id)
                common.bid_sent_now(user_id)
                sent += 1
                if pilot.blocked:
                    await store.update_prefs(autopilot_blocked=None)
            finally:
                PLACING.discard(key)
    except Exception:
        log.exception("the bulk bid pass failed")
        stopped = "внутренняя ошибка, попробуй ещё раз."
    finally:
        _BULK.pop(user_id, None)
    left = len(projects) - sent - skipped - len(needs) - len(failed) - len(queued)
    view = (formatting.format_bulk_summary(sent=sent, needs=needs, failed=failed, skipped=skipped,
                                           stopped=stopped, left=left if stopped else 0, queued=queued),
            keyboards.bulk_summary_keyboard(queued=bool(queued)))
    # A new message, so the result arrives with a sound; the progress one goes away.
    try:
        summary = await bot.send_message(chat_id=user_id, text=view[0], reply_markup=view[1],
                                         parse_mode="HTML", disable_web_page_preview=True)
    except TelegramAPIError:
        log.exception("could not send the bulk bid summary")
        await render(bot, user_id, message_id, view, fallback=False)
        return
    await store.update_prefs(panel_id=summary.message_id)
    try:
        await bot.delete_message(chat_id=user_id, message_id=message_id)
    except TelegramAPIError:
        pass


async def _todo_view(user_id: int, page: int, settings: Settings, store: StateStore, ai_store: AIStore,
                     source, screener) -> views.View:
    todo = await _todo_projects(user_id, settings, store, ai_store, source, screener)
    common.remember_todo(user_id, len(todo))
    return views.projects_page_view(todo, page, settings, label=TODO_LABEL,
                                    nav_prefix=keyboards.CALLBACK_TODO_PREFIX)


@router.callback_query(F.data.startswith(keyboards.CALLBACK_TODO_PREFIX))
async def todo_list(callback: CallbackQuery, settings: Settings, store: StateStore, ai_store: AIStore,
                    source: FreelancehuntSource | None = None, screener=None):
    """Matching ("core") projects from the history that have no bid yet."""
    if not await _guard(callback, need_generator=False):
        return
    if screener is None:
        await callback.answer("Фильтр ИИ выключен, поэтому списка подходящих проектов нет.", show_alert=True)
        return
    try:
        page = max(0, int(callback.data[len(keyboards.CALLBACK_TODO_PREFIX):] or 0))
    except ValueError:
        page = 0
    await callback.answer("Проверяю проекты…")
    view = await _todo_view(callback.from_user.id, page, settings, store, ai_store, source, screener)
    if not await common.edit(callback, *view):
        await callback.message.answer(view[0], reply_markup=view[1], disable_web_page_preview=True)


@router.message(Command("todo"))
async def todo_command(message: Message, settings: Settings, store: StateStore, ai_store: AIStore,
                       state: FSMContext, source: FreelancehuntSource | None = None, screener=None):
    await state.clear()
    if not _identity(message):
        await message.answer(OWNER_ONLY)
        return
    if screener is None:
        await message.answer("Фильтр ИИ выключен, поэтому списка подходящих проектов нет.",
                             reply_markup=keyboards.hide_keyboard())
        return
    view = await _todo_view(message.from_user.id, 0, settings, store, ai_store, source, screener)
    await common.send_panel(message, store, view)


async def _todo_projects(user_id, settings, store, ai_store, source, screener) -> list[Project]:
    allowed = {category.skill_id for category in settings.categories}
    passed = await store.passed_ids()
    candidates = [p for p in await store.recent_projects()
                  if p.skill_id in allowed and p.id in passed and not p.bids_full and can_bid(p.published_ts)][:TODO_LIMIT]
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


@router.message()
async def correction_message(message: Message, settings: Settings, store: StateStore,
                             bid_generator: BidGenerator | None, ai_store: AIStore,
                             bidder: BrowserBidder | None = None):
    """The owner's answer to "what to fix in the text?"."""
    if not _identity(message):
        return
    user_id = message.from_user.id
    pending = ai_store.waiting_revision(user_id)
    if not pending:
        return
    if pending["expires"] <= time.time():
        ai_store.cancel_revision(user_id, pending["id"])
        await _drop_prompt(message.bot, user_id, pending["id"])
        await message.answer(formatting.REVISION_EXPIRED, reply_markup=keyboards.hide_keyboard())
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        ai_store.cancel_waiting(user_id)
        await _drop_prompt(message.bot, user_id, pending["id"])
        return

    async def again(error: str) -> None:
        """Keep waiting: the question is redrawn with what was wrong."""
        await common.delete(message)
        view = (f"{error}\n\n{formatting.REVISION_PROMPT}", keyboards.revision_keyboard(pending["id"]))
        if not await render(message.bot, user_id, _PROMPTS.get(pending["id"]), view, fallback=False):
            sent = await message.answer(*view[:1], reply_markup=view[1])
            _PROMPTS[pending["id"]] = sent.message_id

    if not text or len(text) > _MAX_CORRECTIONS:
        await again(formatting.REVISION_BAD_TEXT)
        return
    if _REPRICE.search(_KEEP_PRICE.sub("", text)):
        await again(formatting.REVISION_NO_REPRICE)
        return
    if bid_generator is None:
        ai_store.cancel_waiting(user_id)
        await _drop_prompt(message.bot, user_id, pending["id"])
        await message.answer(formatting.REVISION_AI_OFF, reply_markup=keyboards.hide_keyboard())
        return
    revision = ai_store.consume_revision(user_id, pending["id"], text, event=f"message:{message.message_id}")
    if revision:
        await common.delete(message)
        await _drop_prompt(message.bot, user_id, pending["id"])
        await _run_revision(message.bot, settings, store, bid_generator, ai_store, revision, bidder)


async def _run_revision(bot, settings, store, generator, ai_store, revision, bidder=None):
    user_id, target = revision["user_id"], revision["target"]
    previous = revision["previous"]
    project = await _find_project(store, settings, revision["project_id"])
    if project is None:
        ai_store.finish_revision(revision["id"], "failed")
        await bot.send_message(user_id, _NOT_FOUND, reply_markup=keyboards.retry_ai_keyboard(revision["id"]))
        return
    await render(bot, user_id, target, views.busy_view(project, formatting.STATUS_REWRITING, previous),
                 fallback=False)
    try:
        result = await generator.generate_bid(project, operation_id=revision["id"],
                    previous=previous, corrections=revision["corrections"] or "")
    except (BidGenerationError, QuotaExceededError) as exc:
        ai_store.finish_revision(revision["id"], "failed")
        # The old text stays, with the reason and a way to try again.
        await render(bot, user_id, target,
                     _draft(project, project.id, previous, bidder, retry_operation=revision["id"],
                            failure=str(exc)))
        return
    await _deliver(bot, ai_store, revision, result, project, bidder)


async def _deliver(bot, ai_store, revision, result, project=None, bidder=None):
    saved = json.dumps(result, ensure_ascii=False)
    # Persist before any Telegram side effect. A delivery retry costs no tokens.
    ai_store.finish_revision(revision["id"], "success", saved)
    text, markup = _draft(project, revision["project_id"], result, bidder)
    try:
        await bot.edit_message_text(chat_id=revision["user_id"], message_id=revision["target"],
                                    text=text, parse_mode="HTML", reply_markup=markup,
                                    disable_web_page_preview=True)
    except TelegramAPIError as exc:
        if isinstance(exc, TelegramBadRequest) and "message is not modified" in str(exc):
            return
        ai_store.finish_revision(revision["id"], "delivery_failed", saved)
        await bot.send_message(revision["user_id"], formatting.DELIVERY_FAILED,
                               reply_markup=keyboards.retry_ai_keyboard(revision["id"]))
