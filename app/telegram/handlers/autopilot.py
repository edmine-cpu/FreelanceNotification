"""The owner's autopilot screen: mode, daily limit, categories, budget, pause."""

import asyncio
import html
import secrets
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import autopilot
from app.config import Settings
from app.browser import REMOTE_MINUTES, BidSubmitError
from app.storage import StateStore

from .. import bid_queue, formatting, keyboards, views
from . import common
from .common import OWNER_ONLY, edit, ensure_allowed, is_owner

router = Router(name="autopilot")

_NO_BROWSER = "Отправка откликов на сервере не включена. Доступны «Черновики» и «Выкл»."


def _signed_in(bidder) -> bool | None:
    if bidder is None:
        return None
    try:
        return bool(bidder.signed_in())
    except Exception:
        return None


async def screen(settings: Settings, store: StateStore, bidder) -> views.View:
    pilot = await autopilot.load(store, settings, bidder)
    return views.autopilot_view(pilot, settings, sent_today=common.sent_today(bidder),
                                signed_in=_signed_in(bidder))


@router.message(Command("autopilot"))
async def autopilot_command(message: Message, settings: Settings, store: StateStore, state: FSMContext,
                            bidder=None) -> None:
    await state.clear()
    if not is_owner(message):
        await message.answer(OWNER_ONLY)
        return
    await common.send_panel(message, store, await screen(settings, store, bidder))


@router.callback_query(F.data.regexp(r"^ap(:|$)"))
async def handle_autopilot(callback: CallbackQuery, settings: Settings, store: StateStore,
                           state: FSMContext, bidder=None, ai_store=None, source=None) -> None:
    if not await ensure_allowed(callback, settings):
        return
    await state.clear()
    parts = (callback.data or "").split(":")[1:]
    section = parts[0] if parts else ""
    value = parts[1] if len(parts) > 1 else ""
    if section == "vpn":
        await _vpn_flow(callback, value, parts[2] if len(parts) == 3 else "", settings, bidder)
        return
    if section == "queue":
        await _queue_flow(callback, parts[1:], settings=settings, store=store, bidder=bidder,
                          ai_store=ai_store, source=source)
        return
    if section in {"remote", "unblock"} and bidder is not None:
        await _check_flow(callback, section, value, settings=settings, store=store, bidder=bidder,
                          ai_store=ai_store, source=source)
        return
    pilot = await autopilot.load(store, settings, bidder)
    categories = settings.categories
    skill_ids = [category.skill_id for category in categories]
    toast = ""

    if section == "mode" and value in autopilot.MODES:
        if value in (autopilot.MODE_AUTO, autopilot.MODE_BROWSER) and not pilot.can_submit:
            await callback.answer(_NO_BROWSER, show_alert=True)
            return
        if value == autopilot.MODE_AUTO and pilot.effective_mode != autopilot.MODE_AUTO and parts[2:] != ["ok"]:
            await edit(callback, formatting.format_autopilot_confirm(pilot, skill_ids),
                       keyboards.autopilot_confirm_keyboard())
            await callback.answer()
            return
        # The "browser" mode sends nothing itself, so a refused sign-in no longer stops it.
        await store.update_prefs(autopilot_mode=value,
                                 **({"autopilot_blocked": None} if value == autopilot.MODE_BROWSER else {}))
        toast = f"Режим: {formatting.MODE_NAMES[value]}"
    elif section == "limit":
        limit = _int(value)
        if not value or not 1 <= limit <= autopilot.MAX_LIMIT:
            await edit(callback, formatting.format_autopilot_limit(pilot, common.sent_today(bidder)),
                       keyboards.autopilot_limit_keyboard(pilot, views.limit_presets(settings, pilot)))
            await callback.answer()
            return
        # A new limit also re-arms the "limit reached" notice for today.
        await store.update_prefs(autopilot_limit=limit, limit_alert_day=None)
        toast = f"Лимит: {limit} в день"
    elif section in {"cats", "cat"}:
        off = set(pilot.off_skill_ids)
        page = 0
        if section == "cat":
            skill_id = _int(value)
            page = _int(parts[2]) if len(parts) > 2 else 0
            if skill_id in skill_ids:
                off.symmetric_difference_update({skill_id})
                name = next(category.name for category in categories if category.skill_id == skill_id)
                toast = f"Автопилот в «{name}»: {'выключен' if skill_id in off else 'включён'}"[:190]
        elif value == "all":
            off.clear()
            toast = "Отметил все"
        else:
            page = _int(value)
        if toast:
            # Exclusions are stored, so a category added later is on by default.
            await store.update_prefs(autopilot_off_skills=sorted(off & set(skill_ids)) or None)
            pilot = await autopilot.load(store, settings, bidder)
        await edit(callback, formatting.AUTOPILOT_CATEGORIES,
                   keyboards.autopilot_categories_keyboard(pilot, categories, page))
        await callback.answer(toast)
        return
    elif section == "maybe":
        if value not in autopilot.MAYBE_MODES:
            await edit(callback, formatting.AUTOPILOT_MAYBE, keyboards.autopilot_maybe_keyboard(pilot))
            await callback.answer()
            return
        await store.update_prefs(autopilot_maybe=value)
        toast = "Сохранил"
    elif section in {"budget", "nobudget"}:
        if section == "nobudget":
            await store.update_prefs(autopilot_no_budget=not pilot.bid_without_budget)
            toast = "Сохранил"
        elif value and _int(value) in autopilot.BUDGET_PRESETS:
            await store.update_prefs(autopilot_min_budget=_int(value) or None)
            toast = "Сохранил"
        pilot = await autopilot.load(store, settings, bidder)
        await edit(callback, formatting.AUTOPILOT_BUDGET, keyboards.autopilot_budget_keyboard(pilot))
        await callback.answer(toast)
        return
    elif section == "pause":
        if value == "inf":
            await store.update_prefs(autopilot_pause_until="inf")
        elif _int(value):
            await store.update_prefs(autopilot_pause_until=time.time() + _int(value) * 60)
        else:
            await edit(callback, formatting.AUTOPILOT_PAUSE, keyboards.autopilot_pause_keyboard())
            await callback.answer()
            return
        toast = "Автопилот на паузе"
    elif section == "resume":
        await store.update_prefs(autopilot_pause_until=None)
        toast = "Автопилот снова работает"
    elif section == "unblock":
        await store.update_prefs(autopilot_blocked=None)
        toast = "Продолжаю. Следующий отклик отправлю сам."
    elif section == "remote":
        await callback.answer(_NO_BROWSER, show_alert=True)
        return

    await edit(callback, *await screen(settings, store, bidder))
    await callback.answer(toast)


async def queue_screen(settings: Settings, store: StateStore, bidder, ai_store, user_id: int,
                       source=None) -> views.View:
    """Every bid waiting in the queue, why, and when it is tried next."""
    await bid_queue.archive_expired(store, source)
    prefs = await store.prefs()
    pilot = await autopilot.load(store, settings, bidder)
    now = time.time()
    entries = []
    for item in bid_queue.items(prefs):
        if ai_store is not None and ai_store.bid_sent(user_id, item["id"]):
            continue
        project = await bid_queue.find_project(store, item, source)
        if pilot.owner_sends:
            # Why it did not go out before does not matter any more.
            item = {**item, "why": bid_queue.WHY_BROWSER, "hold": False}
        entries.append((item, project))
    tz = getattr(settings, "ai_cost_timezone", None)
    try:
        site_until = float(bidder.site_limit_until()) if bidder is not None else 0.0
    except (AttributeError, TypeError, ValueError):
        site_until = 0.0
    status = formatting.queue_status(
        now=now, tz=tz, auto=pilot.effective_mode == autopilot.MODE_AUTO, paused=pilot.paused(now),
        blocked=bool(pilot.blocked), recheck_at=bid_queue.recheck_at(user_id),
        recheck_minutes=bid_queue.RECHECK_MINUTES, site_until=site_until,
        sent_today=common.sent_today(bidder) or 0, daily_limit=pilot.daily_limit, owner_sends=pilot.owner_sends)
    text = formatting.format_queue(entries, status=status, now=now, tz=tz, max_tries=bid_queue.MAX_TRIES,
                                   owner_sends=pilot.owner_sends)
    return text, keyboards.queue_keyboard([item["id"] for item, _ in entries[:formatting.QUEUE_SHOWN]],
                                          owner_sends=pilot.owner_sends, archived=len(bid_queue.archived(prefs)))


async def _queue_list(callback, args, store, ai_store, source):
    user = callback.from_user.id
    action, *rest = args
    if action in ("archive", "pick"):
        await bid_queue.archive_expired(store, source)
        prefs = await store.prefs()
    if action == "archive":
        entries = bid_queue.archived(prefs)
        page = _int(rest[0]) if rest else 0
        pages = max(1, (len(entries) + 7) // 8)
        page = min(page, pages - 1)
        lines = [f"🗄 <b>Архив · {len(entries)}</b>  {page+1}/{pages}", "Отклики сохранены.", ""]
        for item in entries[page*8:page*8+8]:
            title = html.escape((item.get("title") or "Проект " + item["id"])[:90])
            url = html.escape(item.get("url") or "")
            reason = "закрыт" if item.get("closed_status") else "старше 72 часов"
            link = f'<a href="{url}">{title}</a>' if url else title
            lines.append(f"• {link} — {reason}")
        await edit(callback, "\n".join(lines), keyboards.queue_list_keyboard(page, pages))
        await callback.answer()
        return
    if action == "pick":
        entries = [i for i in bid_queue.items(prefs) if not (ai_store and ai_store.bid_sent(user, i["id"]))]
        bid_queue.PICKERS[user] = (secrets.token_hex(4), time.monotonic() + 600, entries, set())
    elif not bid_queue.picking(user) or len(rest) != 2 or rest[0] != bid_queue.PICKERS[user][0]:
        await callback.answer("Открой выбор заново.", show_alert=True)
        return
    token, _, entries, selected = bid_queue.PICKERS[user]
    page = 0 if action == "pick" else _int(rest[1])
    if action == "toggle":
        if not rest[1].isdigit() or page >= len(entries):
            await callback.answer("Список изменился.", show_alert=True)
            return
        selected.symmetric_difference_update({bid_queue.identity(entries[page])})
        page //= 8
    pages = max(1, (len(entries) + 7) // 8)
    page = min(page, pages - 1)
    choices = [(n, item.get("title") or "Проект " + item["id"], bid_queue.identity(item) in selected)
               for n, item in enumerate(entries[page*8:page*8+8], page*8)]
    text = (f"☑️ <b>Выбрано {len(selected)} из {len(entries)}</b> · {page+1}/{pages}\n"
            "Отметь проекты. После отправки остальные останутся в очереди до ручного выбора. "
            "На выбор есть 10 минут.")
    await edit(callback, text, keyboards.queue_list_keyboard(page, pages, token=token, choices=choices, count=len(selected)))
    await callback.answer()


async def _queue_flow(callback: CallbackQuery, args: list[str], *, settings: Settings, store: StateStore,
                      bidder, ai_store, source) -> None:
    """ap:queue shows the queue; :go sends it now, :del:<project> removes one
    bid, :clear (then :clear:ok) removes them all."""
    user_id = callback.from_user.id
    action = args[0] if args else ""
    toast = ""
    if action in {"pick", "page", "toggle", "archive"}:
        if action != "archive" and bid_queue.busy(user_id):
            await callback.answer(bid_queue.progress(user_id), show_alert=True)
            return
        await _queue_list(callback, args, store, ai_store, source)
        return
    selected = None
    if action == "send":
        if not bid_queue.picking(user_id) or args[1:] != [bid_queue.PICKERS[user_id][0]]:
            await callback.answer("Открой выбор заново.", show_alert=True)
            return
        selected = set(bid_queue.PICKERS[user_id][3])
    bid_queue.PICKERS.pop(user_id, None)
    if action == "del" and len(args) > 1:
        toast = "Убрал из очереди" if await bid_queue.remove(store, args[1]) else "Его уже нет в очереди"
    elif action == "clear":
        if args[1:] != ["ok"]:
            await edit(callback, formatting.QUEUE_CLEAR_CONFIRM, keyboards.queue_clear_keyboard())
            await callback.answer()
            return
        await bid_queue.clear(store)
        toast = "Очередь очищена"
    elif action in ("go", "send"):
        if bidder is None or ai_store is None:
            await callback.answer(_NO_BROWSER, show_alert=True)
            return
        if bid_queue.busy(user_id):
            await callback.answer(bid_queue.progress(user_id), show_alert=True)
            return
        await bid_queue.archive_expired(store, source)
        if not await bid_queue.choose(store, selected):
            await callback.answer("Очередь изменилась. Выбери отклики заново.", show_alert=True)
            return
        if (await autopilot.load(store, settings, bidder)).owner_sends:
            # The button of an older message: the owner sends from the browser.
            await _check_flow(callback, "remote", "", settings=settings, store=store, bidder=bidder,
                              ai_store=ai_store, source=source, selected=selected)
            return
        chat_id = callback.message.chat.id if callback.message else user_id
        deps = dict(user_id=user_id, store=store, settings=settings, bidder=bidder, ai_store=ai_store, source=source, selected=selected)
        if (await store.prefs()).get("autopilot_blocked"):
            # The check first: the queue follows it once Freelancehunt opens.
            bid_queue.start(bid_queue.resume(callback.bot, chat_id, **deps))
        else:
            bid_queue.start(bid_queue.send_queue(callback.bot, chat_id, force=True, **deps))
        toast = formatting.QUEUE_SENDING
    await edit(callback, *await queue_screen(settings, store, bidder, ai_store, user_id, source))
    await callback.answer(toast)


async def _expire_vpn_screen(callback, bidder, token, password):
    # Closing the settings screen must never send bids or approve a direct connection.
    await asyncio.sleep(REMOTE_MINUTES * 60)
    if await bidder.close_remote(password=password) and bidder.vpn_token == token:
        await edit(callback, formatting.VPN_NOTICE, keyboards.vpn_keyboard(token))


async def _vpn_flow(callback, action, token, settings, bidder):
    if not token or bidder is None or token != bidder.vpn_token or action not in {"open", "retry", "direct"}:
        await callback.answer("Этот запрос уже устарел.", show_alert=True)
        return
    if action == "open":
        if not settings.fh_remote_url:
            await callback.answer(formatting.REMOTE_OFF, show_alert=True)
            return
        await callback.answer("Открываю настройки Planet VPN…")
        try:
            password = await bidder.open_remote(vpn_token=token)
        except BidSubmitError as exc:
            await callback.message.answer(f"⚠️ {exc}")
            return
        link = bid_queue.remote_link(settings.fh_remote_url, password)
        bid_queue.start(_expire_vpn_screen(callback, bidder, token, password))
        await edit(callback, f"Нажми «Открыть браузер», выбери Францию в Planet VPN и нажми "
                   f"«Повторить с VPN». Ссылка доступна {REMOTE_MINUTES} мин.\n\n"
                   "Без VPN сайты увидят IP сервера до перезапуска Chrome.",
                   keyboards.vpn_keyboard(token, link=link))
        return
    direct = action == "direct"
    await callback.answer("Запускаю Chrome без VPN…" if direct else "Проверяю Planet VPN…")
    try:
        if not await bidder.choose_vpn(token, direct=direct):
            return
    except BidSubmitError:
        if bidder.vpn_token:
            await edit(callback, "Подключение не удалось. Выбери действие в новом сообщении.", None)
        else:
            await edit(callback, "Не удалось подключиться. Попробуй снова через /menu.", None)
        return
    except Exception:
        await callback.message.answer("Не удалось запустить Chrome. Повтори попытку.")
        return
    bid_queue.connection_restored(callback.from_user.id)
    text = ("Chrome работает без VPN до следующего запуска. Сайты видят IP сервера." if direct else
            "✅ Planet VPN подключён. Выбрана Франция.")
    await edit(callback, text, keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))


async def _check_flow(callback: CallbackQuery, section: str, value: str, **deps) -> None:
    """The Cloudflare check: open the browser for the phone, close it, or check
    the sign-in and send the queued bids ("unblock" and "Done")."""
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id if callback.message else user_id
    bidder, settings = deps["bidder"], deps["settings"]
    if section == "remote" and value == "close":
        await bidder.close_remote()
        await callback.answer()
        await edit(callback, formatting.REMOTE_CLOSED,
                   keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
        return
    if bid_queue.busy(user_id):
        await callback.answer(bid_queue.progress(user_id), show_alert=True)
        return
    if section == "remote" and value != "done":
        if not settings.fh_remote_url:
            await callback.answer(formatting.REMOTE_OFF, show_alert=True)
            return
        await callback.answer("Открываю браузер…")
        try:
            await bid_queue.open_screen(callback.bot, chat_id, user_id=user_id, **deps)
        except BidSubmitError as exc:
            await callback.message.answer(f"⚠️ {exc}")
        return
    await callback.answer(formatting.RESUME_STARTED)
    if section == "remote" and (password := bidder.remote_password()):
        link = bid_queue.remote_link(settings.fh_remote_url, password)
        await edit(callback, formatting.REMOTE_WATCHING, keyboards.remote_screen_keyboard(link))
    bid_queue.start(bid_queue.resume(callback.bot, chat_id, user_id=user_id, **deps))


def _int(raw: str) -> int:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0
