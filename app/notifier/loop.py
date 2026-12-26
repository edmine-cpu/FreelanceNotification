import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError

from app.ai import BidGenerationError, BidGenerator, OrderScreener
from app.ai.policy import ai_allowed
from app import autopilot
from app.projects.age import can_bid
from app.browser import BidSubmitError, BrowserBidder, bid_gap, order_from_bid
from app.config import Settings, build_category, parse_skill_ids
from app.projects import Project
from app.source import FreelancehuntSource
from app.storage import StateStore
from app.telegram import bid_queue, formatting, keyboards, views
from app.telegram.handlers.common import PLACING, render

log = logging.getLogger(__name__)

# Auto-generated bids run after the notification; keep references until done.
_BACKGROUND: set[asyncio.Task] = set()


def _group_by_skill(projects: list[Project]) -> dict[int, list[Project]]:
    grouped: dict[int, list[Project]] = {}
    for project in projects:
        grouped.setdefault(project.skill_id, []).append(project)
    return grouped


def _dedupe_by_id(projects: list[Project]) -> list[Project]:
    """Drop repeated projects (the same order can match several watched skills
    and arrive once per category query), keeping the first occurrence."""
    seen: set[str] = set()
    result: list[Project] = []
    for project in projects:
        if project.id not in seen:
            seen.add(project.id)
            result.append(project)
    return result


class NotifierLoop:
    def __init__(
        self,
        bot: Bot,
        store: StateStore,
        source: FreelancehuntSource,
        settings: Settings,
        screener: OrderScreener | None = None,
        bid_generator: BidGenerator | None = None,
        user_id: int | None = None,
        bid_generator_factory: Callable[[], BidGenerator | None] | None = None,
        bidder: BrowserBidder | None = None,
    ) -> None:
        self._bot = bot
        self._store = store
        self._source = source
        self._settings = settings
        self._screener = screener if ai_allowed(user_id) else None
        self._ai_allowed = ai_allowed(user_id)
        # project id -> note for orders the primary check marked "maybe".
        self._screen_notes: dict[str, str] = {}
        # project id -> screening tier; "core" orders get a ready bid right away.
        self._screen_tiers: dict[str, str] = {}
        self._bid_generator = bid_generator if ai_allowed(user_id) else None
        # Created lazily, only when a "core" order actually needs a bid.
        self._bid_generator_factory = bid_generator_factory if ai_allowed(user_id) else None
        # Places complete bids for "core" orders on Freelancehunt (owner only).
        self._bidder = bidder if ai_allowed(user_id) else None
        self._user_id = user_id

    async def run(self, stop_event: asyncio.Event) -> None:
        log.info("starting notifier loop, interval=%ss", self._settings.poll_interval)
        while not stop_event.is_set():
            try:
                await self._tick()
            except Exception:
                log.exception("notifier tick failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._settings.poll_interval)
            except asyncio.TimeoutError:
                pass
        log.info("notifier loop stopped")

    async def _tick(
        self,
        projects: list[Project] | None = None,
        fetched_skill_ids: set[int] | None = None,
    ) -> None:
        if projects is None:
            projects = await self._source.fetch_projects()
        # An empty successful response still initializes the subscription, so
        # its first future order is delivered. Failed requests never seed it.
        for skill_id in (fetched_skill_ids or set()) - {p.skill_id for p in projects}:
            await self._store.update_last_published_ts(skill_id, 0)
        if not projects:
            return

        await self._store.add_projects(projects)
        by_category = _group_by_skill(projects)
        muted_skill_ids = await self._store.muted_skill_ids()

        new_projects: list[Project] = []
        first_seen: list[tuple[int, list[Project]]] = []
        muted_groups: list[tuple[int, list[Project]]] = []
        for skill_id, group in by_category.items():
            if skill_id in muted_skill_ids:
                muted_groups.append((skill_id, group))
                continue
            if not self._store.has_watermark(skill_id):
                first_seen.append((skill_id, group))
                continue
            watermark = self._store.last_published_ts(skill_id)
            for p in group:
                # published_ts == 0 means the date failed to parse; fall back to
                # the is_seen guard so such projects are still announced once.
                is_new = p.published_ts >= watermark or p.published_ts == 0
                if is_new and not await self._store.is_seen(p.id):
                    new_projects.append(p)

        pending_ids = {project.id for project in new_projects}
        if self._settings.send_existing_on_first_run:
            pending_ids.update(project.id for _, group in first_seen for project in group)
        for skill_id, group in muted_groups:
            await self._skip_muted_category(skill_id, group, exclude_ids=pending_ids)
        for skill_id, group in first_seen:
            await self._init_category(skill_id, group, exclude_ids=pending_ids)

        new_projects = _dedupe_by_id(new_projects)
        if not new_projects:
            return

        new_projects.sort(key=lambda p: p.published_ts)
        log.info("found %d new projects (fetched=%d)", len(new_projects), len(projects))
        processed = await self._send_batch(new_projects)
        await self._advance_watermarks(processed)

    async def _init_category(
        self, skill_id: int, group: list[Project], exclude_ids: set[str] | None = None
    ) -> None:
        """Handle the first tick that ever sees a category: suppress (or, if
        configured, send) its current backlog, then record its watermark so
        later ticks only pick up genuinely new projects."""
        if self._settings.send_existing_on_first_run:
            log.info("first sight of skill %d: sending %d existing projects", skill_id, len(group))
            processed = await self._send_batch(sorted(group, key=lambda p: p.published_ts))
            await self._advance_watermarks(processed)
            return
        else:
            log.info("first sight of skill %d: suppressing %d existing projects", skill_id, len(group))
        maximum_ts = max(p.published_ts for p in group)
        await self._store.mark_seen([
            p.id for p in group
            if p.published_ts in (0, maximum_ts) and p.id not in (exclude_ids or set())
        ])
        await self._store.update_last_published_ts(
            skill_id, maximum_ts
        )

    async def _skip_muted_category(
        self, skill_id: int, group: list[Project], exclude_ids: set[str] | None = None
    ) -> None:
        """Keep muted categories up to date without sending notifications."""
        if not group:
            return
        log.info("skill %d is muted: suppressing %d fetched projects", skill_id, len(group))
        maximum_ts = max(p.published_ts for p in group)
        await self._store.mark_seen([
            p.id for p in group
            if p.published_ts in (0, maximum_ts) and p.id not in (exclude_ids or set())
        ])
        await self._store.update_last_published_ts(
            skill_id, maximum_ts
        )

    async def _advance_watermarks(self, sent: list[Project]) -> None:
        subscribed = await self._store.skill_ids(parse_skill_ids(self._settings.skill_ids))
        for skill_id, group in _group_by_skill(sent).items():
            if skill_id not in subscribed:
                continue
            await self._store.update_last_published_ts(
                skill_id, max(p.published_ts for p in group)
            )

    async def _current_delivery_project(self, project: Project) -> Project | None:
        """Recheck preferences after each potentially slow operation."""
        subscribed = await self._store.skill_ids(parse_skill_ids(self._settings.skill_ids))
        if project.skill_id not in subscribed:
            return None
        if project.skill_id in await self._store.muted_skill_ids():
            # Suppress this category's backlog without marking a shared project
            # seen for any other category that is still enabled.
            await self._store.update_last_published_ts(project.skill_id, project.published_ts)
            return None
        names = await self._store.category_names()
        return replace(project, category_name=build_category(project.skill_id, names).name)

    async def _send_batch(self, projects: list[Project]) -> list[Project]:
        # "processed" = projects we're done with this tick, either notified or
        # deliberately skipped by the primary check. Both get marked seen and
        # advance the watermark so they're never reconsidered. A send *failure*
        # (vs. a skip) breaks the loop so the project is retried on the next tick.
        processed: list[Project] = []
        # Passed the primary check AND notified — feeds the filtered (📂) view.
        notified: list[Project] = []
        for project in projects:
            if not await self._store.is_active():
                break
            project = await self._current_delivery_project(project)
            if project is None:
                continue
            if await self._store.is_seen(project.id):
                processed.append(project)
                continue
            allowed = await self._passes_primary_check(project)
            if not await self._store.is_active():
                break
            project = await self._current_delivery_project(project)
            if project is None:
                continue
            if not allowed:
                processed.append(project)
                continue
            if not await self._send_project(project):
                break
            processed.append(project)
            notified.append(project)
            await asyncio.sleep(1)
        if processed:
            await self._store.mark_seen([p.id for p in processed])
        if notified:
            await self._store.mark_passed([p.id for p in notified])
        return processed

    async def _passes_primary_check(self, project: Project) -> bool:
        """Primary check, run before any notification or bid generation: ask the
        AI whether the order's stack is one we work with. Independent of the
        secondary pass (bid generation). No screener configured (AI off) means
        everything passes, preserving the original behaviour."""
        if self._screener is None:
            return True
        result = await self._screener.screen(project)
        tier = getattr(result, "tier", "")
        if not result.allowed:
            log.info(
                "primary check skipped project %s (stack=%s, reason=%s): %s",
                project.id, result.stack or "?", getattr(result, "reason", "") or "?", project.title,
            )
        elif tier == "maybe":
            if (await self._autopilot()).maybe == autopilot.MAYBE_SKIP:
                # The owner asked not to be shown projects the filter is unsure about.
                log.info("project %s is a maybe and the owner skips those: %s", project.id, project.title)
                return False
            self._screen_notes[project.id] = getattr(result, "reason", "")
        self._screen_tiers[project.id] = tier
        return result.allowed

    async def _autopilot(self) -> autopilot.Autopilot:
        """The owner's current autopilot settings, read for every project so a
        change made in the bot applies to the next notification."""
        return await autopilot.load(self._store, self._settings, self._bidder)

    async def _send_project(self, project: Project) -> bool:
        tier = self._screen_tiers.pop(project.id, "")
        note = self._screen_notes.pop(project.id, None)
        action, pilot, generator = autopilot.ACT_NONE, None, None
        if self._ai_allowed and tier in ("core", "maybe"):
            pilot = await self._autopilot()
            if can_bid(project.published_ts):
                action = pilot.decide(project, tier, rates=getattr(self._settings, "fallback_rates", None))
            if action:
                generator = self._bid_generator
                if generator is None and self._bid_generator_factory is not None:
                    generator = self._bid_generator_factory()
                if generator is None:
                    action = autopilot.ACT_NONE
        text, markup = views.notification_view(
            project, owner=self._ai_allowed, tier=tier, maybe_note=note, action=action,
            can_submit=self._bidder is not None)
        try:
            message = await self._bot.send_message(
                chat_id=self._settings.telegram_chat_id,
                text=text,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except TelegramForbiddenError:
            await self._store.set_active(False)
            log.info("disabled notifications for blocked chat %s", self._settings.telegram_chat_id)
            return False
        except TelegramAPIError:
            log.exception("failed to send project %s", project.id)
            return False
        log.info("sent project %s: %s", project.id, project.title)
        if action:
            task = asyncio.create_task(
                self._auto_bid(generator, project, getattr(message, "message_id", None), pilot, action))
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)
        return True

    async def _show(self, message_id: int | None, view) -> None:
        """Redraw the project's notification with its new state."""
        await render(self._bot, self._settings.telegram_chat_id, message_id, view, reply_to=message_id)

    async def _auto_bid(self, generator: BidGenerator, project: Project, message_id: int | None,
                        pilot: autopilot.Autopilot | None = None, action: str = autopilot.ACT_AUTO) -> None:
        """Prepare the bid for a matching order inside its notification. In the
        "auto" mode a complete bid is also placed on Freelancehunt; otherwise it
        waits to be sent with the button or finished by hand."""
        can_submit = self._bidder is not None
        try:
            result = await generator.generate_bid(project, operation_id=f"auto:{project.id}")
        except BidGenerationError as exc:
            log.warning("auto bid skipped for project %s: %s", project.id, exc)
            await self._show(message_id, views.prepare_failed_view(project, str(exc)))
            await self._needs_you(message_id, action, formatting.NEEDS_YOU_PREPARE)
            return
        except Exception:
            log.exception("auto bid failed for project %s", project.id)
            await self._show(message_id, views.prepare_failed_view(project, "внутренняя ошибка, попробуй ещё раз."))
            await self._needs_you(message_id, action, formatting.NEEDS_YOU_PREPARE)
            return
        try:
            note = ""
            key = (self._user_id, project.id)
            if action in (autopilot.ACT_AUTO, autopilot.ACT_QUEUE) and can_submit and not bid_gap(result) \
                    and key not in PLACING:
                PLACING.add(key)
                try:
                    bid_queue.leave_to_owner(pilot)
                    await self._bidder.submit(order_from_bid(project.url, result, published_ts=project.published_ts),
                                              daily_limit=pilot.daily_limit if pilot else None)
                except BidSubmitError as exc:
                    if exc.reason == "session":
                        note = await self._wait_for_check(project, result, message_id)
                        await self._stop_autopilot(str(exc))
                    elif exc.reason in bid_queue.REASONS:
                        # A cap or a browser failure: the bid waits and is tried again on its own.
                        # In the "browser" mode it waits for the owner.
                        item = await bid_queue.enqueue(self._store, project.id, str(result.get("version", "")),
                                                       message_id, exc, project=project)
                        note = formatting.queued_note(item, bid_queue.RETRY_MINUTES)
                        if exc.reason == "site_limit":
                            await self._site_limit_reached(exc)
                        elif exc.reason == "limit":
                            await self._limit_reached(pilot)
                    else:
                        await self._show(message_id, views.send_failed_view(
                            project, result, formatting.submit_error(exc)))
                        await self._needs_you(message_id, action, formatting.NEEDS_YOU_SEND)
                        return
                else:
                    generator.store.mark_bid_sent(self._user_id, project.id)
                    await self._show(message_id, views.sent_view(
                        project, result, getattr(self._settings, "ai_cost_timezone", None), auto=True))
                    return
                finally:
                    PLACING.discard(key)
            elif action == autopilot.ACT_DRAFT and pilot is not None and pilot.blocked \
                    and pilot.effective_mode == autopilot.MODE_AUTO and can_submit:
                note = await self._wait_for_check(project, result, message_id)
            await self._show(message_id, views.draft_view(project, result, can_submit=can_submit, note=note))
            if not note and bid_gap(result):
                await self._needs_you(message_id, action, formatting.NEEDS_YOU_GAP)
        except Exception:
            log.exception("auto bid delivery failed for project %s", project.id)

    async def _needs_you(self, message_id: int | None, action: str, text: str) -> None:
        """In the "auto" and "browser" modes the owner does not watch every project, and an
        edited message makes no sound: say separately that this one is theirs."""
        if action not in (autopilot.ACT_AUTO, autopilot.ACT_QUEUE):
            return
        try:
            await self._bot.send_message(
                chat_id=self._settings.telegram_chat_id, text=text, reply_to_message_id=message_id,
                reply_markup=keyboards.hide_keyboard())
        except Exception:
            log.warning("could not tell the owner about project message %s", message_id)

    async def _wait_for_check(self, project: Project, result: dict, message_id: int | None) -> str:
        """The browser needs the check or a sign-in: a complete bid waits in the
        queue and goes out after it. Returns the note for the project's message."""
        if bid_gap(result):
            return "Не отправил: нужен вход в Freelancehunt."
        item = await bid_queue.enqueue(self._store, project.id, str(result.get("version", "")), message_id, project=project)
        return formatting.queued_note(item, bid_queue.RETRY_MINUTES)

    async def _stop_autopilot(self, cause: str) -> None:
        """Freelancehunt asked to sign in again: stop sending and say so once,
        instead of failing on every following project."""
        prefs = await self._store.prefs()
        if prefs.get("autopilot_blocked"):
            return
        await self._store.update_prefs(autopilot_blocked="session")
        await self._bot.send_message(
            chat_id=self._settings.telegram_chat_id,
            text=formatting.autopilot_blocked_alert(cause, remote=bool(getattr(self._settings, "fh_remote_url", ""))),
            reply_markup=keyboards.autopilot_blocked_keyboard(
                remote=bool(getattr(self._settings, "fh_remote_url", ""))))

    async def _site_limit_reached(self, exc: BidSubmitError) -> None:
        """Freelancehunt's own daily cap: say so once for each time it holds."""
        prefs = await self._store.prefs()
        if prefs.get("site_limit_alert") == int(exc.until):
            return
        await self._store.update_prefs(site_limit_alert=int(exc.until))
        await self._bot.send_message(chat_id=self._settings.telegram_chat_id,
                                     text=formatting.site_limit_alert(str(exc)),
                                     reply_markup=keyboards.hide_keyboard())

    async def send_queue(self) -> None:
        """The queue goes out on its own, in the "auto" mode: once Freelancehunt's
        cap and the bot's daily limit allow it, a failed bid after its retry
        pause. While Freelancehunt shows the check, the sign-in is looked at
        again every bid_queue.RECHECK_MINUTES and the queue follows it."""
        bidder = self._bidder
        if bidder is None or self._user_id is None or bid_queue.busy(self._user_id):
            return
        await bid_queue.archive_expired(self._store, self._source)
        if bid_queue.picking(self._user_id) or bidder.remote_password() is not None:
            return
        prefs = await self._store.prefs()
        blocked = bool(prefs.get("autopilot_blocked"))
        if not blocked and (not bid_queue.due(prefs) or time.time() < bidder.site_limit_until()):
            return
        pilot = await self._autopilot()
        if pilot.effective_mode != autopilot.MODE_AUTO or pilot.paused():
            return
        if blocked:
            if not bid_queue.recheck_due(self._user_id):
                return
        elif bidder.sent_today() >= pilot.daily_limit:
            return
        generator = self._bid_generator or (self._bid_generator_factory() if self._bid_generator_factory else None)
        if generator is None:
            return
        deps = dict(user_id=self._user_id, store=self._store, settings=self._settings, bidder=bidder,
                    ai_store=generator.store, source=self._source)
        # In the background: one browser run per bid must not hold up the notifications.
        if blocked:
            bid_queue.start(bid_queue.recheck(self._bot, self._settings.telegram_chat_id, **deps))
        else:
            bid_queue.start(bid_queue.send_queue(self._bot, self._settings.telegram_chat_id, quiet=True, **deps))

    async def _limit_reached(self, pilot: autopilot.Autopilot | None) -> None:
        """Tell the owner once a day that the daily limit is used up."""
        today = time.strftime("%Y-%m-%d")
        prefs = await self._store.prefs()
        if prefs.get("limit_alert_day") == today:
            return
        await self._store.update_prefs(limit_alert_day=today)
        await self._bot.send_message(
            chat_id=self._settings.telegram_chat_id,
            text=formatting.autopilot_limit_alert(pilot.daily_limit if pilot else 0),
            reply_markup=keyboards.autopilot_limit_alert_keyboard())
