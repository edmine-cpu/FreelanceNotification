"""Google Chrome Stable with the signed-in profile on the private X display."""

import os
from pathlib import Path

from patchright.async_api import BrowserContext, Playwright


# Patchright ships one Chromium switch list for multiple browsers and platforms.
_SKIP_DEFAULTS = [
    # Edge, macOS and Windows switches absent from Linux Chrome Stable.
    "--disable-edgeupdater", "--edge-skip-compat-layer-relaunch", "--use-mock-keychain",
    "--no-service-autorun", "--do-not-de-elevate",
    # Allow Chrome to install and update the browser extension from its store.
    "--disable-extensions", "--disable-component-update", "--disable-background-networking",
    "--disable-default-apps", "--disable-component-extensions-with-background-pages",
    # Keep Chrome's normal DevTools and software-rendering safeguards.
    "--unsafely-disable-devtools-self-xss-warnings", "--enable-unsafe-swiftshader",
]


async def launch(playwright: Playwright, profile: Path, display: str, *, direct: bool = False) -> BrowserContext:
    return await playwright.chromium.launch_persistent_context(
        str(profile), channel="chrome", headless=False, no_viewport=True,
        env={**os.environ, "DISPLAY": display}, locale="ru-RU", timezone_id="Europe/Kyiv",
        ignore_default_args=[s for s in _SKIP_DEFAULTS if not direct or s != "--disable-extensions"],
        args=["--window-position=0,0", "--window-size=1280,900"],
    )
