"""Client of the owner's running Firefox. The bot never owns the browser process."""

import asyncio
import contextlib
import json
import logging
from pathlib import Path
import re
import secrets
import string
import time
from urllib.parse import urlsplit

from app.browser.freelancehunt import (
    BidOrder, BidSubmitError, BrowserBidder, CLOUDFLARE_CHECK, CLOUDFLARE_RECHECK_SECONDS, REMOTE_PORT, _Remote,
    _on_site, _plain, form_amount, site_limit,
)
from app.projects.age import can_bid

log = logging.getLogger(__name__)
_OFFLINE = "Нет связи с расширением Firefox. Вкладку не закрывай. Отправка приостановлена."
_CONFIRM = "Открой вкладку Freelancehunt в Firefox и нажми «Я прошёл, продолжай»."
_CHANGED = "Вкладка или поля формы изменились. Проверь проект вручную."
_UNKNOWN = "Не удалось подтвердить отправку. Проверь свои ставки перед повтором."
PAGE_LOADING = "Firefox ещё загружает страницу. Когда она откроется, нажми «Я прошёл, продолжай»."
_LOAD_SECONDS = 60
_FORM_SECONDS = 8


class _Challenge(BidSubmitError):
    """The extension explicitly stopped before clicking the submit button."""

    def __init__(self, project=None):
        super().__init__("session", CLOUDFLARE_CHECK)
        self.project = project


class FirefoxBidder(BrowserBidder):
    """Reuse the daily limits, queue and owner controls without touching Chrome's profile."""
    manual_handoff = True

    def __init__(self, profile_dir: Path, *, socket_dir: Path, source, daily_limit: int = 20):
        super().__init__(profile_dir, daily_limit=daily_limit)
        self._dir = socket_dir
        self._source = source
        self._confirmed = False
        self._viewer = None
        self._clients = set()

    def reset_requested(self):
        return False

    def needs_login(self):
        return not self._confirmed

    def signed_in(self):
        return self._confirmed

    async def _request(self, op, **args):
        try:
            async with asyncio.timeout(16):
                reader, writer = await asyncio.open_unix_connection(self._dir / "owner.sock")
                try:
                    writer.write(json.dumps({"op": op, **args}, ensure_ascii=False).encode() + b"\n")
                    await writer.drain()
                    data = await reader.read()
                finally:
                    writer.close()
                if op == "frame" and data.startswith(b"\xff\xd8"):
                    return data
                result = json.loads(data)
                if isinstance(result, dict) and isinstance(result.get("state"), str):
                    return result
        except (OSError, ValueError):
            pass
        raise BidSubmitError("session", _OFFLINE)

    async def prepare_browser(self):
        # A startup probe is read-only. Only a deliberate handoff permits sending.
        try:
            state = (await self._request("status"))["state"]
        except BidSubmitError:
            state = "unavailable"
        log.info("Firefox owner tab: %s, waiting for owner handoff", state)

    @staticmethod
    def _problem(state):
        return {
            "signed": "", "challenge": CLOUDFLARE_CHECK, "login": "Нужен вход в Freelancehunt.",
            "outside": _CONFIRM, "loading": PAGE_LOADING,
            "unknown": "Не вижу входа. Открой свой кабинет и нажми «Готово».",
            "changed": _CHANGED,
        }.get(state, _OFFLINE)

    async def _ready(self, op, **args):
        # Firefox may still be rendering the previous bid after the API confirms it.
        # The extension reports loading BEFORE dispatch. Never replay a submit or a lost response.
        if op not in ("status", "open", "fill"):
            raise ValueError("unsafe operation")
        # Include the socket round trips in the deadline.
        attempt = 0
        try:
            async with asyncio.timeout(_LOAD_SECONDS):
                while True:
                    result = await self._request(op, **args)
                    if result["state"] != "loading":
                        if attempt:
                            log.info("Firefox ready for %s after %d loading checks", op, attempt)
                        return result
                    attempt += 1
                    await asyncio.sleep(.5)
        except TimeoutError:
            raise BidSubmitError("session", PAGE_LOADING) from None

    def _expect(self, result, state, project=None):
        if result["state"] == "challenge":
            raise _Challenge(project)
        if result["state"] != state:
            raise BidSubmitError("session", self._problem(result["state"]) or _CHANGED)

    async def _recheck_challenge(self):
        # Keep the browser lock, but do not touch the tab until the minute is up.
        await asyncio.sleep(CLOUDFLARE_RECHECK_SECONDS)
        return await self._ready("status")

    async def check_session(self, *, background=False):
        async with self._lock, self._screen_lock:
            if background and (not self._confirmed or self.remote_busy()):
                return _CONFIRM
            try:
                info = await self._ready("status")
                if info["state"] == "challenge":
                    info = await self._recheck_challenge()
                log.info("Firefox sign-in check: %s", info["state"])
                problem = self._problem(info["state"])
            except BidSubmitError as exc:
                problem = str(exc)
            self._confirmed = not problem
            if self._remote:
                self._remote.observing = self._confirmed
            return problem

    async def resume_remote(self):
        # The queue reconciles manual bids before check_session releases the lock on input.
        return self.remote_busy()

    async def watch_frame(self):
        self._watch_until = time.monotonic() + 3
        if self._capture_lock.locked():
            return None
        async with self._capture_lock:
            with contextlib.suppress(BidSubmitError, TimeoutError):
                image = await asyncio.wait_for(self._request("frame"), 3)
                if isinstance(image, bytes):
                    return image
        return None

    async def _relay(self, reader, writer):
        """Forward just this visit's noVNC traffic to the private Unix socket."""
        async def copy(src, dst):
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()

        task = asyncio.current_task()
        self._clients.add(task)
        try:
            other, client = await asyncio.open_unix_connection(self._dir / "screen.sock")
            jobs = [asyncio.create_task(copy(reader, client)), asyncio.create_task(copy(other, writer))]
            try:
                await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for job in jobs:
                    job.cancel()
                client.close()
                await asyncio.gather(*jobs, return_exceptions=True)
        except OSError:
            pass
        finally:
            writer.close()
            self._clients.discard(task)

    async def _disconnect(self, remote):
        if self._viewer:
            self._viewer.close()
            for task in tuple(self._clients):
                task.cancel()
            await self._viewer.wait_closed()
            self._viewer = None
        with contextlib.suppress(BidSubmitError):
            await self._request("unshare", key=remote.password)

    async def open_remote(self, bids=None, *, vpn_token=None):
        async with self._lock, self._screen_lock:
            if vpn_token:
                raise BidSubmitError("session", "Запрос VPN устарел.")
            prefill = bool(bids) and self._confirmed
            self._confirmed = False
            if self._remote:
                self._remote.observing = False
                if prefill:
                    await self._prefill(bids[0])
                return self._remote.password
            password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
            remote = _Remote(password, [], None)
            try:
                if (await self._request("share", key=password))["state"] != "shared":
                    raise BidSubmitError("session", _OFFLINE)
                self._viewer = await asyncio.start_server(self._relay, "0.0.0.0", REMOTE_PORT)
                if prefill:
                    await self._prefill(bids[0])
            except OSError as exc:
                await self._disconnect(remote)
                raise BidSubmitError("session", "Не удалось подключить экран Firefox.") from exc
            except BaseException:
                await self._disconnect(remote)
                raise
            self._remote = remote
            return password

    async def _prefill(self, bid):
        # A missing form or a new challenge must still leave the owner access to the screen.
        try:
            await self._fill(bid["url"], bid["comment"], bid["days"], bid["amounts"], bid.get("expires"))
        except BidSubmitError as exc:
            log.info("Firefox form paused for owner: %s", exc.reason)

    async def _fill(self, url, comment, days, amounts, expires):
        match = re.fullmatch(r"/(?:[a-z]{2}/)?project/[^/]+/(\d+\.html)", urlsplit(url).path)
        if not _on_site(url) or not match:
            raise BidSubmitError("unavailable", "Некорректная ссылка на проект.")
        project = match[1]
        opened = await self._ready("open", url=url)
        self._expect(opened, "opened")
        # Wait for the first loaded page separately. Once signed in on this
        # project, a missing form must not tie up the rest of the queue.
        await asyncio.sleep(.5)
        info = await self._ready("status")
        deadline = asyncio.get_running_loop().time() + _FORM_SECONDS
        while True:
            self._expect(info, "signed", project)
            if info.get("project") != project:
                raise BidSubmitError("session", _CHANGED)
            if limit := site_limit(info.get("limit") or ""):
                raise limit
            if currency := info.get("currency"):
                break
            try:
                async with asyncio.timeout_at(deadline):
                    await asyncio.sleep(.5)
                    info = await self._ready("status")
            except TimeoutError:
                log.info("Firefox signed in, no bid form within %ds", _FORM_SECONDS)
                raise BidSubmitError("unavailable", "Не вижу формы ставки. Проверь проект вручную.") from None
        if not amounts.get(currency):
            raise BidSubmitError("currency", "Не удалось определить цену в валюте формы.")
        if expires and time.time() >= expires:
            raise BidSubmitError("expired", "Проекту больше 72 часов.")
        ref = dict(project=project, currency=currency, key=secrets.token_hex(16))
        result = await self._ready("fill", **ref, values=[comment.strip(), amounts[currency], str(days)])
        self._expect(result, "filled", project)
        return ref

    async def _placed(self, ref, order):
        self._source.forget_my_bids()
        return await self._source.has_my_bid(ref["project"].removesuffix(".html"), order.published_ts or 0)

    async def _prepare_and_click(self, order: BidOrder, dry_run_screenshot):
        amounts = {}
        for currency in {order.currency, "USD", *order.fx}:
            with contextlib.suppress(BidSubmitError):
                amounts[currency] = _plain(form_amount(order, currency))
        ref = await self._fill(order.url, order.comment, order.days, amounts, None)
        if dry_run_screenshot is not None:
            dry_run_screenshot.write_bytes(await self._request("frame"))
            return
        if time.monotonic() < self._watch_until:
            await asyncio.sleep(1.2)
        try:
            already = await self._placed(ref, order)
        except Exception:
            raise BidSubmitError("session", "Не удалось проверить уже отправленные ставки.") from None
        if already:
            raise BidSubmitError("unavailable", "На проекте уже есть твоя ставка.")
        if order.published_ts is not None and not can_bid(order.published_ts):
            raise BidSubmitError("expired", "Проекту больше 72 часов.")
        # A navigation may interrupt the reply to the click. Never repeat it.
        try:
            result = await self._request("submit", **ref)
        except BidSubmitError:
            result = {"state": "unavailable"}
        # page.js returns challenge only from its status check BEFORE the click.
        if result["state"] == "challenge":
            raise _Challenge(ref["project"])
        if result["state"] in ("changed", "login", "outside", "loading"):
            raise BidSubmitError("session", self._problem(result["state"]))
        return ref

    async def _run(self, order: BidOrder, dry_run_screenshot):
        try:
            try:
                ref = await self._prepare_and_click(order, dry_run_screenshot)
            except _Challenge as exc:
                info = await self._recheck_challenge()
                self._expect(info, "signed")
                if exc.project and info.get("project") != exc.project:
                    raise BidSubmitError("session", _CHANGED)
                # The extension clears its target on challenge. Bind it again
                # and repeat the safety checks with a fresh form key.
                ref = await self._prepare_and_click(order, dry_run_screenshot)
            if dry_run_screenshot is not None:
                return
            for delay in (1, 3, 5):
                await asyncio.sleep(delay)
                with contextlib.suppress(Exception):
                    if await self._placed(ref, order):
                        return
            raise BidSubmitError("session", _UNKNOWN)
        except BidSubmitError as exc:
            if exc.reason == "session":
                self._confirmed = False
                if self._remote:
                    self._remote.observing = False
            raise
