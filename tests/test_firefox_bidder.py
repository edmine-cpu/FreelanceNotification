import asyncio
import time
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, call, patch

from app.browser import BidOrder, BidSubmitError, CLOUDFLARE_CHECK
from app.browser.freelancehunt import _Remote
from app.browser.firefox import FirefoxBidder
from app.telegram import bid_queue


class FirefoxBidderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.bidder = FirefoxBidder(root / "profile", socket_dir=root, source=Mock())
        self.order = BidOrder("https://freelancehunt.com/project/example/42.html",
                              "Проверка заполнения формы на локальном макете.", Decimal("350"), "USD", 3,
                              published_ts=int(time.time()))

    async def test_only_explicit_check_can_confirm_the_open_tab(self):
        with patch.object(self.bidder, "_request", AsyncMock(return_value={"state": "signed"})) as request:
            self.assertFalse(self.bidder.signed_in())
            self.assertTrue(await self.bidder.check_session(background=True))
            request.assert_not_awaited()
            self.assertFalse(self.bidder.signed_in())
            self.assertEqual(await self.bidder.check_session(), "")
            request.assert_awaited_once_with("status")
            self.assertTrue(self.bidder.signed_in())

    @patch("app.browser.firefox.asyncio.sleep")
    async def test_challenge_revokes_confirmation_until_owner_checks_again(self, sleep):
        with patch.object(self.bidder, "_request", AsyncMock(return_value={"state": "signed"})) as request:
            self.assertEqual(await self.bidder.check_session(), "")
            request.return_value = {"state": "challenge"}
            self.assertEqual(await self.bidder.check_session(), CLOUDFLARE_CHECK)
            sleep.assert_awaited_once_with(60)
            self.assertFalse(self.bidder.signed_in())
            request.reset_mock()
            request.return_value = {"state": "signed"}
            self.assertTrue(await self.bidder.check_session(background=True))
            request.assert_not_awaited()
            self.assertFalse(self.bidder.signed_in())
            self.assertEqual(await self.bidder.check_session(), "")
            self.assertTrue(self.bidder.signed_in())

    async def test_unverified_tab_never_releases_the_queue(self):
        for state in ("outside", "login", "unknown", "unavailable"):
            with self.subTest(state=state), patch.object(self.bidder, "_request", AsyncMock()) as request:
                request.return_value = {"state": "signed"}
                self.assertEqual(await self.bidder.check_session(), "")
                request.return_value = {"state": state}
                self.assertTrue(await self.bidder.check_session())
                self.assertFalse(self.bidder.signed_in())

    async def test_missing_socket_does_not_start_another_browser(self):
        with patch.object(self.bidder, "_raw_page", AsyncMock()) as raw_page, \
                patch("app.browser.freelancehunt.launch", AsyncMock()) as launch:
            with self.assertRaises(BidSubmitError):
                await self.bidder._request("status")
            self.assertFalse(self.bidder.signed_in())
            raw_page.assert_not_awaited()
            launch.assert_not_awaited()

    async def test_shutdown_leaves_the_owners_browser_running(self):
        with patch.object(self.bidder, "_request", AsyncMock(return_value={"state": "signed"})) as request, \
                patch("app.browser.freelancehunt._stop", AsyncMock()) as stop:
            self.assertEqual(await self.bidder.check_session(), "")
            request.reset_mock()
            await self.bidder.shutdown()
            request.assert_not_awaited()
            stop.assert_not_awaited()

    async def test_failed_done_keeps_the_same_screen_paused_and_retry_releases_it(self):
        self.bidder._remote = _Remote("password", [], None)
        request = AsyncMock(side_effect=[{"state": "challenge"}, {"state": "challenge"}, {"state": "signed"}])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep"):
            self.assertTrue(await self.bidder.resume_remote())
            self.assertTrue(self.bidder.remote_busy())
            self.assertEqual(await self.bidder.check_session(), CLOUDFLARE_CHECK)
            self.assertTrue(self.bidder.remote_busy())
            self.assertEqual(await self.bidder.check_session(), "")
            self.assertFalse(self.bidder.remote_busy())
            self.assertEqual(await self.bidder.open_remote(), "password")
            self.assertTrue(self.bidder.remote_busy())
            self.assertFalse(self.bidder.signed_in())

    async def test_timeout_never_confirms_or_drains(self):
        self.bidder._remote = _Remote("password", [], None)
        with patch.object(self.bidder, "_request", AsyncMock()) as request, \
                patch.object(bid_queue, "REMOTE_MINUTES", 0), patch.object(bid_queue, "resume") as resume:
            await bid_queue._close_on_time(AsyncMock(), 1, "password", 7, bidder=self.bidder)
            resume.assert_not_awaited()
            request.assert_awaited_once_with("unshare", key="password")
            self.assertFalse(self.bidder.signed_in())

    async def test_navigation_to_challenge_stops_before_fill(self):
        self.bidder._confirmed = True
        request = AsyncMock(side_effect=[{"state": "opened"}, {"state": "challenge"}, {"state": "challenge"}])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep") as sleep:
            with self.assertRaisesRegex(BidSubmitError, "Cloudflare"):
                await self.bidder.submit(self.order)
        self.assertFalse(self.bidder.signed_in())
        self.assertEqual(sleep.await_args_list, [call(.5), call(60)])
        self.assertEqual([c.args[0] for c in request.await_args_list], ["open", "status", "status"])

    async def test_short_challenge_resumes_only_after_passive_recheck(self):
        signed = {"state": "signed", "project": "42.html", "currency": "USD"}
        normal = [{"state": "opened"}, signed, {"state": "filled"}, {"state": "clicked"}]
        ops = ["open", "status", "fill", "submit"]
        for index, op in enumerate(ops):
            with self.subTest(op=op):
                self.bidder._confirmed = True
                self.bidder._source.has_my_bid = AsyncMock(return_value=False)
                responses = iter(normal[:index] + [{"state": "challenge"}, signed] + normal)
                events = []

                async def request(operation, **kwargs):
                    events.append(operation)
                    result = next(responses)
                    if result["state"] == "clicked":
                        self.bidder._source.has_my_bid.return_value = True
                    return result

                async def sleep(seconds):
                    if seconds == 60:
                        self.assertTrue(self.bidder._lock.locked())
                        self.assertTrue(self.bidder.signed_in())
                        events.append("wait")

                with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep", sleep):
                    await self.bidder.submit(self.order)
                self.assertEqual(events, ops[:index + 1] + ["wait", "status"] + ops)
                self.assertTrue(self.bidder.signed_in())
                self.assertEqual(self.bidder.sent_today(), index + 1)

    async def test_changed_project_or_login_after_wait_stops_before_fill(self):
        for state in ({"state": "signed", "project": "43.html"}, {"state": "login"}, {"state": "outside"}):
            self.bidder._confirmed = True
            request = AsyncMock(side_effect=[{"state": "opened"}, {"state": "challenge"}, state])
            with self.subTest(state=state), patch.object(self.bidder, "_request", request), \
                    patch("app.browser.firefox.asyncio.sleep"):
                with self.assertRaises(BidSubmitError) as error:
                    await self.bidder.submit(self.order)
                self.assertNotEqual(str(error.exception), CLOUDFLARE_CHECK)
                self.assertFalse(self.bidder.signed_in())
                self.assertEqual(request.await_args_list[-1], call("status"))

    async def test_next_project_waits_for_previous_bid_to_finish_loading(self):
        self.bidder._confirmed = True
        self.bidder._source.has_my_bid = AsyncMock(side_effect=[False, True, False, True])
        second = BidOrder(self.order.url.replace("42.html", "43.html"), self.order.comment,
                          self.order.amount, self.order.currency, self.order.days, published_ts=int(time.time()))
        request = AsyncMock(side_effect=[
            {"state": "opened"}, {"state": "signed", "project": "42.html", "currency": "USD"},
            {"state": "filled"}, {"state": "clicked"},
            {"state": "loading"}, {"state": "loading"}, {"state": "opened"}, {"state": "loading"},
            {"state": "signed", "project": "43.html", "currency": "USD"},
            {"state": "filled"}, {"state": "clicked"}])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep", AsyncMock()):
            await self.bidder.submit(self.order)
            await self.bidder.submit(second)
        self.assertEqual([c.kwargs["project"] for c in request.await_args_list if c.args == ("submit",)],
                         ["42.html", "43.html"])
        self.assertEqual(self.bidder.sent_today(), 2)

    async def test_loading_during_challenge_recheck_waits_for_sign_in(self):
        request = AsyncMock(side_effect=[{"state": "loading"}, {"state": "challenge"},
                                         {"state": "loading"}, {"state": "signed"}])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep") as sleep:
            self.assertEqual(await self.bidder.check_session(), "")
        self.assertEqual(sleep.await_args_list, [call(.5), call(60), call(.5)])
        self.assertEqual(request.await_args_list, [call("status")] * 4)
        self.assertTrue(self.bidder.signed_in())

    async def test_slow_page_does_not_claim_login_failed_or_retry_submit(self):
        from app.telegram import formatting
        request = AsyncMock(return_value={"state": "loading"})
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox._LOAD_SECONDS", 0):
            text = formatting.resume_failed(await self.bidder.check_session())
            self.assertIn("загружается", text)
            self.assertNotIn("Вход ещё не работает", text)
            with self.assertRaises(ValueError):
                await self.bidder._ready("submit")
            request.assert_awaited_once_with("status")

    async def test_missing_form_deadline_includes_slow_status_round_trip(self):
        self.bidder._confirmed = True
        async def slow():
            await asyncio.Event().wait()

        replies = iter([{"state": "opened"}, {"state": "signed", "project": "42.html"}, None])
        async def request(op, **kwargs):
            return next(replies) or await slow()

        with patch.object(self.bidder, "_request", AsyncMock(side_effect=request)) as calls, \
                patch("app.browser.firefox.asyncio.sleep", AsyncMock()), patch("app.browser.firefox._FORM_SECONDS", .01):
            with self.assertRaises(BidSubmitError) as error:
                await asyncio.wait_for(self.bidder.submit(self.order), 1)
        self.assertEqual(error.exception.reason, "unavailable")
        self.assertTrue(self.bidder.signed_in())
        self.assertEqual([c.args[0] for c in calls.await_args_list], ["open", "status", "status"])

    async def test_form_has_to_match_and_api_confirms_a_single_click(self):
        self.bidder._confirmed = True
        self.bidder._source.has_my_bid = AsyncMock(side_effect=[False, True])
        request = AsyncMock(side_effect=[
            {"state": "opened"}, {"state": "loading"}, {"state": "signed", "project": "42.html", "currency": "USD"},
            {"state": "filled"}, {"state": "clicked"}])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep", AsyncMock()):
            await self.bidder.submit(self.order)
        calls = request.await_args_list
        self.assertEqual([call.args[0] for call in calls], ["open", "status", "status", "fill", "submit"])
        self.assertEqual(calls[-2].kwargs["values"], [self.order.comment, "350", "3"])
        self.assertEqual(calls[-2].kwargs["key"], calls[-1].kwargs["key"])
        self.assertEqual(self.bidder.sent_today(), 1)

    async def test_lost_reply_is_not_replayed_or_counted(self):
        self.bidder._confirmed = True
        self.bidder._source.has_my_bid = AsyncMock(return_value=False)
        request = AsyncMock(side_effect=[
            {"state": "opened"}, {"state": "signed", "project": "42.html", "currency": "USD"},
            {"state": "filled"}, BidSubmitError("session", "no reply")])
        with patch.object(self.bidder, "_request", request), patch("app.browser.firefox.asyncio.sleep", AsyncMock()):
            with self.assertRaisesRegex(BidSubmitError, "подтвердить отправку"):
                await self.bidder.submit(self.order)
        self.assertEqual([call.args[0] for call in request.await_args_list].count("submit"), 1)
        self.assertEqual(self.bidder.sent_today(), 0)
        self.assertFalse(self.bidder.signed_in())
