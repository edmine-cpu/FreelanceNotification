"""Connect the installed Planet VPN extension before handing Chrome to the bot."""

import asyncio
from pathlib import Path

from playwright.async_api import BrowserContext, Error, Page

EXTENSION = "hipncndjamdcmphkgngojegjblibadbe"
POPUP = f"chrome-extension://{EXTENSION}/popup.html"
VPN_ERROR = "Planet VPN не подтвердил подключение через Францию. Работа браузера приостановлена."
_PROXY_ACTIVE = """async () => {
    const s = await chrome.proxy.settings.get({});
    return s.levelOfControl === 'controlled_by_this_extension' && s.value.mode === 'fixed_servers';
}"""


def proxy_error(exc: Exception) -> bool:
    return any(code in str(exc) for code in ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                                              "ERR_PROXY_AUTH_REQUESTED", "ERR_NO_SUPPORTED_PROXIES"))


async def active(context: BrowserContext) -> bool:
    """Check the extension's own proxy state before reusing a browser."""
    for worker in context.service_workers:
        if worker.url.startswith(f"chrome-extension://{EXTENSION}/"):
            try:
                return await asyncio.wait_for(worker.evaluate(_PROXY_ACTIVE), 3)
            except (TimeoutError, Error):
                break
    return False


async def open_settings(page: Page) -> None:
    try:
        await page.goto(POPUP, timeout=8000)
    except Error:
        await page.goto("chrome://extensions/", timeout=8000)


async def _connect(page: Page) -> bool:
    def field(name):
        return page.locator(f'[data-test-id="{name}"]')

    try:
        await page.goto(POPUP, timeout=10000)
    except Error:
        # The extension directory can appear just before Chrome registers the popup.
        await asyncio.sleep(2)
        await page.goto(POPUP, timeout=10000)
    consent = field("consent-confirm-button")
    select = field("main-select-country")
    await consent.or_(select).first.wait_for()
    if await consent.is_visible():
        # Opt out of both optional data categories before confirming first run.
        boxes = page.locator('input[type="checkbox"]')
        if await boxes.count() != 2:
            return False
        for box in await boxes.all():
            if await box.is_checked():
                await box.evaluate("box => box.click()")
        if await page.locator("input[type=checkbox]:checked").count():
            return False
        await consent.click()
    await select.wait_for()
    france = field("servers-item-france_free")
    await france.wait_for(state="attached")
    selected = (await field("main-servers-current-country").inner_text()).strip()
    if selected != (await france.inner_text()).strip():
        await select.click()
        await france.click()
    elif await field("main-connect-button--connect").is_visible():
        await field("main-connect-button--connect").click()
    await field("main-status-protected").wait_for(timeout=20000)
    current = (await field("main-servers-current-country").inner_text()).strip()
    return bool(current and current == (await france.inner_text()).strip() and await page.evaluate(_PROXY_ACTIVE))


async def connect(context: BrowserContext, profile: Path) -> bool:
    try:
        async with asyncio.timeout(65):
            # Chrome installs the signed package asynchronously on first launch.
            folder = profile / "Default" / "Extensions" / EXTENSION
            for _ in range(50):
                if folder.is_dir():
                    break
                await asyncio.sleep(.5)
            page = await context.new_page()
            try:
                return await _connect(page)
            finally:
                await page.close()
    except (TimeoutError, Error):
        return False
