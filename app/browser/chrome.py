"""Google Chrome Stable with the signed-in profile on the private X display."""

import os
from pathlib import Path

from playwright.async_api import BrowserContext, Playwright


async def launch(playwright: Playwright, profile: Path, display: str) -> BrowserContext:
    return await playwright.chromium.launch_persistent_context(
        str(profile), channel="chrome", headless=False, no_viewport=True,
        env={**os.environ, "DISPLAY": display}, locale="ru-RU", timezone_id="Europe/Kyiv",
        args=["--password-store=basic", "--window-position=0,0", "--window-size=1280,900"],
    )
