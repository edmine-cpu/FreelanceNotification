import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import SecretStr

from app.config import Settings
from app.projects import Project
from app.storage import StateStore
from app.telegram import formatting, keyboards
from app.telegram.handlers import callbacks, commands, ai_actions
from app.ai.policy import AI_OWNER_ID
from app.ai.store import AIStore
from app.telegram.views import projects_page_view, start_view


def settings_for(user_id: int = 11, skill_ids: str = "180") -> Settings:
    return Settings(
        _env_file=None, telegram_bot_token="token", telegram_chat_id=str(user_id),
        freelancehunt_token="token", skill_ids=skill_ids, ai_enabled=False,
    )


def project_for(skill_id: int, project_id: str = "project-1") -> Project:
    return Project(
        id=project_id, url=f"https://example.com/{project_id}", title=project_id,
        budget="", description="Example", relative_time="", absolute_time="",
        published_ts=10, skill_id=skill_id, category_name="Shared source name",
    )


def message_for(text: str = "", user_id: int = 11):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id), from_user=SimpleNamespace(id=user_id),
        text=text, message_id=3, answer=AsyncMock(return_value=SimpleNamespace(message_id=77)),
        reply=AsyncMock(), delete=AsyncMock(), edit_text=AsyncMock(), answer_document=AsyncMock(),
        bot=SimpleNamespace(edit_message_text=AsyncMock(), delete_message=AsyncMock()),
    )


def callback_for(data: str, user_id: int = 11):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=user_id), message=message_for(user_id=user_id),
        answer=AsyncMock(),
    )


def state_for(state=None):
    return SimpleNamespace(
        get_data=AsyncMock(return_value={}), get_state=AsyncMock(return_value=state),
        set_state=AsyncMock(), update_data=AsyncMock(), clear=AsyncMock(),
    )


class PersonalValidationTest(unittest.TestCase):
    def test_portfolio_accepts_web_links_and_clear(self):
        for value in ["https://example.com/my-portfolio?a=1&b=2", "http://behance.net/name", "https://пример.укр/работы"]:
            self.assertEqual(callbacks._validate_portfolio_url(value), value)
        self.assertEqual(callbacks._validate_portfolio_url("-"), "")

    def test_portfolio_rejects_credentials_and_malformed_links(self):
        for value in [
            "", "example.com", "javascript:alert(1)", "https://", "https://user:pass@example.com",
            "https://user@example.com", "https://example.com:99999/", "https://example.com\n/",
            "https://example.com\\@evil.com", "https://bad_host.com/", "https://<bad>.com/",
            "https://example.com/" + "a" * 500,
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                callbacks._validate_portfolio_url(value)

    def test_name_validation_and_html_escaping(self):
        self.assertEqual(callbacks._validate_profile_name("  Анна   Иванова  "), "Анна Иванова")
        self.assertEqual(callbacks._validate_profile_name("-"), "")
        for value in ["", "x" * 81, "ab\x00cd"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                callbacks._validate_profile_name(value)
        rendered = formatting.format_profile({"name": "<b>Анна</b>", "portfolio_url": "https://example.com?a=1&b=2"})
        self.assertIn("&lt;b&gt;Анна&lt;/b&gt;", rendered)
        self.assertIn("a=1&amp;b=2", rendered)

    def test_subscriber_main_screen_has_no_owner_sections(self):
        settings = settings_for().model_copy(update={"skill_ids": ""})
        text, markup = start_view(settings)
        self.assertIn("Категории не выбраны", text)
        self.assertNotIn("Автопилот", text)
        data = {button.callback_data for row in markup.inline_keyboard for button in row}
        self.assertIn(keyboards.CALLBACK_CATEGORIES, data)
        for owner_only in (keyboards.CALLBACK_AUTOPILOT, keyboards.CALLBACK_BIDS, keyboards.CALLBACK_PROFILE, "todo:0"):
            self.assertNotIn(owner_only, data)
        profile = {button.callback_data for row in keyboards.profile_keyboard().inline_keyboard for button in row}
        self.assertNotIn(keyboards.CALLBACK_SYSTEM_PROMPT, profile)
        self.assertNotIn(keyboards.CALLBACK_PROMPT_JSON, profile)

    def test_owner_main_screen_shows_autopilot_and_bids(self):
        text, markup = start_view(settings_for(AI_OWNER_ID).model_copy(update={"ai_user_id": AI_OWNER_ID}))
        self.assertIn("Автопилот", text)
        data = {button.callback_data for row in markup.inline_keyboard for button in row}
        self.assertLessEqual({keyboards.CALLBACK_AUTOPILOT, keyboards.CALLBACK_BIDS, keyboards.CALLBACK_PROFILE,
                              "todo:0", "list:all:0"}, data)

    def test_all_projects_view_hides_removed_categories(self):
        text, markup = projects_page_view([project_for(180, "own"), project_for(99, "removed")], 0, settings_for())
        data = {button.callback_data for row in markup.inline_keyboard for button in row}
        self.assertIn("open:own:a0", data)
        self.assertNotIn("open:removed:a0", data)
        self.assertIn("1 шт.", text)
        self.assertNotIn("removed", text)

    def test_long_category_names_keep_every_menu_within_telegram_limit(self):
        label = ", ".join(["😀" * 80] * 30)
        profile = {"name": "😀" * 80, "portfolio_url": "https://example.com/" + "x" * 480}
        menus = [
            formatting.format_welcome(label), formatting.format_empty_list(label),
            formatting.format_projects_page(label, [project_for(180)], 0, 1, 1),
        ]
        for menu in menus:
            self.assertLessEqual(callbacks._telegram_length(menu), 4096)
            self.assertIn("…", menu)
        screens = [
            formatting.format_profile(profile, owner=True, rules=3500, examples=3, cases=3),
            formatting.format_rules("😀" * 4000),
            formatting.format_report(formatting.COSTS_TITLE, "😀" * 5000),
        ]
        for screen in screens:
            self.assertLessEqual(callbacks._telegram_length(screen), 4096)

    def test_legacy_buttons_open_the_screens_that_replaced_them(self):
        self.assertEqual(keyboards.canonical("settings"), keyboards.CALLBACK_START)
        self.assertEqual(keyboards.canonical("settings:toggle_mute:180"), "cat:mute:180")
        self.assertEqual(keyboards.canonical("settings:remove_category:180"), "cat:del:180")
        self.assertEqual(keyboards.canonical("ai_usage"), keyboards.CALLBACK_BIDS_COSTS)
        for kept in ["gen:42", "genplace:42", "regen:42:v1", "place:42:v1", "sent:42", "show:42", "hide",
                     "list:all:0", "raw:180:1", "todo:0", "start"]:
            self.assertEqual(keyboards.canonical(kept), kept)

    def test_every_callback_fits_telegram_limit(self):
        skill, project = 2147483647, "99999999"
        longest = [f"open:{project}:{keyboards.source_raw(skill, 99)}", f"cgenplace:{project}:{keyboards.source_raw(skill, 99)}",
                   f"ap:cat:{skill}:99", f"cat:ren:{skill}:reset", f"cat:del:{skill}:ok"]
        for data in longest:
            self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(keyboards.source_callback(keyboards.source_raw(180, 2)), "raw:180:2")
        self.assertEqual(keyboards.source_callback(keyboards.source_category(180, 1)), "list:180:1")
        self.assertEqual(keyboards.source_callback(keyboards.source_todo(3)), "todo:3")
        self.assertEqual(keyboards.source_callback("garbage"), "list:all:0")

    def test_failed_atomic_prompt_write_preserves_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompt.md"
            path.write_text("original", encoding="utf-8")
            with patch.object(callbacks.os, "replace", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    callbacks._write_personal_prompt(path, "replacement")
            self.assertEqual(path.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(Path(directory).iterdir()), [path])


class PersonalHandlersTest(unittest.IsolatedAsyncioTestCase):
    async def test_profile_edit_only_changes_current_user(self):
        with tempfile.TemporaryDirectory() as directory:
            first = StateStore(Path(directory) / "first.json")
            second = StateStore(Path(directory) / "second.json")
            await second.set_profile(name="Другой пользователь", portfolio_url="https://other.example.com")
            message = message_for("Моё имя")
            state = state_for(callbacks.SettingsFlow.awaiting_profile_name.state)
            await callbacks.handle_profile_message(message, settings_for(), first, state)
            self.assertEqual((await first.profile())["name"], "Моё имя")
            self.assertEqual((await second.profile())["name"], "Другой пользователь")
            state.clear.assert_awaited_once()
            await callbacks.handle_profile_message(message_for("-"), settings_for(), first, state)
            self.assertEqual((await first.profile())["name"], "")

    async def test_invalid_portfolio_does_not_change_profile(self):
        store = SimpleNamespace(set_profile=AsyncMock(), profile=AsyncMock(return_value={}))
        state = state_for(callbacks.SettingsFlow.awaiting_profile_portfolio.state)
        await callbacks.handle_profile_message(message_for("https://user:password@example.com"), settings_for(), store, state)
        store.set_profile.assert_not_awaited()
        state.clear.assert_not_awaited()

    async def test_prompt_edit_writes_only_injected_path_and_reloads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mine.md"
            other = Path(directory) / "other.md"
            other.write_text("Other prompt", encoding="utf-8")
            generator = Mock()
            state = state_for()
            await callbacks.handle_system_prompt_message(
                message_for("Пиши кратко и по делу.", AI_OWNER_ID), settings_for(AI_OWNER_ID), generator, path, state,
            )
            self.assertEqual(path.read_text(encoding="utf-8").strip(), "Пиши кратко и по делу.")
            self.assertEqual(other.read_text(encoding="utf-8"), "Other prompt")
            generator.reload_prompt.assert_called_once_with()
            state.clear.assert_awaited_once()

    async def test_invalid_prompt_preserves_file_and_edit_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mine.md"
            path.write_text("Original", encoding="utf-8")
            for invalid in [" ", "x" * 3501, "😀" * 1751]:
                with self.subTest(length=len(invalid)):
                    generator = Mock()
                    state = state_for()
                    await callbacks.handle_system_prompt_message(message_for(invalid, AI_OWNER_ID), settings_for(AI_OWNER_ID), generator, path, state)
                    self.assertEqual(path.read_text(encoding="utf-8"), "Original")
                    generator.reload_prompt.assert_not_called()
                    state.clear.assert_not_awaited()

    async def test_rules_screen_fits_one_message_and_escapes_markup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mine.md"
            path.write_text("<my instructions>" + "😀" * 4000, encoding="utf-8")
            callback = callback_for(keyboards.CALLBACK_SYSTEM_PROMPT, AI_OWNER_ID)
            store = SimpleNamespace(profile=AsyncMock(return_value={}))
            await callbacks.handle_profile(callback, settings_for(AI_OWNER_ID), store, state_for(),
                                           system_prompt_path=path)
            text = callback.message.edit_text.await_args.args[0]
            self.assertLessEqual(callbacks._telegram_length(text), 4096)
            self.assertIn("&lt;my instructions&gt;", text)
            callback.message.answer.assert_not_awaited()

    async def test_examples_screen_counts_and_sends_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bids_examples.json"
            path.write_text('{"examples": ["a", "b"]}', encoding="utf-8")
            store = SimpleNamespace(profile=AsyncMock(return_value={}))
            callback = callback_for(keyboards.CALLBACK_PROMPT_JSON, AI_OWNER_ID)
            await callbacks.handle_profile(callback, settings_for(AI_OWNER_ID), store, state_for(),
                                           prompt_examples_path=path)
            self.assertIn("<b>2</b>", callback.message.edit_text.await_args.args[0])
            download = callback_for("prof:ex:get", AI_OWNER_ID)
            await callbacks.handle_profile(download, settings_for(AI_OWNER_ID), store, state_for(),
                                           prompt_examples_path=path)
            download.message.answer_document.assert_awaited_once()
            download.message.edit_text.assert_not_awaited()

    async def test_owner_sections_are_closed_to_subscribers(self):
        for data in [keyboards.CALLBACK_SYSTEM_PROMPT, "prof:ex:get", "prof:cases:put", "ap", "ap:mode:off", "bids"]:
            with self.subTest(data=data):
                callback = callback_for(data)
                self.assertFalse(await callbacks.ensure_allowed(callback, settings_for()))
                self.assertIn("только владельцу", callback.answer.await_args.args[0])

    async def test_public_user_history_does_not_use_legacy_ai_filter(self):
        settings = settings_for()
        settings.ai_enabled = True
        settings = settings.model_copy(update={"anthropic_api_key": SecretStr("token"), "primary_filter_enabled": False})
        store = SimpleNamespace(recent_projects=AsyncMock(return_value=[project_for(180)]), passed_ids=AsyncMock())
        callback = callback_for("list:all:0")
        await callbacks.handle_list_page(callback, settings, store)
        store.passed_ids.assert_not_awaited()
        self.assertIn("1 шт.", callback.message.edit_text.await_args.args[0])

    async def test_raw_callback_rejects_unsubscribed_category_before_fetch(self):
        for skill_id in [99, 0, -1, 2147483648]:
            with self.subTest(skill_id=skill_id):
                callback = callback_for(f"raw:{skill_id}:0")
                source = SimpleNamespace(fetch_category=AsyncMock())
                store = SimpleNamespace(add_projects=AsyncMock())
                await callbacks.handle_raw_page(callback, settings_for(), store, source)
                source.fetch_category.assert_not_awaited()
                store.add_projects.assert_not_awaited()
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_raw_fetch_preserves_private_category_name_and_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = settings_for()
            settings.category_names = {180: "Мои боты"}
            store = StateStore(Path(directory) / "mine.json")
            source = SimpleNamespace(fetch_category=AsyncMock(return_value=[project_for(180), project_for(99, "foreign")]))
            await callbacks.handle_raw_page(callback_for("raw:180:0"), settings, store, source)
            projects = await store.recent_projects()
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0].category_name, "Мои боты")
            self.assertEqual(projects[0].category_url, settings.categories[0].listing_url)

    async def test_removed_project_cannot_be_shown_generated_or_regenerated(self):
        store = SimpleNamespace(find_project=AsyncMock(return_value=project_for(99)))
        generator = SimpleNamespace(generate=AsyncMock())
        callback = callback_for("show:project-1")
        await callbacks.handle_show_project(callback, settings_for(), store)
        callback.message.answer.assert_not_awaited()

    async def test_tampered_mute_and_list_do_not_use_store(self):
        store = SimpleNamespace(toggle_muted_skill_id=AsyncMock(), recent_projects=AsyncMock(),
                                muted_skill_ids=AsyncMock(return_value=set()))
        await callbacks.handle_categories(callback_for("cat:mute:99"), settings_for(), store, state_for())
        await callbacks.handle_list_page(callback_for("list:99:0"), settings_for(), store)
        store.toggle_muted_skill_id.assert_not_awaited()
        store.recent_projects.assert_not_awaited()

    async def test_sender_cannot_use_another_chat_context(self):
        callback = callback_for("cat:mute:180")
        callback.from_user.id = 22
        store = SimpleNamespace(toggle_muted_skill_id=AsyncMock())
        await callbacks.handle_categories(callback, settings_for(), store, state_for())
        store.toggle_muted_skill_id.assert_not_awaited()

    async def test_category_card_toggles_notifications_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            callback = callback_for("cat:mute:180")
            await callbacks.handle_categories(callback, settings_for(), store, state_for())
            self.assertEqual(await store.muted_skill_ids(), {180})
            self.assertIn("выключены", callback.message.edit_text.await_args.args[0])
            self.assertEqual(callback.answer.await_args.args[0], "Уведомления выключены")

    async def test_removing_a_category_asks_first_and_never_restores_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            settings = settings_for()
            ask = callback_for("cat:del:180")
            await callbacks.handle_categories(ask, settings, store, state_for())
            self.assertIn("Удалить", ask.message.edit_text.await_args.args[0])
            self.assertEqual(await store.skill_ids([180]), [180])
            await callbacks.handle_categories(callback_for("cat:del:180:ok"), settings, store, state_for())
            self.assertEqual(settings.categories, [])
            self.assertEqual(await store.skill_ids([180]), [])

    async def test_known_category_is_added_with_one_tap_and_by_link(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            settings = settings_for()
            listing = callback_for("cat:add")
            await callbacks.handle_categories(listing, settings, store, state_for())
            offered = {b.callback_data for row in listing.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row}
            self.assertIn("cat:add:99", offered)
            self.assertNotIn("cat:add:180", offered)
            await callbacks.handle_categories(callback_for("cat:add:99"), settings, store, state_for())
            self.assertEqual(await store.skill_ids([180]), [180, 99])
            link = "https://freelancehunt.com/projects?skills%5B%5D=22"
            await callbacks.handle_category_id_message(message_for(link), settings, store, state_for())
            self.assertEqual(await store.skill_ids([180]), [180, 99, 22])

    async def test_category_limit_and_invalid_id_do_not_persist(self):
        store = SimpleNamespace(add_skill_id=AsyncMock())
        cases = [(settings_for(skill_ids=",".join(str(i) for i in range(1, 31))), "31"), (settings_for(), "2147483648")]
        for settings, text in cases:
            await callbacks.handle_category_id_message(message_for(text), settings, store, state_for())
        store.add_skill_id.assert_not_awaited()

    async def test_stop_then_start_toggles_only_current_store(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            other = StateStore(Path(directory) / "other.json")
            await commands.handle_stop(message_for(), store, state_for())
            self.assertFalse(await store.is_active())
            self.assertTrue(await other.is_active())
            await commands.handle_start(message_for(), settings_for(), store, state_for())
            self.assertTrue(await store.is_active())

    async def test_timed_pause_ends_by_itself_and_resume_clears_it(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            callback = callback_for("pause:60")
            await callbacks.handle_pause(callback, settings_for(), store, state_for())
            self.assertFalse(await store.is_active())
            self.assertIn("На паузе", callback.message.edit_text.await_args.args[0])
            await store.pause(1)
            self.assertTrue(await store.is_active())
            await store.pause(None)
            await callbacks.handle_pause(callback_for("resume"), settings_for(), store, state_for())
            self.assertTrue(await store.is_active())
            self.assertNotIn("pause_until", await store.prefs())

    async def test_new_panel_replaces_the_previous_one(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "mine.json")
            await store.update_prefs(panel_id=50, welcomed=True)
            message = message_for("/menu")
            await commands.handle_menu(message, settings_for(), store, state_for())
            self.assertEqual((await store.prefs())["panel_id"], 77)
            message.bot.delete_message.assert_awaited_once_with(chat_id=11, message_id=50)
            message.delete.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
