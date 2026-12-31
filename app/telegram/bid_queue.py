"""Complete bids that did not go out: Freelancehunt asked for the Cloudflare
check or a new sign-in, a daily cap on bids held (Freelancehunt's or the bot's
own), or the browser failed. They wait in the owner's preferences, in view on
the queue screen, and are tried again on their own: after the check (resume,
or recheck every RECHECK_MINUTES), once a cap lifts (send_queue), and a browser
failure up to MAX_TRIES times, RETRY_MINUTES apart. Closed and expired projects
are archived. Other bids that cannot go out on their own stay on hold.

In the "browser" mode nothing is tried: every complete bid waits here until the
owner opens the remote browser, finds it in the form and sends it."""

import asyncio
from inspect import iscoroutinefunction
import logging
import time

from app import autopilot
from app.projects.age import can_bid, expired
from app.browser import REMOTE_MINUTES, BidSubmitError, order_from_bid, prepared_bid, remote_link
from app.telegram import formatting, keyboards, views
from app.telegram.bid_status import bid_placed
from app.telegram.handlers.common import PLACING, bid_sent_now, render

log = logging.getLogger(__name__)

QUEUE_KEY = "autopilot_queue"
ARCHIVE_KEY = "autopilot_archive"
# Why a bid waits; BidSubmitError reasons that put it in the queue.
WHY_SESSION, WHY_SITE_LIMIT, WHY_LIMIT, WHY_FAILED = "session", "site_limit", "limit", "failed"
WHY_BROWSER = "browser"
REASONS = frozenset({WHY_SESSION, WHY_SITE_LIMIT, WHY_LIMIT, WHY_FAILED, WHY_BROWSER})
# A failed browser run is tried again this many times in all, this far apart.
MAX_TRIES = 3
RETRY_MINUTES = 15
# While Freelancehunt shows the check, the bot looks again on its own this often.
RECHECK_MINUTES = 30
# Terminal project statuses in the Freelancehunt API. A missing form, an unknown
# status or a temporary restriction is not proof that the project is closed.
CLOSED_STATUSES = frozenset({21, 22, 23, 24, 25, 26, 27, 32, 33, 34})
# Reservation, contractor selected, work in progress or dispute. These may reopen.
SUSPENDED_STATUSES = frozenset({12, 13, 14, 15})
STATUS_INTERVAL = 15 * 60
# Owners whose check and queue are being handled right now.
_RUNNING: dict[int, str] = {}
# A short-lived snapshot keeps button indices stable while new projects arrive.
PICKERS: dict[int, tuple[str, float, list[dict], set[tuple[str, str]]]] = {}


def picking(user_id: int) -> bool:
    return user_id in PICKERS and PICKERS[user_id][1] > time.monotonic()

_TASKS: set[asyncio.Task] = set()
# Owner -> when the blocked sign-in was last checked (or first seen blocked).
_RECHECKED: dict[int, float] = {}


def _items(prefs: dict) -> list[dict]:
    raw = prefs.get(QUEUE_KEY)
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict) and isinstance(item.get("id"), str)
            and isinstance(item.get("v"), str)]


def leave_to_owner(pilot) -> None:
    """Called right before every submit: in the "browser" mode the bid goes to
    the queue instead, and only the owner sends it."""
    if pilot is not None and pilot.owner_sends:
        raise BidSubmitError(WHY_BROWSER, "Отправляешь ты: отклик ждёт в форме браузера.")


def items(prefs: dict) -> list[dict]:
    """The queue, oldest first."""
    return _items(prefs)


def archived(prefs: dict) -> list[dict]:
    return prefs.get(ARCHIVE_KEY) or []


def identity(item: dict) -> tuple[str, str]:
    return item["id"], item["v"]


def _metadata(project) -> dict:
    return {"published_ts": project.published_ts, "title": project.title, "url": project.url}


async def archive_expired(store, source=None, *, refresh=False) -> int:
    """Archive expired or confirmed closed projects, including bids already on hold."""
    updates = {}
    now = time.time()
    check = getattr(source, "project_status", None)
    pending = []
    for item in items(await store.prefs()):
        stamp = item.get("published_ts") or item.get("at") or 0
        if iscoroutinefunction(check) and not expired(stamp) and (refresh or _number(item.get("status_after")) <= now):
            pending.append(identity(item))
        if item.get("published_ts") or item.get("lookup_after", 0) > now:
            continue
        project = await find_project(store, item, source)
        updates[identity(item)] = (_metadata(project) if project and project.published_ts else
                                   {"lookup_after": now + 1800})
    if pending:
        # The source limits concurrent calls. A failed look-up leaves the draft in place.
        results = await asyncio.gather(*(check(pid) for pid, _ in pending), return_exceptions=True)
        for key, result in zip(pending, results):
            entry = updates.setdefault(key, {})
            if type(result) is int and result in CLOSED_STATUSES:
                entry["closed_status"] = result
            else:
                entry["status_after"] = now + STATUS_INTERVAL
                if type(result) is int and (result == 11 or result in SUSPENDED_STATUSES):
                    entry["suspended_status"] = None if result == 11 else result

    # API calls can overlap a new draft, a manual removal or another cleanup.
    prefs = await store.prefs()
    active, old = [], []
    for item in items(prefs):
        item = {**item, **updates.get(identity(item), {})}
        stamp = item.get("published_ts") or 0
        # A draft already queued for over 72 hours cannot belong to a newer project.
        if item.get("closed_status") or expired(stamp) or (not stamp and expired(item.get("at") or 0)):
            old.append(item)
        else:
            active.append(item)
    if old or updates:
        await store.update_prefs(**{QUEUE_KEY: active or None, ARCHIVE_KEY: old + archived(prefs) or None})
    return sum(bool(i.get("closed_status")) for i in old)


async def choose(store, selected: set[tuple[str, str]] | None) -> bool:
    """Only explicitly selected versions may retry after a check. None releases the whole queue."""
    queue = items(await store.prefs())
    if selected is not None and (not selected or not selected <= {identity(i) for i in queue}):
        return False
    await store.update_prefs(**{QUEUE_KEY: [
        {**i, "manual_only": selected is not None and identity(i) not in selected} for i in queue
    ]})
    return True


def due(prefs: dict, now: float | None = None) -> bool:
    """Something in the queue may be tried now: not every entry waits out a retry pause."""
    now = time.time() if now is None else now
    return any(not item.get("manual_only") and not item.get("hold") and not item.get("suspended_status")
               and _number(item.get("next")) <= now for item in _items(prefs))


def _number(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _mark(item: dict, exc: BidSubmitError, now: float) -> dict:
    """The entry after a failed try. A browser failure waits RETRY_MINUTES and
    counts toward MAX_TRIES; the other reasons wait for the block or cap instead."""
    reason = exc.reason if exc.reason in REASONS else WHY_FAILED
    marked = {**item, "why": reason, "err": str(exc)[:300]}
    marked.pop("hold", None)
    if reason == WHY_FAILED:
        marked["tries"] = int(_number(item.get("tries"))) + 1
        marked["next"] = int(now + RETRY_MINUTES * 60)
    else:
        marked.pop("next", None)
    return marked


def _held(item: dict, error: str) -> dict:
    """The entry that stays without further tries of its own."""
    return {**item, "why": WHY_FAILED, "err": error[:300], "hold": True}


async def find_project(store, item: dict, source=None):
    """The entry's project; read from Freelancehunt when the bot's lists no
    longer have it (closed, or its category is off). None: it cannot be found."""
    project = await store.find_project(item["id"]) or await store.find_project(item["id"], manual=True)
    if project is None and source is not None and hasattr(source, "fetch_project"):
        try:
            project = await source.fetch_project(item["id"])
        except Exception:
            log.warning("could not read queued project %s", item["id"])
    return project


def exhausted(item: dict) -> bool:
    return item.get("why") == WHY_FAILED and _number(item.get("tries")) >= MAX_TRIES


async def enqueue(store, project_id: str, version: str, message_id: int | None,
                  exc: BidSubmitError | None = None, *, manual: bool = False, project=None) -> dict:
    """Remember a complete bid that did not go out; the newest version wins.
    exc: why (the Cloudflare check when None); a failed browser run counts as
    the first try. manual: the owner pressed the button. Returns the entry."""
    now = time.time()
    item = {"id": project_id, "v": version, "msg": message_id, "at": int(now), "src": "manual" if manual else "auto"}
    if project is not None:
        item.update(_metadata(project))
    item = _mark(item, exc or BidSubmitError(WHY_SESSION, "Нужна проверка Cloudflare или вход в Freelancehunt."), now)
    queue = [entry for entry in _items(await store.prefs()) if entry["id"] != project_id]
    queue.append(item)
    await store.update_prefs(**{QUEUE_KEY: queue})
    return item


async def remove(store, project_id: str) -> bool:
    queue = _items(await store.prefs())
    left = [item for item in queue if item["id"] != project_id]
    if len(left) == len(queue):
        return False
    await store.update_prefs(**{QUEUE_KEY: left or None})
    return True


async def clear(store) -> None:
    await store.update_prefs(**{QUEUE_KEY: None})


def connection_restored(user_id: int) -> None:
    """Let the normal autopilot loop recheck, preserving pause, mode and queue selection."""
    _RECHECKED[user_id] = 0


def recheck_at(user_id: int) -> float | None:
    """When the blocked sign-in is checked on its own next; None before the
    block was first seen by the notifier."""
    seen = _RECHECKED.get(user_id)
    return None if seen is None else seen + RECHECK_MINUTES * 60


def recheck_due(user_id: int, now: float | None = None) -> bool:
    """The first sight of the block starts the clock: the check that just
    failed is not repeated at once."""
    now = time.time() if now is None else now
    seen = _RECHECKED.setdefault(user_id, now)
    return now - seen >= RECHECK_MINUTES * 60


def busy(user_id: int) -> bool:
    return user_id in _RUNNING


def progress(user_id: int) -> str:
    return _RUNNING.get(user_id, formatting.QUEUE_BUSY)


def start(coro) -> None:
    """Run in the background, so the button answers at once."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def open_screen(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None, selected=None) -> None:
    """Open the remote browser and send its link; close it on its own after
    REMOTE_MINUTES and check the sign-in then, in case "Done" was not pressed."""
    await archive_expired(store, source)
    # What was sent before this visit leaves the queue first and is not counted as sent in it.
    await _settle(bot, chat_id, user_id=user_id, store=store, settings=settings, ai_store=ai_store, source=source)
    # A fresh login must finish before the first project or any prefill script is opened.
    external = getattr(bidder, "manual_handoff", False) is True
    with_forms = bidder.signed_in() and (not external or (await autopilot.load(store, settings, bidder)).owner_sends)
    bids = await _prepared(user_id, store, ai_store, source, selected) if with_forms else []
    password = await bidder.open_remote(bids)
    queued = len(bids)
    try:
        message = await bot.send_message(
            chat_id=chat_id, text=formatting.remote_opened(REMOTE_MINUTES, queued, external=external),
            reply_markup=keyboards.remote_screen_keyboard(remote_link(settings.fh_remote_url, password)),
            parse_mode="HTML")
    except BaseException:
        await bidder.close_remote(password=password)
        raise
    start(_close_on_time(bot, chat_id, password, message.message_id, user_id=user_id, store=store, settings=settings,
                         bidder=bidder, ai_store=ai_store, source=source))


async def _prepared(user_id: int, store, ai_store, source, selected=None) -> list[dict]:
    """The queued bids for the remote browser: the owner finds them in the form.
    Held ones come last, some of their projects take no bids any more."""
    bids = []
    for item in sorted(_items(await store.prefs()), key=lambda item: bool(item.get("hold"))):
        if item.get("suspended_status") or item.get("manual_only") or (selected is not None and identity(item) not in selected):
            continue
        project = await find_project(store, item, source)
        result = ai_store.bid(user_id, item["id"], item["v"])
        if project is None or result is None:
            continue
        try:
            bids.append(prepared_bid(project.id, project.title, order_from_bid(project.url, result, published_ts=project.published_ts)))
        except BidSubmitError as exc:
            log.warning("queued bid on project %s is not ready for the form: %s", project.id, exc)
    return bids


async def _settle(bot, chat_id, *, user_id: int, store, settings, ai_store, source) -> int:
    """Bids the owner has sent are found among the account's bids, marked as
    sent and leave the queue. How many."""
    if hasattr(source, "forget_my_bids"):
        source.forget_my_bids()
    tz = getattr(settings, "ai_cost_timezone", None)
    found = 0
    for item in _items(await store.prefs()):
        project = await find_project(store, item, source)
        result = ai_store.bid(user_id, item["id"], item["v"])
        if project is None or result is None or not await bid_placed(ai_store, source, user_id, project):
            continue
        found += 1
        await remove(store, item["id"])
        await render(bot, chat_id, item.get("msg"), views.sent_view(project, result, tz), fallback=False)
    return found


async def _close_on_time(bot, chat_id, password: str, message_id: int, **deps) -> None:
    await asyncio.sleep(REMOTE_MINUTES * 60)
    bidder = deps["bidder"]
    was_busy = bidder.remote_busy()
    if await bidder.close_remote(password=password):
        # Remote access expires: do not leave its button in the chat.
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=formatting.REMOTE_EXPIRED)
        except Exception:
            log.warning("could not remove the closed browser's link in %s", chat_id)
        if was_busy and getattr(bidder, "manual_handoff", False) is not True:
            await resume(bot, chat_id, timed_out=True, **deps)


async def resume(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None,
                 timed_out: bool = False, selected=None) -> None:
    """After the check: leave the screen connected, see that Freelancehunt opens,
    lift the block and send the queue."""
    if user_id in _RUNNING:
        return
    _RUNNING[user_id] = "Сверяю уже отправленные ставки с биржей."
    try:
        visited = timed_out or await bidder.resume_remote()
        placed = await _settle(bot, chat_id, user_id=user_id, store=store, settings=settings,
                               ai_store=ai_store, source=source)
        if visited and placed:
            bidder.note_manual(placed)
            for _ in range(placed):
                bid_sent_now(user_id)
        pilot = await autopilot.load(store, settings, bidder)
        _RUNNING[user_id] = formatting.RESUME_STARTED
        if pilot.owner_sends:
            if not bidder.signed_in():
                problem = await bidder.check_session(background=True) if timed_out else await bidder.check_session()
                if problem:
                    await _say(bot, chat_id, formatting.resume_failed(problem, timed_out=timed_out),
                               keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
                    return
            # The bot sends nothing itself.
            await store.update_prefs(autopilot_blocked=None)
            left = len(_items(await store.prefs()))
            await _say(bot, chat_id, formatting.browser_report(placed, left, timed_out=timed_out),
                       keyboards.browser_report_keyboard(left))
            return
        problem = await bidder.check_session(background=True) if timed_out else await bidder.check_session()
        if problem:
            await store.update_prefs(autopilot_blocked="session")
            left = len(_items(await store.prefs()))
            await _say(bot, chat_id, formatting.resume_failed(problem, timed_out=timed_out, placed=placed, left=left),
                       keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
            return
        await store.update_prefs(autopilot_blocked=None)
        _RECHECKED.pop(user_id, None)
        if (getattr(bidder, "manual_handoff", False) is True
                and (pilot.paused() or pilot.effective_mode != autopilot.MODE_AUTO)):
            await _say(bot, chat_id, "Вход подтверждён. Автоматическая отправка отключена.", keyboards.hide_keyboard())
            return
        text, markup, _ = await _drain(bot, chat_id, user_id=user_id, store=store, settings=settings,
                                       bidder=bidder, ai_store=ai_store, source=source, timed_out=timed_out,
                                       force=True, selected=selected)
        await _say(bot, chat_id, text, markup)
    except Exception:
        log.exception("resuming the autopilot failed")
        await _say(bot, chat_id, "⚠️ Не получилось проверить вход: внутренняя ошибка. Нажми кнопку ещё раз.",
                   keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
    finally:
        _RUNNING.pop(user_id, None)


async def send_queue(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None,
                     force: bool = False, quiet: bool = False, selected=None) -> None:
    """Send the queue without a sign-in check: after a cap, not a block.
    force: the owner pressed "send now", retry pauses do not apply.
    quiet: a pass on its own; it reports only a sent, dropped or newly blocked bid."""
    if user_id in _RUNNING:
        return
    _RUNNING[user_id] = "Проверяю доступность проектов."
    try:
        text, markup, news = await _drain(bot, chat_id, user_id=user_id, store=store, settings=settings,
                                          bidder=bidder, ai_store=ai_store, source=source, timed_out=False,
                                          resumed=False, force=force, selected=selected)
        if news or not quiet:
            await _say(bot, chat_id, text, markup)
    except Exception:
        log.exception("sending the bid queue failed")
    finally:
        _RUNNING.pop(user_id, None)


async def recheck(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None) -> None:
    """Inspect only the current tab every RECHECK_MINUTES, without navigating.
    Silent while it still fails; once it opens,
    lift the block, say so and send the queue."""
    if user_id in _RUNNING:
        return
    _RUNNING[user_id] = formatting.RESUME_STARTED
    _RECHECKED[user_id] = time.time()
    try:
        problem = await bidder.check_session(background=True)
        if problem:
            log.info("sign-in still blocked on recheck: %s", problem)
            return
        await store.update_prefs(autopilot_blocked=None)
        _RECHECKED.pop(user_id, None)
        text, markup, _ = await _drain(bot, chat_id, user_id=user_id, store=store, settings=settings,
                                       bidder=bidder, ai_store=ai_store, source=source, timed_out=False, force=True)
        await _say(bot, chat_id, formatting.RECHECK_PASSED + "\n" + text, markup)
    except Exception:
        log.exception("checking the sign-in again failed")
    finally:
        _RUNNING.pop(user_id, None)


async def _drain(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source,
                 timed_out: bool, resumed: bool = True, force: bool = False, selected=None) -> tuple[str, object, bool]:
    """Try the queued bids one by one: the report, its buttons, and whether it
    has news for an owner who did not ask: a bid went out or was held, or the
    sign-in newly failed. Unsent bids stay in the queue."""
    prefix = "Вход подтверждён. " if resumed else ""
    _RUNNING[user_id] = prefix + "Проверяю доступность проектов."
    closed = await archive_expired(store, source, refresh=resumed and force)
    queue = _items(await store.prefs())
    pilot = await autopilot.load(store, settings, bidder)
    tz = getattr(settings, "ai_cost_timezone", None)
    was_blocked = bool((await store.prefs()).get("autopilot_blocked"))
    sent, skipped, stopped, keep = 0, 0, "", []
    failed = []
    now = time.time()
    for index, item in enumerate(queue, 1):
        if (stopped or item.get("suspended_status") or item.get("manual_only")
                or (selected is not None and identity(item) not in selected)):
            # The rest waits: for the next check, or for the cap to lift.
            keep.append(item)
            continue
        if (item["id"], item["v"]) not in {(i["id"], i["v"]) for i in _items(await store.prefs())}:
            # Removed from the queue (or replaced) while the pass was running.
            continue
        if not force and (item.get("hold") or _number(item.get("next")) > now):
            keep.append(item)
            continue
        _RUNNING[user_id] = prefix + f"Обрабатываю проект {index} из {len(queue)}. Итог пришлю сообщением."
        project = await find_project(store, item, source)
        result = ai_store.bid(user_id, item["id"], item["v"])
        if project is None or result is None:
            keep.append(_held(item, "Проект на бирже не найден." if project is None else "Текст отклика не найден."))
            continue
        if not can_bid(project.published_ts):
            keep.append(_held(item, "Не удалось подтвердить возраст проекта."))
            continue
        key = (user_id, project.id)
        if key in PLACING:
            # Being sent by the autopilot or a button right now: the next pass sees how it went.
            keep.append(item)
            continue
        if await bid_placed(ai_store, source, user_id, project):
            skipped += 1
            continue
        PLACING.add(key)
        try:
            leave_to_owner(pilot)
            await bidder.submit(order_from_bid(project.url, result, published_ts=project.published_ts), daily_limit=pilot.daily_limit)
        except BidSubmitError as exc:
            marked = _mark(item, exc, now) if exc.reason in REASONS else None
            if exc.reason in {WHY_LIMIT, WHY_SITE_LIMIT, WHY_SESSION, WHY_BROWSER}:
                stopped = formatting.bulk_stop_reason(exc) if exc.reason == WHY_LIMIT else str(exc)
                keep.append(marked)
                if exc.reason == WHY_SESSION:
                    await store.update_prefs(autopilot_blocked="session")
                continue
            if marked is not None and not exhausted(marked):
                log.warning("queued bid on project %s failed (try %s of %s): %s",
                            project.id, marked["tries"], MAX_TRIES, exc)
                keep.append(marked)
                continue
            reason = formatting.submit_error(exc)
            if marked is not None:
                reason = formatting.tries_used(reason, MAX_TRIES)
            held_item = _held(marked or item, str(exc))
            if exc.reason == "unavailable":
                # The project may have closed since the last successful status check.
                held_item.pop("status_after", None)
            keep.append(held_item)
            failed.append((project, reason))
            await render(bot, chat_id, item.get("msg"), views.send_failed_view(project, result, reason),
                         fallback=False)
            continue
        finally:
            PLACING.discard(key)
        ai_store.mark_bid_sent(user_id, project.id)
        bid_sent_now(user_id)
        sent += 1
        await render(bot, chat_id, item.get("msg"), views.sent_view(project, result, tz, auto=True), fallback=False)
    keep = _merge(queue, keep, _items(await store.prefs()))
    await store.update_prefs(**{QUEUE_KEY: keep or None})
    _RUNNING[user_id] = prefix + "Сверяю итог очереди."
    closed += await archive_expired(store, source)
    keep = items(await store.prefs())
    news = bool(sent or failed or closed)
    if keep and (await store.prefs()).get("autopilot_blocked"):
        return (formatting.resume_failed(stopped, left=len(keep)) + f"\nИз очереди успел отправить: {sent}.",
                keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)), news or not was_blocked)
    return (formatting.resume_done(sent=sent, failed=failed, skipped=skipped, stopped=stopped, left=len(keep), closed=closed,
                                   suspended=sum(bool(i.get("suspended_status")) for i in keep),
                                   held=sum(bool(i.get("hold")) and not i.get("suspended_status") for i in keep),
                                   timed_out=timed_out, resumed=resumed),
            keyboards.queue_report_keyboard() if keep else keyboards.hide_keyboard(), news)


def _merge(before: list[dict], keep: list[dict], now: list[dict]) -> list[dict]:
    """A pass takes minutes: what was removed from the queue meanwhile stays
    removed, and what was added (or replaced by a newer version) is kept."""
    present = {(item["id"], item["v"]) for item in now}
    seen = {(item["id"], item["v"]) for item in before}
    keep = [item for item in keep if (item["id"], item["v"]) in present]
    kept = {item["id"] for item in keep}
    return keep + [item for item in now if (item["id"], item["v"]) not in seen and item["id"] not in kept]


async def _say(bot, chat_id, text: str, markup) -> None:
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, parse_mode="HTML",
                               disable_web_page_preview=True)
    except Exception:
        log.warning("could not report the sign-in check to %s", chat_id)
