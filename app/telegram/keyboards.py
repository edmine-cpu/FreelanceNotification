"""Inline keyboards. Navigation buttons carry one emoji; value buttons carry
none except the mark of the current choice. Old messages in chats keep their
buttons, so callback formats listed under "Kept formats" never change."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app import autopilot
from app.projects import Category, Project

# --- Kept formats: buttons of already sent messages rely on them ---
CALLBACK_LIST_PREFIX = "list:"
CALLBACK_RAW_PREFIX = "raw:"
CALLBACK_START = "start"
CALLBACK_NOOP = "noop"
CALLBACK_REGEN_PREFIX = "regen:"
CALLBACK_HIDE = "hide"
CALLBACK_SHOW_PREFIX = "show:"
CALLBACK_GEN_PREFIX = "gen:"
CALLBACK_SKIP_PREFIX = "ai_skip:"
CALLBACK_CANCEL_AI_PREFIX = "ai_cancel:"
CALLBACK_RETRY_AI_PREFIX = "ai_retry:"
CALLBACK_BID_SENT_PREFIX = "sent:"
CALLBACK_PLACE_PREFIX = "place:"
CALLBACK_TODO_PREFIX = "todo:"
CALLBACK_GEN_PLACE_PREFIX = "genplace:"

# --- Screens of the current interface ---
CALLBACK_OPEN_PREFIX = "open:"            # open:<project>:<source>, a card inside the panel
CALLBACK_CARD_GEN_PREFIX = "cgen:"        # from a card: the bid goes to its own message
CALLBACK_CARD_GEN_PLACE_PREFIX = "cgenplace:"
CALLBACK_PICK_CATEGORY_PREFIX = "pcat:"
CALLBACK_BIDS = "bids"
CALLBACK_BIDS_STATS = "bids:stats"
CALLBACK_BIDS_COSTS = "bids:cost"
CALLBACK_BIDS_BALANCE = "bids:bal"        # enter the API balance; bids:bal:clear forgets it
CALLBACK_BULK = "bulk"                    # bid on every project without a bid: bulk, bulk:go, bulk:stop
CALLBACK_AUTOPILOT = "ap"
CALLBACK_QUEUE = "ap:queue"                # ap:queue:go, ap:queue:del:<project>, ap:queue:clear[:ok]
CALLBACK_CATEGORIES = "cats"
CALLBACK_CATEGORY_PREFIX = "cat:"
CALLBACK_ADD_CATEGORY = "cat:add"
CALLBACK_PROFILE = "prof"
CALLBACK_PROFILE_NAME = "prof:name"
CALLBACK_PROFILE_PORTFOLIO = "prof:url"
CALLBACK_SYSTEM_PROMPT = "prof:rules"
CALLBACK_SYSTEM_PROMPT_EDIT = "prof:rules:edit"
CALLBACK_PROMPT_JSON = "prof:ex"
CALLBACK_PROMPT_EDIT = "prof:ex:put"
CALLBACK_CASES = "prof:cases"
CALLBACK_CASES_EDIT = "prof:cases:put"
CALLBACK_PAUSE = "pause"
CALLBACK_RESUME = "resume"

# Buttons of the previous interface, mapped to the screens that replaced them.
LEGACY_CALLBACKS = {
    "settings": CALLBACK_START,
    "settings:profile": CALLBACK_PROFILE,
    "settings:profile_name": CALLBACK_PROFILE_NAME,
    "settings:profile_portfolio": CALLBACK_PROFILE_PORTFOLIO,
    "settings:system_prompt": CALLBACK_SYSTEM_PROMPT,
    "settings:system_prompt_edit": CALLBACK_SYSTEM_PROMPT_EDIT,
    "settings:prompt_json": CALLBACK_PROMPT_JSON,
    "settings:prompt_edit": CALLBACK_PROMPT_EDIT,
    "settings:cases": CALLBACK_CASES,
    "settings:cases_edit": CALLBACK_CASES_EDIT,
    "settings:add_category": CALLBACK_ADD_CATEGORY,
    "settings:category_names": CALLBACK_CATEGORIES,
    "settings:notifications": CALLBACK_CATEGORIES,
    "settings:remove_categories": CALLBACK_CATEGORIES,
    "ai_usage": CALLBACK_BIDS_COSTS,
}
LEGACY_PREFIXES = {
    "settings:edit_name:": "cat:ren:",
    "settings:toggle_mute:": "cat:mute:",
    "settings:remove_category:": "cat:del:",
}


def canonical(data: str | None) -> str | None:
    """Translate a button of the previous interface to the current screen."""
    if not data:
        return data
    if data in LEGACY_CALLBACKS:
        return LEGACY_CALLBACKS[data]
    for old, new in LEGACY_PREFIXES.items():
        if data.startswith(old):
            return new + data[len(old):]
    return data


# Callbacks only the owner may use; everyone else gets a short refusal.
OWNER_ONLY_PREFIXES = ("prof:rules", "prof:ex", "prof:cases", "ap", "bids", "cgen", "bulk")

# Filter key used in `list:<filter>:<page>` callbacks to mean "every category".
LIST_FILTER_ALL = "all"

MAX_BUTTON_TEXT = 30
CATEGORIES_PER_PAGE = 8

BACK = "⬅️ Назад"
MENU = "🏠 Меню"
CANCEL = "✖️ Отмена"
HIDE_BUTTON_TEXT = "✖️ Убрать"


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _markup(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def _menu() -> InlineKeyboardButton:
    return _button(MENU, CALLBACK_START)


def _hide() -> InlineKeyboardButton:
    return _button(HIDE_BUTTON_TEXT, CALLBACK_HIDE)


def _truncate(text: str, limit: int = MAX_BUTTON_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _pager(page: int, total_pages: int, callback) -> list[InlineKeyboardButton]:
    """`‹ 2 / 4 ›`; nothing when everything fits on one page."""
    if total_pages <= 1:
        return []
    return [
        _button("‹" if page > 0 else "·", callback(page - 1) if page > 0 else CALLBACK_NOOP),
        _button(f"{page + 1} / {total_pages}", CALLBACK_NOOP),
        _button("›" if page < total_pages - 1 else "·",
                callback(page + 1) if page < total_pages - 1 else CALLBACK_NOOP),
    ]


def list_callback(filter_key: str, page: int) -> str:
    return f"{CALLBACK_LIST_PREFIX}{filter_key}:{page}"


def raw_callback(skill_id: int, page: int) -> str:
    return f"{CALLBACK_RAW_PREFIX}{skill_id}:{page}"


# --- Main screen ---


FREELANCEHUNT_STATS_URL = "https://freelancehunt.com/my/views"
FREELANCEHUNT_PROJECTS_URL = "https://freelancehunt.com/projects"


def _site_links() -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(text="📊 Статистика FH", url=FREELANCEHUNT_STATS_URL),
        InlineKeyboardButton(text="🌐 Проекты FH", url=FREELANCEHUNT_PROJECTS_URL),
    ]


def _queue_button(queued: int | None = None) -> InlineKeyboardButton:
    return _button("⏳ Очередь" + (f" · {queued}" if queued else ""), CALLBACK_QUEUE)


def _watch_row(base_url: str) -> list[InlineKeyboardButton]:
    if not base_url.startswith("https://"):
        return []
    return [InlineKeyboardButton(text="👁 Наблюдать за автопилотом",
                                 web_app=WebAppInfo(url=base_url.rstrip("/") + "/watch"))]


def main_keyboard(*, owner: bool, active: bool, todo: int | None = None,
                  queued: int | None = None, watch_url: str = "") -> InlineKeyboardMarkup:
    pause = _button("⏸ Пауза", CALLBACK_PAUSE) if active else _button("▶️ Возобновить", CALLBACK_RESUME)
    projects = _button("📋 Проекты", list_callback(LIST_FILTER_ALL, 0))
    categories = _button("📂 Категории", CALLBACK_CATEGORIES)
    if not owner:
        return _markup([projects, categories], [pause], _site_links())
    todo_text = "🎯 Без отклика" + (f" · {todo}" if todo else "")
    return _markup(
        [_button(todo_text, f"{CALLBACK_TODO_PREFIX}0"), _queue_button(queued)],
        [projects, _button("✍️ Отклики", CALLBACK_BIDS)],
        [_button("⚡ Автопилот", CALLBACK_AUTOPILOT), categories],
        _watch_row(watch_url),
        [_button("👤 Профиль", CALLBACK_PROFILE), pause],
        _site_links(),
    )


def start_menu_keyboard(categories: list[Category] | None = None, *, ai_enabled: bool = False,
                        active: bool = True) -> InlineKeyboardMarkup:
    return main_keyboard(owner=ai_enabled, active=active)


def welcome_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("📂 Выбрать категории", CALLBACK_ADD_CATEGORY)], [_menu()])


def menu_keyboard() -> InlineKeyboardMarkup:
    return _markup([_menu()])


def stopped_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("▶️ Возобновить", CALLBACK_RESUME), _menu()])


def pause_keyboard(prefix: str = "pause:", back: InlineKeyboardButton | None = None) -> InlineKeyboardMarkup:
    return _markup(
        [_button("1 час", f"{prefix}60"), _button("3 часа", f"{prefix}180")],
        [_button("8 часов", f"{prefix}480"), _button("Пока не включу", f"{prefix}inf")],
        [back or _menu()],
    )


# --- Projects ---


def source_all(page: int) -> str:
    return f"a{page}"


def source_category(skill_id: int, page: int) -> str:
    return f"c{skill_id}.{page}"


def source_raw(skill_id: int, page: int) -> str:
    return f"r{skill_id}.{page}"


def source_todo(page: int) -> str:
    return f"t{page}"


def source_callback(source: str) -> str:
    """The list a project card was opened from, to go back to it."""
    kind, body = source[:1], source[1:]
    try:
        if kind == "t":
            return f"{CALLBACK_TODO_PREFIX}{int(body or 0)}"
        if kind in "cr":
            skill, _, page = body.partition(".")
            skill_id, page_number = int(skill), int(page or 0)
            return raw_callback(skill_id, page_number) if kind == "r" else list_callback(str(skill_id), page_number)
        return list_callback(LIST_FILTER_ALL, int(body or 0))
    except ValueError:
        return list_callback(LIST_FILTER_ALL, 0)


def projects_page_keyboard(
    projects: list[Project],
    page: int,
    page_size: int,
    filter_key: str,
    raw: bool = False,
    nav_prefix: str | None = None,
    *,
    can_toggle_raw: bool = False,
    first_number: int = 1,
) -> InlineKeyboardMarkup:
    """projects: the whole selection; the page's projects get numbered buttons."""
    total_pages = max(1, (len(projects) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = projects[page * page_size: (page + 1) * page_size]
    todo = nav_prefix == CALLBACK_TODO_PREFIX
    single = filter_key != LIST_FILTER_ALL and not todo

    def nav(target: int) -> str:
        if nav_prefix:
            return f"{nav_prefix}{target}"
        return raw_callback(int(filter_key), target) if raw else list_callback(filter_key, target)

    if todo:
        source = source_todo(page)
    elif not single:
        source = source_all(page)
    else:
        source = source_raw(int(filter_key), page) if raw else source_category(int(filter_key), page)
    numbers = [
        _button(str(number), f"{CALLBACK_OPEN_PREFIX}{project.id}:{source}")
        for number, project in enumerate(chunk, start=first_number)
    ]
    rows = [numbers, _pager(page, total_pages, nav)]
    if todo:
        rows += [[_button("⚡ Откликнуться на все", CALLBACK_BULK)],
                 [_button("🔄 Обновить", f"{CALLBACK_TODO_PREFIX}0")], [_button(BACK, CALLBACK_BIDS), _menu()]]
        return _markup(*rows)
    switch = [_button("📂 Категория", f"{CALLBACK_PICK_CATEGORY_PREFIX}0")]
    if single and can_toggle_raw:
        switch.append(_button("🎯 Подходящие", list_callback(filter_key, 0)) if raw
                      else _button("🌐 Все на бирже", raw_callback(int(filter_key), 0)))
    rows += [switch, [_menu()]]
    return _markup(*rows)


def empty_list_keyboard(*, todo: bool = False, filter_key: str = LIST_FILTER_ALL, raw: bool = False,
                        can_toggle_raw: bool = False) -> InlineKeyboardMarkup:
    if todo:
        return _markup([_button("🔄 Обновить", f"{CALLBACK_TODO_PREFIX}0")], [_button(BACK, CALLBACK_BIDS), _menu()])
    switch = [_button("📂 Категория", f"{CALLBACK_PICK_CATEGORY_PREFIX}0")]
    if filter_key != LIST_FILTER_ALL and can_toggle_raw:
        switch.append(_button("🎯 Подходящие", list_callback(filter_key, 0)) if raw
                      else _button("🌐 Все на бирже", raw_callback(int(filter_key), 0)))
    return _markup(switch, [_menu()])


def empty_history_keyboard() -> InlineKeyboardMarkup:
    return empty_list_keyboard()


def category_picker_keyboard(categories: list[Category], page: int, *, filtered: bool) -> InlineKeyboardMarkup:
    per_page = 10
    total_pages = max(1, (len(categories) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    rows = [[_button("Все категории", list_callback(LIST_FILTER_ALL, 0))]]
    for category in categories[page * per_page: (page + 1) * per_page]:
        data = list_callback(str(category.skill_id), 0) if filtered else raw_callback(category.skill_id, 0)
        rows.append([_button(_truncate(category.name), data)])
    rows.append(_pager(page, total_pages, lambda target: f"{CALLBACK_PICK_CATEGORY_PREFIX}{target}"))
    rows.append([_button(BACK, list_callback(LIST_FILTER_ALL, 0))])
    return _markup(*rows)


def project_card_keyboard(project: Project, source: str, *, can_bid: bool, can_submit: bool) -> InlineKeyboardMarkup:
    """The card inside the panel. can_bid: the owner has no bid on it yet."""
    back = [_button("⬅️ К списку", source_callback(source)), _menu()]
    if not can_bid:
        return _markup([InlineKeyboardButton(text="🔗 Открыть на бирже", url=project.url)], back)
    return _markup(
        [_button("⚡ Подготовить и отправить", f"{CALLBACK_CARD_GEN_PLACE_PREFIX}{project.id}:{source}")]
        if can_submit else [],
        [_button("✍️ Черновик", f"{CALLBACK_CARD_GEN_PREFIX}{project.id}:{source}"),
         InlineKeyboardButton(text="🔗 На биржу", url=project.url)],
        back,
    )


# --- A project's own message: the notification and its bid ---


def notification_keyboard(project_id: str, *, ai_enabled: bool = False, can_submit: bool = False,
                          url: str = "") -> InlineKeyboardMarkup:
    """A new project: the owner can prepare a bid, a subscriber can open it."""
    if not ai_enabled:
        open_button = [InlineKeyboardButton(text="🔗 Открыть", url=url)] if url else []
        return _markup([*open_button, _hide()])
    return _markup(
        [_button("⚡ Подготовить и отправить", f"{CALLBACK_GEN_PLACE_PREFIX}{project_id}")] if can_submit else [],
        [_button("✍️ Черновик", f"{CALLBACK_GEN_PREFIX}{project_id}"), _hide()],
    )


def project_detail_keyboard(project: Project, *, ai_enabled: bool = False, bid_placed: bool = False,
                            can_submit: bool = False) -> InlineKeyboardMarkup:
    """A project sent as its own message (by link): with the link to the site."""
    if not ai_enabled or bid_placed:
        return _markup([InlineKeyboardButton(text="🔗 Открыть на бирже", url=project.url), _hide()])
    return _markup(
        [_button("⚡ Подготовить и отправить", f"{CALLBACK_GEN_PLACE_PREFIX}{project.id}")] if can_submit else [],
        [_button("✍️ Черновик", f"{CALLBACK_GEN_PREFIX}{project.id}"), _hide()],
    )


def busy_keyboard() -> InlineKeyboardMarkup:
    """While the bot prepares or sends: nothing to press but "remove"."""
    return _markup([_hide()])


def draft_keyboard(project_id: str, version: str, *, can_place: bool, url: str = "",
                   retry_send: bool = False, retry_operation: str = "") -> InlineKeyboardMarkup:
    """can_place: the bid is complete and the browser can post it. Otherwise it
    is finished by hand on the site and marked as sent."""
    rewrite = [_button("🔄 Переписать", f"{CALLBACK_REGEN_PREFIX}{project_id}:{version}"), _hide()]
    site = [InlineKeyboardButton(text="🔗 На биржу", url=url)] if url else []
    by_hand = [*site, _button("✅ Отправил", f"{CALLBACK_BID_SENT_PREFIX}{project_id}")]
    retry = [_button("🔁 Повторить", f"{CALLBACK_RETRY_AI_PREFIX}{retry_operation}")] if retry_operation else []
    place = f"{CALLBACK_PLACE_PREFIX}{project_id}:{version}"
    if retry_send:
        return _markup(retry, [_button("🔁 Повторить отправку", place)], by_hand, rewrite)
    if can_place:
        return _markup(retry, [_button("📨 Отправить отклик", place)], rewrite)
    return _markup(retry, by_hand, rewrite)


def regen_bid_keyboard(project_id: str, version: str = "", *, needs_case: bool = False,
                       can_place: bool = False, url: str = "") -> InlineKeyboardMarkup:
    return draft_keyboard(project_id, version, can_place=can_place and not needs_case, url=url)


def prepare_failed_keyboard(project_id: str) -> InlineKeyboardMarkup:
    return _markup([_button("🔁 Повторить", f"{CALLBACK_GEN_PREFIX}{project_id}"), _hide()])


def hide_keyboard() -> InlineKeyboardMarkup:
    return _markup([_hide()])


placed_bid_keyboard = hide_keyboard


def revision_keyboard(operation_id: str) -> InlineKeyboardMarkup:
    return _markup(
        [_button("🔄 Просто другой вариант", CALLBACK_SKIP_PREFIX + operation_id)],
        [_button(CANCEL, CALLBACK_CANCEL_AI_PREFIX + operation_id)],
    )


def retry_ai_keyboard(operation_id: str) -> InlineKeyboardMarkup:
    return _markup([_button("🔁 Повторить", CALLBACK_RETRY_AI_PREFIX + operation_id), _hide()])


def autopilot_blocked_keyboard(*, remote: bool = False) -> InlineKeyboardMarkup:
    """remote: the server shares the browser's screen, the check can be passed from a phone."""
    return _markup(
        [_button("📱 Открыть браузер", "ap:remote")] if remote else [],
        [_button("▶️ Я прошёл проверку, продолжай", "ap:unblock")],
        [_button("⚡ Автопилот", CALLBACK_AUTOPILOT), _hide()],
    )


def queue_keyboard(project_ids: list[str], *, owner_sends: bool = False, archived: int = 0) -> InlineKeyboardMarkup:
    """The queue screen: send now, remove one bid (by its number), clear.
    owner_sends: the owner sends from the browser, the bot does not."""
    refresh = _button("🔄 Обновить", CALLBACK_QUEUE)
    archive = [_button(f"🗄 Архив · {archived}", f"{CALLBACK_QUEUE}:archive:0")]
    if not project_ids:
        return _markup([refresh], archive, [_button("⚡ Автопилот", CALLBACK_AUTOPILOT), _menu()])
    remove = [_button(f"✖️ {number}", f"{CALLBACK_QUEUE}:del:{pid}") for number, pid in enumerate(project_ids, 1)]
    return _markup(
        [_button("📱 Открыть браузер", "ap:remote") if owner_sends
         else _button("📤 Отправить сейчас", f"{CALLBACK_QUEUE}:go"), refresh],
        [_button("☑️ Выбрать несколько", f"{CALLBACK_QUEUE}:pick"), *archive],
        *(remove[i:i + 5] for i in range(0, len(remove), 5)),
        [_button("🗑 Очистить очередь", f"{CALLBACK_QUEUE}:clear")],
        [_button("⚡ Автопилот", CALLBACK_AUTOPILOT), _menu()],
    )


def queue_list_keyboard(page: int, pages: int, *, token: str = "", choices=(), count: int = 0):
    rows = []
    for index, title, checked in choices:
        mark = "✅" if checked else "⬜"
        rows.append([_button(f"{mark} {title[:48]}", f"ap:queue:toggle:{token}:{index}")])
    prefix = f"ap:queue:page:{token}" if token else "ap:queue:archive"
    rows.append([_button(label, f"{prefix}:{target}") for label, target in
                 [("← Назад", page - 1), ("Далее →", page + 1)] if 0 <= target < pages])
    if count:
        rows.append([_button(f"📤 Отправить выбранные · {count}", f"ap:queue:send:{token}")])
    rows.append([_button("⬅️ К очереди", CALLBACK_QUEUE)])
    return _markup(*rows)


def queue_clear_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("🗑 Да, очистить", f"{CALLBACK_QUEUE}:clear:ok")], [_button(BACK, CALLBACK_QUEUE)])


def queue_report_keyboard() -> InlineKeyboardMarkup:
    return _markup([_queue_button(), _hide()])


def browser_report_keyboard(left: int) -> InlineKeyboardMarkup:
    return _markup([_button("📱 Открыть браузер", "ap:remote")] if left else [], [_queue_button(left), _hide()])


def vpn_keyboard(token: str, *, remote: bool = True, link: str = "") -> InlineKeyboardMarkup:
    screen = (InlineKeyboardButton(text="📱 Открыть браузер", url=link) if link else
              _button("📱 Открыть браузер", f"ap:vpn:open:{token}"))
    return _markup(
        [_button("🔄 Повторить с VPN", f"ap:vpn:retry:{token}")],
        [screen] if remote else [],
        [_button("Продолжить без VPN", f"ap:vpn:direct:{token}")],
    )


def remote_screen_keyboard(link: str) -> InlineKeyboardMarkup:
    return _markup(
        [InlineKeyboardButton(text="📱 Открыть браузер", url=link)],
        [_button("✅ Готово, проверь", "ap:remote:done")],
        [_button("✖️ Отключить экран", "ap:remote:close")],
    )


def autopilot_limit_alert_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("🎚 Изменить лимит", "ap:limit"), _hide()])


# --- Autopilot ---


def _choice(text: str, data: str, selected: bool) -> InlineKeyboardButton:
    return _button(("✅ " if selected else "") + text, data)


def autopilot_keyboard(pilot: autopilot.Autopilot, *, now: float | None = None, watch_url: str = "",
                       needs_login: bool = False) -> InlineKeyboardMarkup:
    mode = pilot.effective_mode
    rows = [
        _watch_row(watch_url) if pilot.can_submit else [],
        [_choice("Полный автопилот", "ap:mode:auto", mode == autopilot.MODE_AUTO)] if pilot.can_submit else [],
        [_choice("Браузер: заполняю, отправляешь ты", "ap:mode:browser", mode == autopilot.MODE_BROWSER)]
        if pilot.can_submit else [],
        [_choice("Черновики: отправляешь ты", "ap:mode:draft", mode == autopilot.MODE_DRAFT)],
        [_choice("Выкл: только уведомления", "ap:mode:off", mode == autopilot.MODE_OFF)],
        [_button("🎚 Лимит", "ap:limit"), _button("📂 Категории", "ap:cats")],
        [_button("🤔 Под вопросом", "ap:maybe"), _button("💰 Бюджет", "ap:budget")],
        [_queue_button(pilot.queued)] if pilot.can_submit else [],
    ]
    if (pilot.blocked or needs_login) and mode == autopilot.MODE_AUTO:
        rows.append([_button("📱 Открыть браузер", "ap:remote"),
                     _button("▶️ Я прошёл, продолжай", "ap:unblock")])
    if mode == autopilot.MODE_BROWSER:
        rows.append([_button("📱 Открыть браузер", "ap:remote")])
    if mode != autopilot.MODE_OFF:
        rows.append([_button("▶️ Продолжить", "ap:resume")] if pilot.paused(now)
                    else [_button("⏸ Пауза автопилота", "ap:pause")])
    rows.append([_menu()])
    return _markup(*rows)


def _back_to_autopilot() -> InlineKeyboardButton:
    return _button(BACK, CALLBACK_AUTOPILOT)


def autopilot_confirm_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("⚡ Включить", "ap:mode:auto:ok")], [_back_to_autopilot()])


def autopilot_limit_keyboard(pilot: autopilot.Autopilot, presets: tuple[int, ...]) -> InlineKeyboardMarkup:
    buttons = [_choice(str(value), f"ap:limit:{value}", value == pilot.daily_limit) for value in presets]
    return _markup(buttons[:3], buttons[3:], [_back_to_autopilot()])


def autopilot_categories_keyboard(pilot: autopilot.Autopilot, categories: list[Category],
                                  page: int = 0) -> InlineKeyboardMarkup:
    per_page = 10
    total_pages = max(1, (len(categories) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    rows = [
        [_button(("⬜ " if category.skill_id in pilot.off_skill_ids else "✅ ") + _truncate(category.name, 28),
                 f"ap:cat:{category.skill_id}:{page}")]
        for category in categories[page * per_page: (page + 1) * per_page]
    ]
    rows.append(_pager(page, total_pages, lambda target: f"ap:cats:{target}"))
    if any(category.skill_id in pilot.off_skill_ids for category in categories):
        rows.append([_button("✅ Отметить все", "ap:cats:all")])
    rows.append([_back_to_autopilot()])
    return _markup(*rows)


def autopilot_maybe_keyboard(pilot: autopilot.Autopilot) -> InlineKeyboardMarkup:
    return _markup(
        [_choice("Только уведомлять", "ap:maybe:notify", pilot.maybe == autopilot.MAYBE_NOTIFY)],
        [_choice("Готовить черновик", "ap:maybe:draft", pilot.maybe == autopilot.MAYBE_DRAFT)],
        [_choice("Не присылать", "ap:maybe:skip", pilot.maybe == autopilot.MAYBE_SKIP)],
        [_back_to_autopilot()],
    )


def autopilot_budget_keyboard(pilot: autopilot.Autopilot) -> InlineKeyboardMarkup:
    def label(value: int) -> str:
        return "Любой" if not value else f"от {value:,} ₴".replace(",", " ")

    buttons = [_choice(label(value), f"ap:budget:{value}", value == pilot.min_budget)
               for value in autopilot.BUDGET_PRESETS]
    rows = [buttons[0:2], buttons[2:4], buttons[4:]]
    if pilot.min_budget:
        state = "откликаться" if pilot.bid_without_budget else "уведомлять"
        rows.append([_button(f"🏷 Без бюджета: {state}", "ap:nobudget")])
    rows.append([_back_to_autopilot()])
    return _markup(*rows)


def autopilot_pause_keyboard() -> InlineKeyboardMarkup:
    return pause_keyboard("ap:pause:", _back_to_autopilot())


# --- Bids section ---


def bids_keyboard(todo: int | None = None) -> InlineKeyboardMarkup:
    return _markup(
        [_button("🎯 Без отклика" + (f" · {todo}" if todo else ""), f"{CALLBACK_TODO_PREFIX}0")],
        [_button("📊 Статистика", CALLBACK_BIDS_STATS), _button("💳 Расходы", CALLBACK_BIDS_COSTS)],
        [_menu()],
    )


def report_keyboard(refresh: str) -> InlineKeyboardMarkup:
    return _markup([_button("🔄 Обновить", refresh)], [_button(BACK, CALLBACK_BIDS), _menu()])


def costs_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("💳 Указать баланс", CALLBACK_BIDS_BALANCE), _button("🔄 Обновить", CALLBACK_BIDS_COSTS)],
                   [_button(BACK, CALLBACK_BIDS), _menu()])


def balance_keyboard(*, filled: bool) -> InlineKeyboardMarkup:
    clear = [_button("🗑 Сбросить", f"{CALLBACK_BIDS_BALANCE}:clear")] if filled else []
    return cancel_keyboard(CALLBACK_BIDS_COSTS, clear)


def bulk_confirm_keyboard(count: int, *, can_go: bool) -> InlineKeyboardMarkup:
    back = _button(BACK, f"{CALLBACK_TODO_PREFIX}0")
    if not can_go:
        return _markup([_button("⚡ Автопилот", CALLBACK_AUTOPILOT)], [back, _menu()])
    return _markup([_button(f"⚡ Отправить: {count}", f"{CALLBACK_BULK}:go")], [back, _menu()])


def bulk_progress_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("⏹ Остановить", f"{CALLBACK_BULK}:stop")])


def bulk_summary_keyboard(*, queued: bool = False) -> InlineKeyboardMarkup:
    return _markup([_queue_button()] if queued else [], [_button("🎯 Без отклика", f"{CALLBACK_TODO_PREFIX}0"), _menu()])


# --- Categories ---


def categories_keyboard(categories: list[Category], muted: set[int], page: int = 0) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(categories) + CATEGORIES_PER_PAGE - 1) // CATEGORIES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    rows = [
        [_button(("🔕 " if category.skill_id in muted else "🔔 ") + _truncate(category.name, 28),
                 f"{CALLBACK_CATEGORY_PREFIX}{category.skill_id}")]
        for category in categories[page * CATEGORIES_PER_PAGE: (page + 1) * CATEGORIES_PER_PAGE]
    ]
    rows.append(_pager(page, total_pages, lambda target: f"{CALLBACK_CATEGORIES}:{target}"))
    rows.append([_button("➕ Добавить категорию", CALLBACK_ADD_CATEGORY)])
    rows.append([_menu()])
    return _markup(*rows)


def category_keyboard(category: Category, *, muted: bool, filtered: bool) -> InlineKeyboardMarkup:
    skill_id = category.skill_id
    projects = list_callback(str(skill_id), 0) if filtered else raw_callback(skill_id, 0)
    return _markup(
        [_button("🔕 Уведомления: выкл" if muted else "🔔 Уведомления: вкл", f"cat:mute:{skill_id}")],
        [_button("📋 Проекты категории", projects)],
        [_button("✏️ Название", f"cat:ren:{skill_id}"), _button("🗑 Удалить", f"cat:del:{skill_id}")],
        [_button(BACK, CALLBACK_CATEGORIES), _menu()],
    )


def category_delete_keyboard(skill_id: int) -> InlineKeyboardMarkup:
    return _markup([_button("🗑 Да, удалить", f"cat:del:{skill_id}:ok"),
                    _button(BACK, f"{CALLBACK_CATEGORY_PREFIX}{skill_id}")])


def category_add_keyboard(known: list[Category], page: int = 0) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(known) + CATEGORIES_PER_PAGE - 1) // CATEGORIES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    rows = [
        [_button(_truncate(category.name), f"cat:add:{category.skill_id}")]
        for category in known[page * CATEGORIES_PER_PAGE: (page + 1) * CATEGORIES_PER_PAGE]
    ]
    rows.append(_pager(page, total_pages, lambda target: f"cat:add:p:{target}"))
    rows.append([_button("⌨️ Другая, по номеру", "cat:add:id")])
    rows.append([_button(BACK, CALLBACK_CATEGORIES)])
    return _markup(*rows)


def cancel_keyboard(back: str, *extra: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    """An input screen: optional actions and one way out."""
    return _markup(*extra, [_button(CANCEL, back)])


def category_rename_keyboard(skill_id: int, *, custom: bool) -> InlineKeyboardMarkup:
    reset = [_button("↩️ Вернуть стандартное", f"cat:ren:{skill_id}:reset")] if custom else []
    return cancel_keyboard(f"{CALLBACK_CATEGORY_PREFIX}{skill_id}", reset)


# --- Profile and bid style ---


def profile_keyboard(*, owner: bool = False) -> InlineKeyboardMarkup:
    edit = [_button("✏️ Имя", CALLBACK_PROFILE_NAME), _button("🔗 Портфолио", CALLBACK_PROFILE_PORTFOLIO)]
    if not owner:
        return _markup(edit, [_menu()])
    return _markup(
        edit,
        [_button("📝 Правила откликов", CALLBACK_SYSTEM_PROMPT)],
        [_button("📑 Примеры откликов", CALLBACK_PROMPT_JSON)],
        [_button("🗂 Мои кейсы", CALLBACK_CASES)],
        [_menu()],
    )


def profile_field_keyboard(clear: str, *, filled: bool) -> InlineKeyboardMarkup:
    return cancel_keyboard(CALLBACK_PROFILE, [_button("🗑 Очистить", clear)] if filled else [])


def rules_keyboard() -> InlineKeyboardMarkup:
    return _markup([_button("✏️ Изменить", CALLBACK_SYSTEM_PROMPT_EDIT),
                    _button("📥 Скачать", f"{CALLBACK_SYSTEM_PROMPT}:get")],
                   [_button(BACK, CALLBACK_PROFILE), _menu()])


def file_keyboard(base: str) -> InlineKeyboardMarkup:
    return _markup(
        [_button("📥 Скачать файл", f"{base}:get")],
        [_button("📤 Загрузить новый", f"{base}:put")],
        [_button(BACK, CALLBACK_PROFILE), _menu()],
    )


system_prompt_keyboard = rules_keyboard
