"""Place a bid on Freelancehunt with the signed-in Google Chrome profile on the VPS.

The profile is created by hand once (see browser/login). The browser runs with
a window on a virtual screen: Freelancehunt's Cloudflare rejects headless mode.
Only one browser runs at a time, because Chrome locks its profile.

When Freelancehunt shows the Cloudflare check, the owner passes it on the same
profile through a "remote screen": Chrome on a virtual screen, shared over
noVNC behind a one-time password (open_remote). The owner can keep watching after handing control back.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import string
import tempfile
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from app.ai.pricing import _STEPS, round_up
from app.browser import vpn
from app.browser.chrome import launch
from app.browser.prefill import prefill_script
from app.projects.age import MAX_AGE, can_bid

if TYPE_CHECKING:
    from patchright.async_api import Page, CDPSession

log = logging.getLogger(__name__)

BID_FORM = "form#world_safe_bid_form, form#addbid"
# Anything that reads as "to be filled in": a template token, a bracketed note
# for the author, an angle-bracket placeholder, a run of underscores or X's.
_LETTER = "A-Za-zА-Яа-яЁёІіЇїЄєҐґ"
_GAP_RE = re.compile(
    r"\{[^{}\n]{0,60}\}"
    r"|\[[^\]\n]*\]"
    rf"|<[{_LETTER}](?:[^<>\n]{{0,40}}[{_LETTER}])?>"
    r"|_{3,}|\.{5,}|(?<![\w:-])[XХ]{3,}(?![\w:-])"
    r"|(?i:\b(?:TODO|TBD|lorem\s+ipsum|client_name|project_title|your\s+name|ваше\s+имя|ваше\s+ім'я)\b)"
)
_MIN_COMMENT = 20
# The model wrote a refusal or a moral objection instead of a bid.
_REFUSAL_RE = re.compile(
    r"(?i)\b(?:не\s+(?:могу|можу|буду|стану|готов\w*)\s+(?:вам\s+)?(?:с\s+этим\s+|з\s+цим\s+)?"
    r"(?:помо\w*|допом\w*|бра\w*|взя\w*|узя\w*|выполн\w*|викон\w*|писать|писати|участв\w*|бер\w*)"
    r"|не\s+(?:берусь|возьмусь|візьмусь|беруся)"
    r"|(?:вынужден|вимушений|змушений)\w*\s+отказ\w*|відмов\w*\s+від"
    r"|(?:нарушает|порушує)\s+(?:правил|закон)|неэтичн\w*|неетичн\w*|незаконн\w*"
    r"|as an ai|i (?:can(?:no|')t|won't|will not)\s+(?:help|assist|write|do)|i'm sorry, but)"
)
_CHALLENGE_TITLES = ("один момент", "just a moment", "attention required", "одну мить", "зачекайте")
# Key suffix in the daily counter file for bids sent with a button.
_MANUAL = ":manual"
# A page only a signed-in account opens: the check after the remote screen.
CHECK_URL = "https://freelancehunt.com/my/portfolio"
# The remote screen: noVNC on this port inside the container, open this long.
REMOTE_PORT = 6080
REMOTE_MINUTES = 15
_NOVNC = "/usr/share/novnc"
# What the browser met when Freelancehunt answered with the Cloudflare check.
CLOUDFLARE_CHECK = "Freelancehunt показал проверку Cloudflare."
CLOUDFLARE_RECHECK_SECONDS = 60
_REMOTE_BUSY = "Сейчас открыт браузер для проверки, отклик отправлю после неё."


class BidSubmitError(Exception):
    """reason: session, unavailable, rejected, currency, limit, site_limit, gap or failed.
    until: for site_limit, when Freelancehunt takes bids again (Unix time)."""

    def __init__(self, reason: str, message: str, until: float = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.until = until


_MONTHS = {name: number for number, name in enumerate(
    ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
     "октября", "ноября", "декабря"), start=1)}
# Also handed to Patchright, which takes the IGNORECASE flag but not an inline "(?i)".
_SITE_LIMIT_RE = re.compile(r"достигнут лимит", re.IGNORECASE)
_SITE_LIMIT_COUNT_RE = re.compile(r"(\d+)\s+став")
_SITE_LIMIT_WHEN_RE = re.compile(r"(?i)после\s+(\d{1,2})\s+([а-яё]+),?\s+(\d{1,2}):(\d{2})")
_SITE_TZ = ZoneInfo("Europe/Kyiv")


def site_limit(text: str, now: float | None = None) -> BidSubmitError | None:
    """Freelancehunt's own cap on bids per 24 hours, as the project page says it:
    "Достигнут лимит: 20 ставок в сутки. Добавить новую можно после 17 декабря, 18:11"."""
    if not _SITE_LIMIT_RE.search(text):
        return None
    now = time.time() if now is None else now
    count = _SITE_LIMIT_COUNT_RE.search(text)
    when = _SITE_LIMIT_WHEN_RE.search(text)
    until, after = now + 3600, ""  # an unreadable date: look again in an hour
    if when and when.group(2).lower() in _MONTHS:
        day, month = int(when.group(1)), _MONTHS[when.group(2).lower()]
        hour, minute = int(when.group(3)), int(when.group(4))
        year = datetime.fromtimestamp(now, _SITE_TZ).year
        try:
            moment = datetime(year, month, day, hour, minute, tzinfo=_SITE_TZ).timestamp()
            if moment < now - 180 * 86400:  # "after 2 January" seen on 31 December
                moment = datetime(year + 1, month, day, hour, minute, tzinfo=_SITE_TZ).timestamp()
            until, after = moment + 60, f" Новые можно после {day} {when.group(2).lower()}, {hour:02d}:{minute:02d}."
        except ValueError:
            pass
    cap = f" ({count.group(1)} в сутки)" if count else ""
    return BidSubmitError("site_limit", f"Freelancehunt не принимает больше ставок: лимит{cap}.{after}", until)


@dataclass(frozen=True)
class BidOrder:
    url: str
    comment: str
    amount: Decimal
    currency: str
    days: int
    # Units of each currency per 1 USD, the same snapshot the price was built from.
    fx: dict[str, str] = field(default_factory=dict)
    published_ts: int | None = None


def bid_gap(result: dict) -> str:
    """Why a generated bid cannot be sent as is; empty when it is complete."""
    quote = result.get("quote") or {}
    if result.get("needs_case"):
        return "в отклике есть строка [ ] для кейса"
    if result.get("budget_quote"):
        pass  # no price of our own, the form takes the client's budget
    elif quote.get("tier") == "omit":
        return "у отклика нет цены и срока, а заказчик не указал бюджет"
    elif not quote.get("amount") or not quote.get("deadline"):
        return "у отклика нет цены и срока"
    if len(result.get("rendered", "").strip()) < _MIN_COMMENT:
        return "текст отклика пустой"
    if _GAP_RE.search(result.get("rendered", "")):
        return "в отклике есть незаполненное место"
    if _REFUSAL_RE.search(result.get("rendered", "")):
        return "похоже, AI отказался или написал не отклик, проверьте текст"
    return ""


def order_problem(order: BidOrder) -> str:
    """The last check before the browser: what makes this order unfit to send."""
    comment = order.comment.strip()
    if len(comment) < _MIN_COMMENT:
        return "текст отклика пустой или слишком короткий"
    if _GAP_RE.search(comment):
        return "в отклике есть незаполненное место"
    if _REFUSAL_RE.search(comment):
        return "текст похож на отказ ИИ, а не на отклик"
    if order.amount <= 0 or order.days <= 0 or not order.currency:
        return "у отклика нет цены или срока"
    return ""


def order_from_bid(url: str, result: dict, *, published_ts: int | None = None) -> BidOrder:
    """Only a complete bid becomes an order: every sender goes through here."""
    if published_ts is not None and not can_bid(published_ts):
        raise BidSubmitError("expired", "Проект старше 72 часов или дата публикации неизвестна.")
    gap = bid_gap(result)
    if gap:
        raise BidSubmitError("gap", gap)
    quote = result["quote"]
    budget = result.get("budget_quote")
    if budget:
        return BidOrder(url=url, comment=result["rendered"].strip(), amount=Decimal(str(budget["amount"])),
                        currency=str(budget["currency"]).upper(), days=int(budget["days"]),
                        published_ts=published_ts, fx=dict(quote.get("fx_snapshot") or {}))
    return BidOrder(
        url=url,
        comment=result["rendered"].strip(),
        amount=Decimal(str(quote["amount"])),
        currency=str(quote["currency"]).upper(),
        days=int(str(quote["deadline"]).split("-")[-1]),
        published_ts=published_ts, fx=dict(quote.get("fx_snapshot") or {}),
    )


def form_amount(order: BidOrder, form_currency: str) -> Decimal:
    """The price in the currency the project's form accepts."""
    if form_currency == order.currency:
        return order.amount
    rates = {"USD": "1", **order.fx}
    if order.currency not in rates or form_currency not in rates:
        raise BidSubmitError("currency", f"Форма принимает {form_currency}, а цена посчитана в {order.currency}.")
    value = order.amount / Decimal(rates[order.currency]) * Decimal(rates[form_currency])
    return round_up(value, _STEPS.get(form_currency, Decimal("1")))


def prepared_bid(project_id: str, title: str, order: BidOrder) -> dict:
    """An order as the remote browser's helper needs it: the price in every
    currency a form may ask for."""
    amounts = {}
    for currency in dict.fromkeys([order.currency, *_STEPS]):
        with contextlib.suppress(BidSubmitError):
            amounts[currency] = _plain(form_amount(order, currency))
    return {"id": project_id, "url": order.url, "title": title, "comment": order.comment,
            "days": order.days, "amounts": amounts,
            "expires": order.published_ts + MAX_AGE if order.published_ts else None}


def remote_link(base_url: str, password: str) -> str:
    """The noVNC page that connects at once. The password is in the fragment,
    so it never reaches the server's logs."""
    return (f"{base_url.rstrip('/')}/vnc.html#autoconnect=1&resize=scale&reconnect=1"
            f"&show_dot=1&password={password}")


@dataclass
class _Remote:
    password: str
    helpers: list[asyncio.subprocess.Process]
    prefill: "CDPSession | None"
    observing: bool = False


@dataclass
class _Session:
    display: asyncio.subprocess.Process
    page: "Page"
    resources: contextlib.AsyncExitStack
    direct: bool = False
    connected: bool = False
    verified_url: str = ""


async def _spawn(*args: str, env: dict | None = None) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *args, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)


async def _stop(proc: asyncio.subprocess.Process, grace: float) -> None:
    """SIGTERM first: Chrome then saves the cookies of the passed check."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _on_site(url: str) -> bool:
    target = urlsplit(url)
    return target.scheme == "https" and target.hostname in {"freelancehunt.com", "www.freelancehunt.com"}


async def _challenge(page) -> bool:
    title = (await page.title()).lower()
    return any(t in title for t in _CHALLENGE_TITLES) or bool(
        await page.locator("#challenge-form, #challenge-running, #challenge-stage").count())


class BrowserBidder:
    def __init__(self, profile_dir: Path, *, daily_limit: int = 20, display: str = ":99", vpn_notice=None) -> None:
        self._profile = Path(profile_dir)
        self._reset = self._profile.with_name(self._profile.name + ".clear-once")
        self._login = self._profile.with_name(self._profile.name + ".login-required")
        self._daily_limit = daily_limit
        self._display = display
        self._vpn_notice = vpn_notice
        self.vpn_token: str | None = None
        self._lock = asyncio.Lock()
        self._screen_lock = asyncio.Lock()
        # Today's count of sent bids; kept next to the profile so a restart
        # does not reset the daily limit.
        self._counter = self._profile.parent / f"{self._profile.name}.sent.json"
        self._sent: dict[str, int] = self._load_sent()
        self._remote: _Remote | None = None
        self._session: _Session | None = None
        self._watch_until = 0.0
        self._capture_lock = asyncio.Lock()
        # Freelancehunt's own daily cap: no browser start until it lifts.
        self._site_file = self._profile.parent / f"{self._profile.name}.limit.json"
        self._site_until, self._site_message = self._load_site_limit()

    def _cookies_path(self) -> Path:
        # Chrome builds may keep the same cookie database under Default/Network.
        default = self._profile / "Default"
        network = default / "Network" / "Cookies"
        return network if network.exists() else default / "Cookies"

    def reset_requested(self) -> bool:
        return self._reset.is_file()

    def needs_login(self) -> bool:
        return self.reset_requested() or self._login.is_file()

    def signed_in(self) -> bool:
        return not self.needs_login() and self._cookies_path().exists()

    async def _reset_once(self, page) -> None:
        """Consume the administrator's one-time request only after Chrome confirms cleanup."""
        if not self.reset_requested():
            return
        cdp = await page.context.new_cdp_session(page)
        try:
            await page.context.clear_cookies()
            await cdp.send("Network.clearBrowserCache")
            await cdp.send("Storage.clearDataForOrigin", {
                "origin": "https://freelancehunt.com", "storageTypes": "cache_storage,service_workers"})
            if await page.context.cookies("https://freelancehunt.com/"):
                raise RuntimeError("site cookies still present")
            self._reset.replace(self._login)
        finally:
            await cdp.detach()

    @property
    def daily_limit(self) -> int:
        return self._daily_limit

    def sent_today(self) -> int:
        return self._sent.get(time.strftime("%Y-%m-%d"), 0)

    def manual_today(self) -> int:
        """How many of today's bids the owner sent with a button, not the autopilot."""
        return self._sent.get(time.strftime("%Y-%m-%d") + _MANUAL, 0)

    def note_manual(self, count: int) -> None:
        """Bids the owner sent in the remote browser count in today's limit too."""
        if count > 0:
            day = time.strftime("%Y-%m-%d")
            self._sent = {day: self._sent.get(day, 0) + count,
                          day + _MANUAL: self._sent.get(day + _MANUAL, 0) + count}
            self._save_sent()

    def site_limit_until(self) -> float:
        """When Freelancehunt's own daily cap lifts; 0 or the past when it does not hold."""
        return self._site_until

    def _load_site_limit(self) -> tuple[float, str]:
        try:
            data = json.loads(self._site_file.read_text(encoding="utf-8"))
            return float(data["until"]), str(data["message"])
        except (OSError, ValueError, KeyError, TypeError):
            return 0.0, ""

    def _remember_site_limit(self, exc: BidSubmitError) -> None:
        self._site_until, self._site_message = exc.until, str(exc)
        try:
            self._site_file.write_text(json.dumps({"until": exc.until, "message": str(exc)}), encoding="utf-8")
        except OSError:
            log.warning("could not save the site limit to %s", self._site_file)

    def _load_sent(self) -> dict[str, int]:
        try:
            data = json.loads(self._counter.read_text(encoding="utf-8"))
            return {str(day): int(count) for day, count in data.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def _save_sent(self) -> None:
        try:
            self._counter.write_text(json.dumps(self._sent), encoding="utf-8")
        except OSError:
            log.warning("could not save the daily bid counter to %s", self._counter)

    async def submit(self, order: BidOrder, *, dry_run_screenshot: Path | None = None,
                     daily_limit: int | None = None, manual: bool = False) -> None:
        """Fill in and send the bid form. With dry_run_screenshot the form is
        filled and photographed, but not sent. daily_limit overrides the
        default cap for this call (the owner's own setting from the bot).
        manual: the owner pressed a button; counted apart, inside the same limit."""
        limit = self._daily_limit if daily_limit is None else daily_limit
        problem = order_problem(order)
        if problem:
            raise BidSubmitError("gap", problem)
        async with self._lock:
            day = time.strftime("%Y-%m-%d")
            if dry_run_screenshot is None and self._sent.get(day, 0) >= limit:
                raise BidSubmitError("limit", f"Достигнут дневной лимит автооткликов ({limit}).")
            if self.remote_busy():
                raise BidSubmitError("session", _REMOTE_BUSY)
            if dry_run_screenshot is None and time.time() < self._site_until:
                raise BidSubmitError("site_limit", self._site_message, self._site_until)
            if not self.signed_in():
                raise BidSubmitError("session", "Браузер ещё не вошёл в Freelancehunt.")
            try:
                await self._run(order, dry_run_screenshot)
            except BidSubmitError as exc:
                if exc.reason == "site_limit":
                    self._remember_site_limit(exc)
                raise
            if dry_run_screenshot is None:
                self._sent = {day: self._sent.get(day, 0) + 1,
                              day + _MANUAL: self._sent.get(day + _MANUAL, 0) + int(manual)}
                self._save_sent()

    async def check_session(self, *, background: bool = False) -> str:
        """Inspect the visible tab without reloading it or starting a new browser."""
        from patchright.async_api import Error as PatchrightError

        async with self._lock:
            if self.remote_busy():
                return "браузер для проверки ещё открыт."
            session = self._session
            if (session is None or session.page.is_closed() or session.display.returncode is not None
                    or self.reset_requested() or self.vpn_token or (background and self.needs_login())):
                return "Открой браузер и войди в Freelancehunt."
            page = session.page
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=8000)
                await self._check_page(page)
                # A public project page or a database file alone does not establish a login.
                signed = await page.locator(
                    'a[href*="/logout"], form[action*="/logout"], a[href^="/my/"], a[href^="https://freelancehunt.com/my/"], ' + BID_FORM).count()
                if not signed:
                    return "Не вижу признаков входа. Открой свой профиль в этой вкладке и нажми «Готово»."
            except BidSubmitError as exc:
                return str(exc)
            except PatchrightError:
                return "Страница ещё загружается. Дождись загрузки и нажми «Готово»."
            self._login.unlink(missing_ok=True)
            session.verified_url = page.url
            return ""

    # --- The remote screen ---

    def remote_password(self) -> str | None:
        """The open remote screen's password, None when it is closed."""
        return self._remote.password if self._remote is not None else None

    def remote_busy(self) -> bool:
        return self._remote is not None and not self._remote.observing

    async def resume_remote(self) -> bool:
        """Hand control back to the bot without touching the live VNC connection."""
        async with self._lock, self._screen_lock:
            remote = self._remote
            if remote is None or remote.observing:
                return False
            if remote.prefill is not None:
                with contextlib.suppress(Exception):
                    await remote.prefill.detach()
                remote.prefill = None
            remote.observing = True
            return True

    async def open_remote(self, bids: list[dict] | None = None, *, vpn_token: str | None = None) -> str:
        """Share the existing window temporarily. Initially pause the bot for manual interaction."""
        async with self._lock, self._screen_lock:
            if vpn_token and vpn_token != self.vpn_token:
                raise BidSubmitError("session", "Запрос VPN устарел.")
            if self._remote is not None:
                if vpn_token:
                    page = await self._raw_page()
                    await vpn.open_settings(page)
                    await page.bring_to_front()
                    self._remote.observing = False
                return self._remote.password
            password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
            remote = _Remote(password, [], None)
            try:
                page = await self._raw_page() if vpn_token else await self._page()
                if self.needs_login():
                    bids = None
                if vpn_token:
                    await vpn.open_settings(page)
                elif bids:
                    remote.prefill = await page.context.new_cdp_session(page)
                    await remote.prefill.send("Page.enable")
                    await remote.prefill.send("Page.addScriptToEvaluateOnNewDocument", {
                        "source": prefill_script(bids), "worldName": "queue-helper"})
                # If the site is asking the owner to sign in, share that exact page.
                if not vpn_token:
                    on_site = _on_site(page.url)
                    keep = on_site and (self.needs_login() or "/login" in page.url or await _challenge(page))
                    if not keep and (bids or not on_site):
                        await page.goto(bids[0]["url"] if bids else CHECK_URL, wait_until="commit")
                await page.bring_to_front()
                fd, secret = tempfile.mkstemp(prefix="vnc-")
                try:
                    with os.fdopen(fd, "w") as file:
                        file.write(password + "\n")
                    remote.helpers.append(await _spawn("x11vnc", "-display", self._display, "-rfbport", "5900",
                                                       "-localhost", "-forever", "-shared", "-quiet",
                                                       "-passwdfile", f"rm:{secret}"))
                    remote.helpers.append(await _spawn("websockify", "--web", _NOVNC, f"0.0.0.0:{REMOTE_PORT}",
                                                       "localhost:5900"))
                    await asyncio.sleep(1)
                    if any(proc.returncode is not None for proc in remote.helpers) or Path(secret).exists():
                        raise RuntimeError("remote screen did not start")
                finally:
                    Path(secret).unlink(missing_ok=True)
            except BaseException as exc:
                await self._disconnect(remote)
                if isinstance(exc, BidSubmitError) or not isinstance(exc, Exception):
                    raise
                if self._session and self._session.connected and vpn.proxy_error(exc):
                    await self._vpn_failed()
                log.exception("could not open the remote screen")
                raise BidSubmitError("failed", "Не получилось открыть браузер на сервере.") from None
            self._remote = remote
            log.info("remote screen opened for %s min", REMOTE_MINUTES)
            return password

    async def _disconnect(self, remote: _Remote) -> None:
        for proc in reversed(remote.helpers):
            await _stop(proc, 5)
        if remote.prefill is not None:
            with contextlib.suppress(Exception):
                await remote.prefill.detach()

    async def close_remote(self, *, password: str | None = None) -> bool:
        """Revoke a link, ignoring stale timers from a previous visit."""
        async with self._screen_lock:
            if self._remote is None or (password is not None and password != self._remote.password):
                return False
            await self._disconnect(self._remote)
            self._remote = None
            log.info("remote access closed, browser session retained")
            return True

    async def shutdown(self) -> None:
        await self.close_remote()
        async with self._lock:
            if self._session:
                await self._session.resources.aclose()
                self._session = None

    async def watch_frame(self) -> bytes | None:
        """Observe the running tab without opening a page, taking control or blocking submissions."""
        from patchright.async_api import Error as PatchrightError

        self._watch_until = time.monotonic() + 3
        session = self._session
        if session is None or session.page.is_closed() or self._capture_lock.locked():
            return None
        async with self._capture_lock:
            try:
                return await session.page.screenshot(type="jpeg", quality=72, timeout=2500)
            except PatchrightError:
                return None  # The tab may be navigating between projects.

    async def prepare_browser(self) -> None:
        """Prepare Chrome without navigating to a project."""
        async with self._lock:
            await self._page()

    async def choose_vpn(self, token: str, *, direct: bool) -> bool:
        """Only the current prompt may change the next Chrome session."""
        async with self._lock:
            if not token or token != self.vpn_token:
                return False
            if direct:
                await self.close_remote()
                if self._session:
                    await self._session.resources.aclose()
                    self._session = None
                await self._raw_page(direct=True)
                self.vpn_token = None
            else:
                self.vpn_token = None
                await self._page()
                if self._remote:
                    self._remote.observing = True
            return True

    async def _page(self) -> "Page":
        if self.vpn_token:
            raise BidSubmitError("session", vpn.VPN_ERROR)
        page = await self._raw_page()
        session = self._session
        if os.getenv("FH_BROWSER_VPN") != "fr" or session.direct:
            return page
        if session.connected and await vpn.active(page.context):
            return page
        session.connected = await vpn.connect(page.context, self._profile)
        if not session.connected:
            await self._vpn_failed()
        if page.url in (vpn.POPUP, "chrome://extensions/"):
            await page.goto("about:blank")
        await page.bring_to_front()
        return page

    async def _vpn_failed(self) -> None:
        if self._session:
            self._session.connected = False
        if self._vpn_notice and not self.vpn_token:
            self.vpn_token = secrets.token_hex(8)
            try:
                await self._vpn_notice(self.vpn_token)
            except Exception:
                self.vpn_token = None
                log.warning("could not deliver the VPN notice")
        raise BidSubmitError("session", vpn.VPN_ERROR)

    async def _raw_page(self, *, direct: bool = False) -> "Page":
        """One private display, Chrome process and tab for all work under self._lock."""
        from patchright.async_api import async_playwright

        current = self._session
        if current:
            if current.display.returncode is None and not current.page.is_closed():
                return current.page
            self._session = None
            await current.resources.aclose()
        self._clear_stale_lock()
        async with contextlib.AsyncExitStack() as stack:
            display = await _spawn("Xvfb", self._display, "-screen", "0", "1280x900x24", "-nolisten", "tcp")
            stack.push_async_callback(_stop, display, 5)
            await asyncio.sleep(1)
            if display.returncode is not None:
                raise RuntimeError("private virtual display did not start")
            playwright = await stack.enter_async_context(async_playwright())
            direct = direct or os.getenv("FH_BROWSER_VPN") == "off"
            context = await launch(playwright, self._profile, self._display, direct=direct)
            stack.push_async_callback(context.close)
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(30_000)
            await self._reset_once(page)
            self._session = _Session(display, page, stack.pop_all(), direct=direct)
            return page

    def _clear_stale_lock(self) -> None:
        # The previous Chrome ran in another container (the sign-in helper or
        # an older bot), so its lock is stale; this process holds self._lock.
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            (self._profile / name).unlink(missing_ok=True)

    async def _run(self, order: BidOrder, dry_run_screenshot: Path | None) -> None:
        await self._browse(lambda page: self._fill_and_send(page, order, dry_run_screenshot), order.url)

    async def _browse(self, work, url: str) -> None:
        from patchright.async_api import Error as PatchrightError

        try:
            page = await self._page()
        except (OSError, RuntimeError, asyncio.TimeoutError, PatchrightError) as exc:
            log.warning("Chrome startup failed: %s", exc)
            raise BidSubmitError("failed", "Не получилось открыть браузер на сервере.") from None
        try:
            await work(page)
        except BidSubmitError:
            await self._keep_screenshot(page)
            raise
        except PatchrightError as exc:
            await self._keep_screenshot(page)
            if self._session and self._session.connected and vpn.proxy_error(exc):
                await self._vpn_failed()
            log.warning("browser failed on %s: %s", url, exc)
            raise BidSubmitError("failed", "Браузер не смог заполнить форму ставки.") from None

    async def _keep_screenshot(self, page) -> None:
        with contextlib.suppress(Exception):
            await page.screenshot(path=str(self._profile.parent / "last_error.png"))

    async def _check_page(self, page, response=None) -> None:
        for attempt in range(2):
            if not _on_site(page.url):
                raise BidSubmitError("session", "Открой Freelancehunt в этой вкладке и войди в свой аккаунт.")
            if not ((response and response.headers.get("cf-mitigated") == "challenge") or await _challenge(page)):
                break
            if attempt:
                raise BidSubmitError("session", CLOUDFLARE_CHECK)
            # Leave the tab alone. The initial HTTP response is stale after the wait.
            await asyncio.sleep(CLOUDFLARE_RECHECK_SECONDS)
            response = None
        if response and response.status in (403, 503):
            raise BidSubmitError("session", f"Сайт вернул HTTP {response.status}. Проверь открытую вкладку.")
        if "/login" in page.url or await page.locator("input[type=password]:visible").count():
            raise BidSubmitError("session", "Нужен вход в Freelancehunt.")

    async def _open(self, page, url: str):
        # Consume this once. The normal confirmation after submitting still uses a fresh page.
        verified = self._session.verified_url if self._session else ""
        if self._session:
            self._session.verified_url = ""
        response = None
        if not (verified == url == page.url):
            response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await self._check_page(page, response)
        form = page.locator(BID_FORM).first
        try:
            await form.wait_for(state="attached", timeout=15_000)
        except Exception:
            return None
        return form

    async def _open_form_panel(self, page) -> None:
        """The form is a side panel that slides in after the page's "Сделать
        ставку" button is pressed."""
        for button in await page.get_by_role("button", name="Сделать ставку").all():
            if await button.is_visible() and await button.evaluate("b => !b.closest('form')"):
                await button.click()
                break
        await page.wait_for_function(
            "s => { const r = document.querySelector(s).getBoundingClientRect();"
            " return r.left >= 0 && r.right <= window.innerWidth + 1 }", arg=BID_FORM, timeout=10_000)

    async def _site_limit(self, page) -> BidSubmitError | None:
        try:
            notice = page.get_by_text(_SITE_LIMIT_RE).first
            if not await notice.count():
                return None
            return site_limit(await notice.inner_text())
        except Exception:
            return None

    async def _fill_and_send(self, page, order: BidOrder, dry_run_screenshot: Path | None) -> None:
        form = await self._open(page, order.url)
        limit = await self._site_limit(page)
        if limit is not None and dry_run_screenshot is None:
            raise limit
        if form is None:
            raise BidSubmitError("unavailable", "На странице нет формы ставки: проект закрыт или ставка уже есть.")
        currency = (await form.locator("label:has(input[name=amount]) .input-append").inner_text()).strip().upper()
        amount = form_amount(order, currency)
        await self._open_form_panel(page)
        await form.locator("textarea[name=comment]").fill(order.comment)
        await form.locator("input[name=amount]").fill(_plain(amount))
        await form.locator("input[name=days_to_deliver]").fill(str(order.days))
        if time.monotonic() < self._watch_until:
            # Leave the filled form on screen for at least one viewer refresh.
            await asyncio.sleep(1.2)
        # The site may clear or reject a field: never press "send" on an empty one.
        for selector in ("textarea[name=comment]", "input[name=amount]", "input[name=days_to_deliver]"):
            if not (await form.locator(selector).input_value()).strip():
                raise BidSubmitError("failed", "Форма отклика заполнилась не полностью, отправку отменил.")
        if dry_run_screenshot is not None:
            await page.screenshot(path=str(dry_run_screenshot))
            log.info("dry run: bid form filled for %s (%s %s, %s days)", order.url, _plain(amount), currency, order.days)
            return
        if order.published_ts is not None and not can_bid(order.published_ts):
            raise BidSubmitError("expired", "Проекту больше 72 часов.")
        await form.locator("button[type=submit]").click()
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=30_000)
        await self._check_page(page)
        errors = await page.locator(BID_FORM).locator("[class*=error], [class*=invalid]").all_inner_texts()
        errors = [" ".join(text.split()) for text in errors if text.strip()]
        # The form is replaced by the placed bid; a form that is still there means it was not accepted.
        if await self._open(page, order.url) is not None:
            raise BidSubmitError("rejected", "Freelancehunt не принял ставку" + (": " + "; ".join(errors) if errors else "."))
        log.info("bid placed on %s: %s %s, %s days", order.url, _plain(amount), currency, order.days)
