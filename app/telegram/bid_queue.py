"""Bids the autopilot could not send because Freelancehunt asked for the
Cloudflare check or a new sign-in, or reached its own daily cap on bids. They
wait in the owner's preferences and go out as soon as the browser works again
(resume) or the cap lifts (send_queue)."""

import asyncio
import logging
import time

from app import autopilot
from app.browser import REMOTE_MINUTES, BidSubmitError, order_from_bid, remote_link
from app.telegram import formatting, keyboards, views
from app.telegram.bid_status import bid_placed
from app.telegram.handlers.common import PLACING, bid_sent_now, render

log = logging.getLogger(__name__)

QUEUE_KEY = "autopilot_queue"
_MAX = 50
# An older project has most likely found its freelancer.
_MAX_AGE = 3 * 86400
# Owners whose check and queue are being handled right now.
_RUNNING: set[int] = set()
_TASKS: set[asyncio.Task] = set()


def _items(prefs: dict) -> list[dict]:
    raw = prefs.get(QUEUE_KEY)
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict) and isinstance(item.get("id"), str)
            and isinstance(item.get("v"), str)]


async def enqueue(store, project_id: str, version: str, message_id: int | None) -> None:
    """Remember a complete bid that waits for the check; the newest version wins."""
    queue = [item for item in _items(await store.prefs()) if item["id"] != project_id]
    queue.append({"id": project_id, "v": version, "msg": message_id, "at": int(time.time())})
    await store.update_prefs(**{QUEUE_KEY: queue[-_MAX:]})


def busy(user_id: int) -> bool:
    return user_id in _RUNNING


def start(coro) -> None:
    """Run in the background, so the button answers at once."""
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def open_screen(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None) -> None:
    """Open the remote browser and send its link; close it on its own after
    REMOTE_MINUTES and check the sign-in then, in case "Done" was not pressed."""
    password = await bidder.open_remote()
    queued = len(_items(await store.prefs()))
    await bot.send_message(chat_id=chat_id, text=formatting.remote_opened(REMOTE_MINUTES, queued),
                           reply_markup=keyboards.remote_screen_keyboard(remote_link(settings.fh_remote_url, password)),
                           parse_mode="HTML")
    start(_close_on_time(bot, chat_id, password, user_id=user_id, store=store, settings=settings,
                         bidder=bidder, ai_store=ai_store, source=source))


async def _close_on_time(bot, chat_id, password: str, **deps) -> None:
    await asyncio.sleep(REMOTE_MINUTES * 60)
    if deps["bidder"].remote_password() == password:
        await resume(bot, chat_id, timed_out=True, **deps)


async def resume(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None,
                 timed_out: bool = False) -> None:
    """After the check: close the remote browser, see that Freelancehunt opens,
    lift the block and send the queue."""
    if user_id in _RUNNING:
        return
    _RUNNING.add(user_id)
    try:
        await bidder.close_remote()
        problem = await bidder.check_session()
        if problem:
            await store.update_prefs(autopilot_blocked="session")
            await _say(bot, chat_id, formatting.resume_failed(problem, timed_out=timed_out),
                       keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
            return
        await store.update_prefs(autopilot_blocked=None)
        await _say(bot, chat_id, *await _drain(bot, chat_id, user_id=user_id, store=store, settings=settings,
                                               bidder=bidder, ai_store=ai_store, source=source, timed_out=timed_out))
    except Exception:
        log.exception("resuming the autopilot failed")
        await _say(bot, chat_id, "⚠️ Не получилось проверить вход: внутренняя ошибка. Нажми кнопку ещё раз.",
                   keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
    finally:
        _RUNNING.discard(user_id)


async def send_queue(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source=None) -> None:
    """Send the queue without a sign-in check: after a cap, not a block."""
    if user_id in _RUNNING:
        return
    _RUNNING.add(user_id)
    try:
        await _say(bot, chat_id, *await _drain(bot, chat_id, user_id=user_id, store=store, settings=settings,
                                               bidder=bidder, ai_store=ai_store, source=source, timed_out=False,
                                               resumed=False))
    except Exception:
        log.exception("sending the bid queue failed")
    finally:
        _RUNNING.discard(user_id)


async def _drain(bot, chat_id, *, user_id: int, store, settings, bidder, ai_store, source,
                 timed_out: bool, resumed: bool = True) -> tuple[str, object]:
    """Send the queued bids one by one; the report and its buttons."""
    queue = _items(await store.prefs())
    pilot = await autopilot.load(store, settings, bidder)
    tz = getattr(settings, "ai_cost_timezone", None)
    sent, skipped, stopped, keep = 0, 0, "", []
    failed = []
    now = time.time()
    for number, item in enumerate(queue):
        project = await store.find_project(item["id"]) or await store.find_project(item["id"], manual=True)
        result = ai_store.bid(user_id, item["id"], item["v"])
        if project is None or result is None or now - item.get("at", now) > _MAX_AGE:
            skipped += 1
            continue
        key = (user_id, project.id)
        if key in PLACING or await bid_placed(ai_store, source, user_id, project):
            skipped += 1
            continue
        PLACING.add(key)
        try:
            await bidder.submit(order_from_bid(project.url, result), daily_limit=pilot.daily_limit)
        except BidSubmitError as exc:
            if exc.reason in {"limit", "site_limit", "session"}:
                stopped = formatting.bulk_stop_reason(exc) if exc.reason == "limit" else str(exc)
                # The rest waits: for the next check, or for the cap to lift.
                keep = queue[number:]
                if exc.reason == "session":
                    await store.update_prefs(autopilot_blocked="session")
                break
            reason = formatting.submit_error(exc)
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
    await store.update_prefs(**{QUEUE_KEY: keep or None})
    if keep and (await store.prefs()).get("autopilot_blocked"):
        return (formatting.resume_failed(stopped) + f"\nИз очереди успел отправить: {sent}.",
                keyboards.autopilot_blocked_keyboard(remote=bool(settings.fh_remote_url)))
    return (formatting.resume_done(sent=sent, failed=failed, skipped=skipped, stopped=stopped, left=len(keep),
                                   timed_out=timed_out, resumed=resumed), keyboards.hide_keyboard())


async def _say(bot, chat_id, text: str, markup) -> None:
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, parse_mode="HTML",
                               disable_web_page_preview=True)
    except Exception:
        log.warning("could not report the sign-in check to %s", chat_id)
