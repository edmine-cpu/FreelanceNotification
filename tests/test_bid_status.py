import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import httpx

from app.projects import Project
from app.source import FreelancehuntSource
from app.telegram.bid_status import bid_placed


def bid(project_id, status="active", published="2026-12-16T10:00:00+02:00"):
    return {"id": 1, "type": "bid", "attributes": {"status": status, "published_at": published,
                                                   "project": {"id": project_id}}}


def page(items, next_page=True):
    return {"data": items, "links": {"next": "https://x/next"} if next_page else {}}


class HasMyBidTests(unittest.IsolatedAsyncioTestCase):
    async def source(self, pages):
        self.requests = []

        def handler(request):
            self.requests.append(request)
            number = int(request.url.params.get("page[number]", "1"))
            return httpx.Response(200, json=pages[number - 1])

        source = FreelancehuntSource(token="t", categories=[])
        await source._client.aclose()
        source._client = httpx.AsyncClient(base_url="https://api", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(source.aclose)
        return source

    async def test_finds_bid_and_ignores_withdrawn(self):
        source = await self.source([page([bid(1669637), bid(1669528, "revoked")], next_page=False)])
        self.assertTrue(await source.has_my_bid("1669637"))
        self.assertFalse(await source.has_my_bid("1669528"))

    async def test_reads_back_to_publication_then_stops(self):
        old = "2026-12-01T10:00:00+02:00"
        source = await self.source([page([bid(5)]), page([bid(4, published=old)]), page([bid(3, published=old)])])
        # Published between the second page's bids and the first page's.
        published = int(datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp())
        self.assertTrue(await source.has_my_bid("4", published))
        self.assertEqual(len(self.requests), 2)
        # Cached: a second card covered by the same read makes no request.
        self.assertFalse(await source.has_my_bid("9", published))
        self.assertEqual(len(self.requests), 2)


class BidPlacedTests(unittest.IsolatedAsyncioTestCase):
    project = Project("7", "https://freelancehunt.com/project/x/7.html", "CRM", "", "", "", "", 100)

    async def test_marked_in_bot_needs_no_request(self):
        store, source = Mock(bid_sent=Mock(return_value=True)), Mock(has_my_bid=AsyncMock())
        self.assertTrue(await bid_placed(store, source, 1, self.project))
        source.has_my_bid.assert_not_awaited()

    async def test_bid_on_site_is_marked_in_bot(self):
        store, source = Mock(bid_sent=Mock(return_value=False)), Mock(has_my_bid=AsyncMock(return_value=True))
        self.assertTrue(await bid_placed(store, source, 1, self.project))
        source.has_my_bid.assert_awaited_once_with("7", 100)
        store.mark_bid_sent.assert_called_once_with(1, "7")

    async def test_api_failure_falls_back_to_bot_state(self):
        store = Mock(bid_sent=Mock(return_value=False))
        source = Mock(has_my_bid=AsyncMock(side_effect=httpx.ConnectError("down")))
        self.assertFalse(await bid_placed(store, source, 1, self.project))
        store.mark_bid_sent.assert_not_called()


class BidLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_project_counts_as_closed_and_parses_bid_count(self):
        from app.config import build_category
        from app.source.freelancehunt import _to_project

        def handler(request):
            return httpx.Response(200, json={"data": {"attributes": {"bid_count": 200, "status": {"id": 11}}}})
        source = FreelancehuntSource(token="t", categories=[])
        await source._client.aclose()
        source._client = httpx.AsyncClient(base_url="https://api", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(source.aclose)
        self.assertEqual(await source.project_status("1"), 0)
        item = {"id": 5, "attributes": {"name": "Бот", "bid_count": 200}}
        parsed = _to_project(item, build_category(180))
        self.assertEqual(parsed.bid_count, 200)
        self.assertTrue(parsed.bids_full)
        self.assertFalse(Project.from_dict({"id": "1"}).bids_full)

    async def test_open_check_uses_live_count(self):
        from dataclasses import replace
        from app.telegram.bid_status import bids_full_now
        stored = BidPlacedTests.project
        live = replace(stored, bid_count=200)
        self.assertTrue(await bids_full_now(Mock(fetch_project=AsyncMock(return_value=live)), stored))
        failing = Mock(fetch_project=AsyncMock(side_effect=httpx.ConnectError("down")))
        self.assertFalse(await bids_full_now(failing, stored))


class MenuButtonTests(unittest.TestCase):
    def test_owner_buttons(self):
        from app.config import build_category
        from app.telegram import keyboards

        def callbacks(markup):
            return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
        self.assertIn("todo:0", callbacks(keyboards.start_menu_keyboard([build_category(180)], ai_enabled=True)))
        self.assertNotIn("todo:0", callbacks(keyboards.start_menu_keyboard([build_category(180)])))
        detail = callbacks(keyboards.project_detail_keyboard(BidPlacedTests.project, ai_enabled=True, can_submit=True))
        self.assertIn("genplace:7", detail)
        self.assertIn("gen:7", detail)
        # Without a signed-in browser there is nothing to send with: only the draft is offered.
        self.assertNotIn("genplace:7", callbacks(keyboards.project_detail_keyboard(BidPlacedTests.project, ai_enabled=True)))
        self.assertNotIn("genplace:7", callbacks(keyboards.project_detail_keyboard(
            BidPlacedTests.project, ai_enabled=True, bid_placed=True, can_submit=True)))
        card = callbacks(keyboards.project_card_keyboard(BidPlacedTests.project, "t2", can_bid=True, can_submit=True))
        self.assertEqual(card, ["cgenplace:7:t2", "cgen:7:t2", "todo:2", "start"])


if __name__ == "__main__":
    unittest.main()
