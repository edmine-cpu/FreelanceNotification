"""Place a bid on Freelancehunt with the signed-in Chromium profile on the VPS.

The profile is created by hand once (see browser/login). The browser runs with
a window on a virtual screen: Freelancehunt's Cloudflare rejects headless mode.
Only one browser runs at a time, because Chromium locks its profile.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from app.ai.pricing import _STEPS, round_up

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
_CHALLENGE_TITLES = ("один момент", "just a moment", "attention required")
# Key suffix in the daily counter file for bids sent with a button.
_MANUAL = ":manual"


class BidSubmitError(Exception):
    """reason: session, unavailable, rejected, currency, limit, gap or failed."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class BidOrder:
    url: str
    comment: str
    amount: Decimal
    currency: str
    days: int
    # Units of each currency per 1 USD, the same snapshot the price was built from.
    fx: dict[str, str] = field(default_factory=dict)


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


def order_from_bid(url: str, result: dict) -> BidOrder:
    """Only a complete bid becomes an order: every sender goes through here."""
    gap = bid_gap(result)
    if gap:
        raise BidSubmitError("gap", gap)
    quote = result["quote"]
    budget = result.get("budget_quote")
    if budget:
        return BidOrder(url=url, comment=result["rendered"].strip(), amount=Decimal(str(budget["amount"])),
                        currency=str(budget["currency"]).upper(), days=int(budget["days"]),
                        fx=dict(quote.get("fx_snapshot") or {}))
    return BidOrder(
        url=url,
        comment=result["rendered"].strip(),
        amount=Decimal(str(quote["amount"])),
        currency=str(quote["currency"]).upper(),
        days=int(str(quote["deadline"]).split("-")[-1]),
        fx=dict(quote.get("fx_snapshot") or {}),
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


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class BrowserBidder:
    def __init__(self, profile_dir: Path, *, daily_limit: int = 20, display: str = ":99") -> None:
        self._profile = Path(profile_dir)
        self._daily_limit = daily_limit
        self._display = display
        self._lock = asyncio.Lock()
        # Today's count of sent bids; kept next to the profile so a restart
        # does not reset the daily limit.
        self._counter = self._profile.parent / f"{self._profile.name}.sent.json"
        self._sent: dict[str, int] = self._load_sent()

    def signed_in(self) -> bool:
        return (self._profile / "Default" / "Cookies").exists()

    @property
    def daily_limit(self) -> int:
        return self._daily_limit

    def sent_today(self) -> int:
        return self._sent.get(time.strftime("%Y-%m-%d"), 0)

    def manual_today(self) -> int:
        """How many of today's bids the owner sent with a button, not the autopilot."""
        return self._sent.get(time.strftime("%Y-%m-%d") + _MANUAL, 0)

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
            if not self.signed_in():
                raise BidSubmitError("session", "Браузер ещё не вошёл в Freelancehunt.")
            async with self._virtual_display() as display:
                await self._run(order, display, dry_run_screenshot)
            if dry_run_screenshot is None:
                self._sent = {day: self._sent.get(day, 0) + 1,
                              day + _MANUAL: self._sent.get(day + _MANUAL, 0) + int(manual)}
                self._save_sent()

    @contextlib.asynccontextmanager
    async def _virtual_display(self) -> AsyncIterator[str]:
        if os.environ.get("DISPLAY"):
            yield os.environ["DISPLAY"]
            return
        xvfb = await asyncio.create_subprocess_exec(
            "Xvfb", self._display, "-screen", "0", "1280x900x24", "-nolisten", "tcp",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.sleep(1)
            yield self._display
        finally:
            if xvfb.returncode is None:
                xvfb.terminate()
                await xvfb.wait()

    def _clear_stale_lock(self) -> None:
        # The previous Chromium ran in another container (the sign-in helper or
        # an older bot), so its lock is stale; this process holds self._lock.
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            (self._profile / name).unlink(missing_ok=True)

    async def _run(self, order: BidOrder, display: str, dry_run_screenshot: Path | None) -> None:
        from playwright.async_api import Error as PlaywrightError, async_playwright

        self._clear_stale_lock()
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                str(self._profile), headless=False,
                args=["--no-sandbox", "--password-store=basic", "--disable-dev-shm-usage"],
                env={**os.environ, "DISPLAY": display},
                viewport={"width": 1280, "height": 900}, locale="ru-RU", timezone_id="Europe/Kyiv")
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(30_000)
            try:
                await self._fill_and_send(page, order, dry_run_screenshot)
            except BidSubmitError:
                await self._keep_screenshot(page)
                raise
            except PlaywrightError as exc:
                await self._keep_screenshot(page)
                log.warning("browser bid failed for %s: %s", order.url, exc)
                raise BidSubmitError("failed", "Браузер не смог заполнить форму ставки.") from None
            finally:
                await context.close()

    async def _keep_screenshot(self, page) -> None:
        with contextlib.suppress(Exception):
            await page.screenshot(path=str(self._profile.parent / "last_error.png"))

    async def _open(self, page, url: str):
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        title = (await page.title()).lower()
        if (response is not None and response.status in (403, 503)) or any(t in title for t in _CHALLENGE_TITLES):
            raise BidSubmitError("session", "Freelancehunt показал проверку Cloudflare.")
        if "/login" in page.url or await page.locator("input[type=password]").count():
            raise BidSubmitError("session", "Сессия Freelancehunt истекла.")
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

    async def _fill_and_send(self, page, order: BidOrder, dry_run_screenshot: Path | None) -> None:
        form = await self._open(page, order.url)
        if form is None:
            raise BidSubmitError("unavailable", "На странице нет формы ставки: проект закрыт или ставка уже есть.")
        currency = (await form.locator("label:has(input[name=amount]) .input-append").inner_text()).strip().upper()
        amount = form_amount(order, currency)
        await self._open_form_panel(page)
        await form.locator("textarea[name=comment]").fill(order.comment)
        await form.locator("input[name=amount]").fill(_plain(amount))
        await form.locator("input[name=days_to_deliver]").fill(str(order.days))
        # The site may clear or reject a field: never press "send" on an empty one.
        for selector in ("textarea[name=comment]", "input[name=amount]", "input[name=days_to_deliver]"):
            if not (await form.locator(selector).input_value()).strip():
                raise BidSubmitError("failed", "Форма отклика заполнилась не полностью, отправку отменил.")
        if dry_run_screenshot is not None:
            await page.screenshot(path=str(dry_run_screenshot))
            log.info("dry run: bid form filled for %s (%s %s, %s days)", order.url, _plain(amount), currency, order.days)
            return
        await form.locator("button[type=submit]").click()
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=30_000)
        errors = await page.locator(BID_FORM).locator("[class*=error], [class*=invalid]").all_inner_texts()
        errors = [" ".join(text.split()) for text in errors if text.strip()]
        # The form is replaced by the placed bid; a form that is still there means it was not accepted.
        if await self._open(page, order.url) is not None:
            raise BidSubmitError("rejected", "Freelancehunt не принял ставку" + (": " + "; ".join(errors) if errors else "."))
        log.info("bid placed on %s: %s %s, %s days", order.url, _plain(amount), currency, order.days)
