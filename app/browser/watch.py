"""Owner-only Telegram Mini App. Reads the current tab and provides no input channel."""

import time
from pathlib import Path

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from app.ai.policy import ai_allowed
from app.browser.freelancehunt import BrowserBidder

_NO_CACHE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def _owner(token: str, raw: str) -> bool:
    try:
        data = safe_parse_webapp_init_data(token, raw)
    except ValueError:
        return False
    return (data.user is not None and ai_allowed(data.user.id)
            and -30 <= time.time() - data.auth_date.timestamp() <= 3600)


def watch_app(bidder: BrowserBidder, token: str) -> web.Application:
    async def watch(request):
        return web.FileResponse(Path(__file__).with_name("watch.html"), headers=_NO_CACHE)

    async def frame(request):
        # The menu URL contains neither credentials nor a VNC password.
        raw = await request.read()
        if not _owner(token, raw.decode("utf-8", errors="replace")):
            raise web.HTTPForbidden(headers=_NO_CACHE)
        image = await bidder.watch_frame()
        if image is None:
            return web.Response(status=204, headers=_NO_CACHE)
        return web.Response(body=image, content_type="image/jpeg", headers=_NO_CACHE)

    app = web.Application(client_max_size=16_384)
    app.router.add_get("/watch", watch)
    app.router.add_post("/watch/frame", frame)
    return app


async def serve_watch(bidder: BrowserBidder, token: str) -> web.AppRunner:
    runner = web.AppRunner(watch_app(bidder, token), access_log=None, shutdown_timeout=2)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 6081).start()
    return runner
