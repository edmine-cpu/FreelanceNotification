"""Screens: a text with its keyboard. Handlers decide where a screen goes
(the panel is edited in place; a project's message lives on its own)."""

from aiogram.types import InlineKeyboardMarkup

from app import autopilot
from app.ai.policy import ai_allowed
from app.browser import bid_gap
from app.config import Settings
from app.projects import Project

from . import formatting, keyboards

View = tuple[str, InlineKeyboardMarkup]


def is_filtered(settings: Settings) -> bool:
    """The owner's lists show what passed the AI filter; everyone else sees everything."""
    return bool(settings.ai_active and settings.primary_filter_enabled)


# --- Main screen ---


def main_view(settings: Settings, *, active: bool = True, pause_until: float | None = None,
              muted: int = 0, pilot: autopilot.Autopilot | None = None, sent_today: int | None = None,
              manual_today: int | None = None, todo: int | None = None, balance: dict | None = None,
              updated: float | None = None) -> View:
    owner = ai_allowed(settings.ai_user_id)
    text = formatting.format_main(
        categories=len(settings.categories), muted=muted, active=active, pause_until=pause_until,
        pilot=pilot if owner else None, sent_today=sent_today if owner else None,
        manual_today=manual_today if owner else None,
        todo=todo if owner else None, ai_on=settings.ai_active, balance=balance if owner else None,
        updated=updated, tz=settings.ai_cost_timezone,
    )
    return text, keyboards.main_keyboard(owner=owner, active=active, todo=todo,
                                         queued=pilot.queued if owner and pilot is not None else None,
                                         watch_url=settings.fh_remote_url if owner and pilot and pilot.can_submit else "")


def start_view(settings: Settings) -> View:
    """The main screen without live numbers (kept for callers that have no store)."""
    pilot = None
    if ai_allowed(settings.ai_user_id):
        pilot = autopilot.resolve({}, default_limit=settings.fh_auto_submit_daily_limit, can_submit=False)
    return main_view(settings, pilot=pilot)


def welcome_view(settings: Settings) -> View:
    return formatting.format_welcome(settings.category_label), keyboards.welcome_keyboard()


# --- Projects ---


def projects_page_view(
    projects: list[Project],
    page: int,
    settings: Settings,
    filter_key: str = keyboards.LIST_FILTER_ALL,
    *,
    passed_ids: set[str] | None = None,
    unfiltered: bool = False,
    label: str | None = None,
    nav_prefix: str | None = None,
    sent_ids: set[str] | None = None,
) -> View:
    todo = nav_prefix == keyboards.CALLBACK_TODO_PREFIX
    filtered_lists = is_filtered(settings)
    allowed_ids = {category.skill_id for category in settings.categories}
    selected = _filter_projects([p for p in projects if p.skill_id in allowed_ids], filter_key)
    # Filtered view: only what passed the primary check. "Everything on the
    # site" shows the category as is.
    if not unfiltered and passed_ids is not None:
        selected = [p for p in selected if p.id in passed_ids]
    single = filter_key != keyboards.LIST_FILTER_ALL and not todo
    if label is None:
        label = _list_label(settings, filter_key, unfiltered, filtered_lists)

    if not selected:
        return (
            formatting.format_empty_list(label, todo=todo),
            keyboards.empty_list_keyboard(todo=todo, filter_key=filter_key, raw=unfiltered,
                                          can_toggle_raw=filtered_lists),
        )

    page_size = settings.page_size
    total = len(selected)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = selected[page * page_size: (page + 1) * page_size]
    if todo:
        hint = "Подходящие проекты, на которые ты ещё не откликнулся"
    elif single:
        hint = ""
    else:
        hint = "Подходящие тебе, новые сверху" if filtered_lists else "Новые сверху"
    text = formatting.format_projects_page(label, chunk, page, total_pages, total, hint=hint,
                                           show_category=not single, sent_ids=sent_ids)
    markup = keyboards.projects_page_keyboard(selected, page, page_size, filter_key, raw=unfiltered,
                                              nav_prefix=nav_prefix, can_toggle_raw=filtered_lists)
    return text, markup


def _filter_projects(projects: list[Project], filter_key: str) -> list[Project]:
    if filter_key == keyboards.LIST_FILTER_ALL:
        return projects
    try:
        skill_id = int(filter_key)
    except ValueError:
        return []
    return [p for p in projects if p.skill_id == skill_id]


def _list_label(settings: Settings, filter_key: str, unfiltered: bool, filtered_lists: bool) -> str:
    if filter_key == keyboards.LIST_FILTER_ALL:
        return "📋 Проекты · все категории"
    names = {str(category.skill_id): category.name for category in settings.categories}
    name = names.get(filter_key, f"Категория #{filter_key}")
    if not filtered_lists:
        return f"📋 {name}"
    return f"📋 {name} · все на бирже" if unfiltered else f"📋 {name} · подходящие"


def category_picker_view(settings: Settings, page: int = 0) -> View:
    return (formatting.CATEGORY_PICKER,
            keyboards.category_picker_keyboard(settings.categories, page, filtered=is_filtered(settings)))


def project_card_view(project: Project, source: str, *, owner: bool, placed: bool = False,
                      can_submit: bool = False, status: str | None = None) -> View:
    if status is None:
        status = formatting.BID_PLACED if owner and placed else ""
    text = formatting.format_project_message(project, status=status, desc_limit=formatting.CARD_DESC,
                                             with_time=True)
    can_bid = owner and not placed and status != formatting.STATUS_BELOW
    return text, keyboards.project_card_keyboard(project, source, can_bid=can_bid, can_submit=can_submit)


# --- A project's own message ---


def notification_view(project: Project, *, owner: bool, tier: str = "", maybe_note: str | None = None,
                      action: str = "", can_submit: bool = False) -> View:
    """A new project. action: what the autopilot does with it right away."""
    if not owner:
        return (formatting.format_project_message(project, new=True),
                keyboards.notification_keyboard(project.id, url=project.url))
    if action:
        status = formatting.STATUS_PREPARING_AUTO if action == autopilot.ACT_AUTO else formatting.STATUS_PREPARING
        if tier == "maybe" or maybe_note is not None:
            status = formatting.status_maybe(maybe_note) + "\n" + status
        return formatting.format_project_message(project, status=status, new=True), keyboards.busy_keyboard()
    return (
        formatting.format_project_message(project, status=formatting.status_tier(tier, maybe_note), new=True),
        keyboards.notification_keyboard(project.id, ai_enabled=True, can_submit=can_submit),
    )


def linked_project_view(project: Project, *, placed: bool, can_submit: bool) -> View:
    status = formatting.BID_PLACED if placed else ""
    return (formatting.format_project_message(project, status=status, with_time=True),
            keyboards.project_detail_keyboard(project, ai_enabled=True, bid_placed=placed, can_submit=can_submit))


def busy_view(project: Project, status: str, result: dict | None = None) -> View:
    bid = result["rendered"] if result else None
    return formatting.format_project_message(project, status=status, bid=bid), keyboards.busy_keyboard()


def draft_view(project: Project, result: dict, *, can_submit: bool, note: str = "",
               retry_operation: str = "", failure: str = "") -> View:
    """A prepared bid. failure: why the last rewrite did not happen (the old text stays)."""
    gap = bid_gap(result)
    if result.get("needs_case"):
        status = formatting.status_draft(result) + "\n" + formatting.NO_CASE_LINE
    elif gap:
        status = formatting.status_draft_gap(gap)
    else:
        status = formatting.status_draft(result, note)
    if failure:
        status = formatting.status_rewrite_failed(failure) + "\n" + status
    markup = keyboards.draft_keyboard(project.id, result["version"], can_place=can_submit and not gap,
                                      url=project.url, retry_operation=retry_operation)
    return formatting.format_project_message(project, status=status, bid=result["rendered"]), markup


def send_failed_view(project: Project, result: dict, reason: str) -> View:
    return (
        formatting.format_project_message(project, status=formatting.status_send_failed(reason),
                                          bid=result["rendered"]),
        keyboards.draft_keyboard(project.id, result["version"], can_place=True, url=project.url, retry_send=True),
    )


def sent_view(project: Project, result: dict, tz: str | None, *, auto: bool = False) -> View:
    return (
        formatting.format_project_message(project, status=formatting.status_sent(tz, auto=auto),
                                          bid=result["rendered"]),
        keyboards.hide_keyboard(),
    )


def prepare_failed_view(project: Project, reason: str) -> View:
    return (formatting.format_project_message(project, status=formatting.status_prepare_failed(reason)),
            keyboards.prepare_failed_keyboard(project.id))


# --- Autopilot ---


def autopilot_view(pilot: autopilot.Autopilot, settings: Settings, *, sent_today: int | None,
                   signed_in: bool | None) -> View:
    skill_ids = [category.skill_id for category in settings.categories]
    return (formatting.format_autopilot(pilot, skill_ids, sent_today=sent_today, signed_in=signed_in),
            keyboards.autopilot_keyboard(pilot, watch_url=settings.fh_remote_url, needs_login=signed_in is False))


def limit_presets(settings: Settings, pilot: autopilot.Autopilot) -> tuple[int, ...]:
    """The presets plus the server default and the current value, so both stay reachable."""
    values = {*autopilot.LIMIT_PRESETS, settings.fh_auto_submit_daily_limit, pilot.daily_limit}
    return tuple(sorted(values))[:6]
