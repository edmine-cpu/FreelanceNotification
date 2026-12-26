"""Run Chrome on the caller's virtual display until it closes or we receive SIGTERM."""

import contextlib
import os
import shutil
import signal
import sys

import undetected_chromedriver as uc
from playwright.sync_api import sync_playwright
from selenium.common.exceptions import WebDriverException


def main(profile: str, url: str, *args: str) -> None:
    chrome = shutil.which("chromium")
    if not chrome:
        with sync_playwright() as playwright:
            chrome = playwright.chromium.executable_path
    options = uc.ChromeOptions()
    options.page_load_strategy = "none"
    for arg in ("--password-store=basic", "--disable-dev-shm-usage", "--window-position=0,0", *args):
        options.add_argument(arg)
    driver = uc.Chrome(options=options, user_data_dir=profile, browser_executable_path=chrome,
                       driver_executable_path=shutil.which("chromedriver"))
    try:
        def close_browser(*_):
            # Let Chrome flush the profile before the virtual display is stopped.
            with contextlib.suppress(WebDriverException):
                driver.execute_cdp_cmd("Browser.close", {})

        signal.signal(signal.SIGTERM, close_browser)
        driver.set_window_rect(x=0, y=0, width=1280, height=900)
        driver.get(url)
        print(options.debugger_address, flush=True)
        os.waitpid(driver.browser_pid, 0)
    finally:
        driver.quit()


if __name__ == "__main__":
    main(*sys.argv[1:])
