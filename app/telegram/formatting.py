"""Every text the bot shows. One word per notion: "отклик" (a bid), "черновик"
(a prepared bid that is not sent yet), "ИИ", "биржа"; the user is "ты"."""

import html
import re
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app import autopilot
from app.browser import CLOUDFLARE_CHECK
from app.browser.firefox import PAGE_LOADING
from app.projects import Category, Project

MAX_DESC = 300
CARD_DESC = 1000
MESSAGE_BUDGET = 4000


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 10 < n < 20:
        return many
    n %= 10
    return one if n == 1 else few if 1 < n < 5 else many


def telegram_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _clip_units(text: str, limit: int) -> str:
    """Cut by Telegram's own measure (UTF-16 units), where an emoji counts as two."""
    size = 0
    for index, char in enumerate(text):
        size += 2 if ord(char) > 0xFFFF else 1
        if size > limit:
            return text[:index].rstrip() + "…"
    return text


def duration(seconds: float) -> str:
    """"2 ч 40 мин", for the time a pause still lasts."""
    minutes = max(1, int(seconds + 59) // 60)
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} ч {minutes} мин"
    return f"{hours} ч" if hours else f"{minutes} мин"


def categories_count(n: int) -> str:
    return f"{n} {plural(n, 'категория', 'категории', 'категорий')}"


# --- A project's message: the notification and everything that happens to it ---

STATUS_FITS = "🎯 Подходит"
STATUS_PREPARING = "✍️ Готовлю отклик…"
STATUS_PREPARING_AUTO = "⚡ Готовлю и отправляю отклик…"
STATUS_SENDING = "📨 Отправляю отклик…"
STATUS_REWRITING = "🔄 Переписываю…"
STATUS_BELOW = "✍️ Отклик готовлю ниже, отдельным сообщением"
BID_PLACED = "✅ <b>Отклик отправлен</b>"
BID_MARKED = "✅ <b>Отмечен как отправленный</b>"
NO_CASE_LINE = "⚠️ Нет похожего кейса. Допиши строку в квадратных скобках и отправь сам."


def status_maybe(reason: str | None) -> str:
    return "🤔 Под вопросом" + (f": {html.escape(reason)}" if reason else "")


def status_tier(tier: str, maybe_note: str | None = None) -> str:
    if tier == "core":
        return STATUS_FITS
    if tier == "maybe" or maybe_note is not None:
        return status_maybe(maybe_note)
    return ""


def quote_summary(result: dict) -> str:
    """"300 USD · 3-4 дн." from the generated bid, for the status line."""
    quote = result.get("quote") or {}
    budget = result.get("budget_quote")
    if budget:
        return html.escape(f"{budget['amount']} {budget['currency']} · {budget['days']} дн. · по бюджету заказчика")
    if not quote.get("amount") or not quote.get("currency"):
        return ""
    bits = [f"{quote['amount']} {quote['currency']}"]
    if quote.get("deadline"):
        bits.append(f"{quote['deadline']} дн.")
    return " · ".join(html.escape(str(bit)) for bit in bits)


def status_draft(result: dict, note: str = "") -> str:
    summary = quote_summary(result)
    return "✍️ <b>Черновик готов</b>" + (f" · {summary}" if summary else "") + (f"\n{html.escape(note)}" if note else "")


def status_draft_gap(gap: str) -> str:
    return (f"⚠️ <b>Черновик нужно дописать</b>: {html.escape(gap)}.\n"
            "Скопируй текст, допиши и отправь на бирже.")


def clock(tz: str | None) -> str:
    try:
        return datetime.now(ZoneInfo(tz or "Europe/Kyiv")).strftime("%H:%M")
    except Exception:
        return time.strftime("%H:%M")


def status_sent(tz: str | None, *, auto: bool = False) -> str:
    return f"{BID_PLACED} · {clock(tz)}" + (" · автопилот" if auto else "")


def status_marked(tz: str | None) -> str:
    return f"{BID_MARKED} · {clock(tz)}\nСообщу, когда заказчик выберет исполнителя."


def status_send_failed(reason: str) -> str:
    return f"⚠️ <b>Отклик не отправлен</b>: {html.escape(reason)}"


def status_prepare_failed(reason: str) -> str:
    return f"⚠️ Не получилось подготовить отклик: {html.escape(reason)}"


def status_rewrite_failed(reason: str) -> str:
    return f"⚠️ Не получилось переписать: {html.escape(reason)}"


def submit_error(exc: Exception) -> str:
    """Why the browser could not post the bid, with what to do about it."""
    reason = getattr(exc, "reason", "")
    if reason == "session":
        return ("нужна проверка Cloudflare или вход в Freelancehunt. Нажми «📱 Открыть браузер» "
                "в «Автопилоте», пройди её и нажми «Повторить отправку».")
    if reason == "limit":
        return "дневной лимит откликов исчерпан. Его можно поднять: Автопилот → Лимит."
    if reason == "gap":
        return f"{exc}. Допиши текст и отправь на бирже сам."
    return str(exc)


def format_bid(rendered: str) -> str:
    """A code block: Telegram copies the whole bid with one tap."""
    return f"<pre>{html.escape(rendered)}</pre>"


def project_head(project: Project, *, new: bool = False, desc_limit: int = MAX_DESC,
                 with_time: bool = False) -> list[str]:
    title = f'<a href="{html.escape(project.url, quote=True)}"><b>{html.escape(project.title)}</b></a>'
    meta = [f"💰 {html.escape(project.budget)}" if project.budget else "💰 бюджет не указан"]
    if project.category_name:
        meta.append(f"📂 {html.escape(project.category_name)}")
    if project.relative_time:
        when = html.escape(project.relative_time)
        if with_time and project.absolute_time and project.absolute_time != project.relative_time:
            when += f" ({html.escape(project.absolute_time)})"
        meta.append(f"🕒 {when}")
    parts = [("🆕 " if new else "") + title + "\n" + " · ".join(meta)]
    if desc_limit and project.description:
        parts.append(html.escape(_clip(project.description, desc_limit)))
    return parts


def format_project_message(project: Project, *, status: str = "", bid: str | None = None,
                           bid_html: str | None = None, new: bool = False,
                           desc_limit: int = MAX_DESC, with_time: bool = False) -> str:
    """The project with its current status and, once prepared, the bid's text.
    A long bid drops the description rather than hit Telegram's limit."""
    block = bid_html if bid_html is not None else (format_bid(bid) if bid else "")

    def build(limit: int) -> str:
        parts = project_head(project, new=new, desc_limit=limit, with_time=with_time)
        return "\n\n".join(part for part in (*parts, status, block) if part)

    text = build(desc_limit)
    return text if telegram_length(text) <= MESSAGE_BUDGET else build(0)


def format_project_notification(project: Project, maybe_note: str | None = None,
                                bid_placed: bool | None = None, *, tier: str = "",
                                status: str | None = None) -> str:
    """A new project's notification. status overrides the line under the
    description; otherwise it says how well the project fits (owner only)."""
    if status is None:
        status = BID_PLACED if bid_placed else status_tier(tier, maybe_note)
    return format_project_message(project, status=status, new=True)


_PRE = re.compile(r"<pre>.*?</pre>", re.S)


def bid_block_from(message_html: str) -> str | None:
    """The bid block of an already sent message, to redraw it with a new status."""
    match = _PRE.search(message_html or "")
    return match.group(0) if match else None


REVISION_PROMPT = (
    "🔄 <b>Что поправить в тексте?</b>\n"
    "Напиши одним сообщением. Например: «короче», «без вопросов в конце», "
    "«упомяни опыт с платежами». Цена и срок останутся прежними."
)
REVISION_BAD_TEXT = ("⚠️ Нужен обычный текст до 2000 знаков. Напиши ещё раз "
                     "или нажми «Просто другой вариант».")
REVISION_NO_REPRICE = ("⚠️ Переписываю только текст: цена и срок не меняются. "
                       "Напиши, что поправить в тексте, или нажми «Отмена».")
REVISION_EXPIRED = "Время ожидания правок истекло. Нажми «Переписать» ещё раз."
REVISION_AI_OFF = "ИИ отключён на сервере. Когда его включат, нажми «Переписать» ещё раз."
DELIVERY_FAILED = ("Новый вариант готов, но показать его не получилось. "
                   "Нажми «Повторить»: ИИ заново не вызывается.")
RETRY_INTERRUPTED = "Прошлая попытка прервалась. Правки сохранены, нажми «Повторить»."

LINK_LOAD_FAILED = "Не получилось загрузить проект с Freelancehunt. Попробуй ещё раз через минуту."
LINK_NOT_FOUND = "Такого проекта на Freelancehunt нет. Проверь ссылку."

NEEDS_YOU_GAP = "✍️ Этот отклик сам отправить не могу: его нужно дописать. Текст и кнопки в сообщении выше."
NEEDS_YOU_SEND = "⚠️ Отклик не отправился. Причина и кнопка повтора в сообщении выше."
NEEDS_YOU_PREPARE = "⚠️ Не получилось подготовить отклик на этот проект. Повторить можно кнопкой в сообщении выше."

def autopilot_blocked_alert(cause: str, *, remote: bool = False) -> str:
    """cause: what the browser met, e.g. the Cloudflare check or an expired session.
    remote: the check can be passed from a phone through the bot's link."""
    if cause == PAGE_LOADING:
        return f"⏳ <b>Страница ещё загружается</b>\n{cause}\nОчередь откликов сохранена."
    how = ("Нажми «📱 Открыть браузер», пройди проверку с телефона или войди в аккаунт и нажми «Готово»."
           if remote else
           "Открой браузер на сервере, пройди проверку или войди в аккаунт и нажми кнопку ниже.")
    return ("⚠️ <b>Автопилот остановлен</b>\n"
            f"{html.escape(cause)} Отправить отклик не получилось, пока готовлю черновики.\n\n"
            f"{how}\nГотовые отклики встают в очередь и уйдут сами, как только вход заработает.")


VPN_NOTICE = ("⚠️ <b>Planet VPN не подтвердил подключение через Францию.</b>\n\n"
              "Бот приостановил работу в Chrome. Можешь повторить попытку или открыть браузер "
              "и настроить расширение вручную.\n\n"
              "Если продолжишь без VPN, сайты увидят IP сервера до следующего запуска Chrome.")


REMOTE_OFF = ("Браузер с телефона на сервере не настроен. Открой его с компьютера "
              "(deploy/README.md, «Автоотклик через браузер») и нажми «Я прошёл проверку».")
REMOTE_BUSY = "Сначала дождись проверки входа: она уже идёт."
RESUME_STARTED = "Проверяю вход в открытой вкладке."


def remote_opened(minutes: int, queued: int, *, external: bool = False) -> str:
    if external:
        action = ("Проверь первый отклик и отправь его сам. Нажми «Готово», чтобы сверить очередь."
                  if queued else "Проверь, что открыта вкладка твоего аккаунта. При необходимости войди вручную. "
                  "Нажми «Готово», когда можно продолжать работу в выбранном режиме.")
        return (f"📱 <b>Firefox на сервере</b>\n{action}\n\n"
                f"Через {minutes} мин. доступ к экрану отключится. Firefox останется открыт. Не пересылай ссылку.")
    if queued:
        how = (f"Откликов готово: <b>{queued}</b>. Открой ссылку: форма уже открыта, текст, сумма и срок вписаны. "
               "Проверь и отправь, следующий откроется сам. "
               "В конце нажми «Готово», отправленные отмечу сам.")
    else:
        how = "Открой ссылку на телефоне, пройди проверку Cloudflare или войди в аккаунт, потом нажми «Готово»."
    return ("📱 <b>Браузер открыт</b>\n"
            f"{how}\n\n"
            f"Через {minutes} мин. ссылка отключится. Chrome останется открытым. "
            "После «Готово» можно наблюдать за работой бота до отключения ссылки.\n"
            "Пароль уже в ссылке, не пересылай её.")


REMOTE_WATCHING = ("Экран остаётся подключённым. После подтверждения входа можно наблюдать за работой бота. "
                   "Если проверка не пройдена, закончи её вручную и нажми «Готово» ещё раз.")
REMOTE_CLOSED = "Доступ к экрану отключён. Браузер остался открыт."
REMOTE_EXPIRED = "📱 Ссылка истекла. Браузер остался открыт."


def resume_failed(problem: str, *, timed_out: bool = False, placed: int = 0, left: int = 0) -> str:
    head = "Ссылка на экран истекла. " if timed_out else ""
    if problem == PAGE_LOADING:
        return f"{head}{autopilot_blocked_alert(problem)}"
    if problem == CLOUDFLARE_CHECK:
        done = f"✅ <b>Отправлено тобой: {placed}</b>\n" if placed else ""
        return (f"{done}{head}Ждут отправки: <b>{left}</b>.\n\n"
                "Не удалось подтвердить вход. Во вкладке открыта проверка Cloudflare. "
                "Нажми «📱 Открыть браузер», проверь страницу и нажми «Готово».")
    return ("⚠️ <b>Вход ещё не работает</b>\n"
            f"{head}{html.escape(problem)}\n\n"
            "Открой браузер ещё раз. Очередь откликов сохранена.")


def browser_report(placed: int, left: int, *, timed_out: bool = False) -> str:
    """After a visit in the "browser" mode: what the owner sent and what still waits."""
    lines = ["📱 Ссылка на экран истекла."] if timed_out else []
    if placed:
        lines.append(f"✅ <b>Отправлено тобой: {placed}</b>")
    lines.append(f"Ждут отправки: <b>{left}</b>. Открой браузер ещё раз: они уже будут вписаны в форму." if left
                 else "Очередь пуста. Новые отклики подготовлю и впишу в форму сам.")
    return "\n".join(lines)


def site_limit_alert(cause: str) -> str:
    return ("⏳ <b>Лимит ставок Freelancehunt</b>\n"
            f"{html.escape(cause)}\n\n"
            "Готовые отклики складываю в очередь и отправлю сам, когда лимит снимется.")


def resume_done(*, sent: int, failed: list[tuple[Project, str]], skipped: int, stopped: str,
                left: int, held: int = 0, timed_out: bool = False, resumed: bool = True) -> str:
    if resumed:
        head = "✅ <b>Вход работает, автопилот снова отправляет</b>"
    else:
        head = "📤 <b>Отправил отклики из очереди</b>" if sent else "📤 <b>Очередь откликов</b>"
    lines = [head]
    if timed_out:
        lines.append("Ссылка истекла, вход подтверждён.")
    if sent or failed or skipped or left:
        lines.append(f"Из очереди отправлено: <b>{sent}</b>")
    if skipped:
        lines.append(f"Отклик на проекте уже есть: {skipped}")
    if failed:
        lines += ["", "Не отправились, причина в сообщении проекта:", *_bulk_items(failed)]
    if stopped:
        lines += ["", f"⏹ Остановился: {html.escape(stopped)}"]
        if left:
            lines.append(f"Остались в очереди: {left}. Отправлю сам, когда лимит снимется.")
    elif left > held:
        lines += ["", f"Остались в очереди: {left}. Повторю сам, время видно в «⏳ Очередь»."]
    if held and not stopped:
        lines += ["", f"Сам больше не повторяю: {held}. Они остаются в «⏳ Очередь», отправить можно "
                      "через «📱 Открыть браузер»."]
    return "\n".join(lines)


RECHECK_PASSED = "🛡 Проверил сам: Freelancehunt снова открывается без проверки Cloudflare."


def tries_used(reason: str, tries: int) -> str:
    return f"{reason} Попыток было: {tries}, больше не повторяю. Отклик остаётся в очереди."


QUEUE_WHY = {
    "session": "🛡 проверка Cloudflare или вход",
    "site_limit": "⏳ лимит ставок Freelancehunt",
    "limit": "⏳ дневной лимит бота",
    "failed": "⚠️ сбой браузера",
    "browser": "📱 готов, отправляешь ты",
}


def queued_note(item: dict, retry_minutes: int) -> str:
    """The line under a bid that went to the queue instead of the site."""
    why = item.get("why")
    if why == "browser":
        return "В очереди. Нажми «📱 Открыть браузер» в «⏳ Очередь»: он уже будет вписан в форму, останется отправить."
    if why == "site_limit":
        return "Не отправил: лимит ставок Freelancehunt. В очереди, отправлю сам, когда он снимется."
    if why == "limit":
        return "Не отправил: лимит на сегодня исчерпан. В очереди, отправлю сам, когда лимит позволит."
    if why == "failed":
        cause = (item.get("err") or "сбой браузера.").rstrip(".")
        return f"Не отправил: {cause}. В очереди, повторю сам через {retry_minutes} мин."
    return "Не отправил: нужен вход в Freelancehunt. В очереди, отправлю сам после проверки."


def _when(ts: float, tz: str | None, now: float) -> str:
    try:
        zone = ZoneInfo(tz or "Europe/Kyiv")
    except Exception:
        zone = ZoneInfo("Europe/Kyiv")
    moment = datetime.fromtimestamp(ts, zone)
    same_day = moment.date() == datetime.fromtimestamp(now, zone).date()
    return moment.strftime("%H:%M" if same_day else "%d.%m %H:%M")


QUEUE_SHOWN = 10


def queue_status(*, now: float, tz: str | None, auto: bool, paused: bool, blocked: bool,
                 recheck_at: float | None, recheck_minutes: int, site_until: float,
                 sent_today: int, daily_limit: int, owner_sends: bool = False) -> str:
    """When the queue goes out on its own, or why it does not."""
    if owner_sends:
        return "📱 Нажми «Открыть браузер»: отклики уже будут вписаны в форму, останется отправить."
    if paused:
        return "⏸ Автопилот на паузе: сам не отправляю. Можно нажать «Отправить сейчас»."
    if not auto:
        return "⏸ Автопилот не в режиме «Авто»: сам не отправляю. Можно нажать «Отправить сейчас»."
    if blocked:
        nxt = f", следующая проверка около {_when(recheck_at, tz, now)}" if recheck_at and recheck_at > now else ""
        return (f"🛡 Нужна проверка Cloudflare или вход. Проверяю сам раз в {recheck_minutes} мин{nxt}, без перезагрузки вкладки. "
                "Быстрее: «📱 Открыть браузер» в «Автопилоте».")
    if site_until > now:
        return f"⏳ Лимит ставок Freelancehunt: отправлю после {_when(site_until, tz, now)}."
    if sent_today >= daily_limit:
        return (f"⏳ Дневной лимит бота исчерпан ({sent_today} из {daily_limit}): отправлю завтра "
                "или раньше, если поднять лимит в «Автопилоте».")
    return "▶️ Отправляю сам при ближайшей проверке, раз в минуту."


def format_queue(entries: list[tuple[dict, Project | None]], *, status: str, now: float, tz: str | None,
                 max_tries: int, owner_sends: bool = False) -> str:
    """The queue screen: every waiting bid, why it waits and what happens next."""
    if not entries:
        if owner_sends:
            return ("⏳ <b>Очередь откликов пуста</b>\n\n"
                    "Сюда попадают готовые отклики. В браузере они уже вписаны в форму, отправляешь ты.")
        return ("⏳ <b>Очередь откликов пуста</b>\n\n"
                "Сюда попадают готовые отклики, которые не ушли: проверка Cloudflare, лимит ставок "
                "Freelancehunt или бота, сбой браузера. Я повторяю их сам и пишу, когда отправил.")
    lines = [f"⏳ <b>Очередь откликов</b>: {len(entries)}", status, ""]
    for number, (item, project) in enumerate(entries[:QUEUE_SHOWN], start=1):
        if project is None:
            lines.append(f"{number}. Проект {html.escape(item['id'])}: на бирже его не нашёл. Отклик остаётся в очереди.")
            continue
        link = f'<a href="{html.escape(project.url, quote=True)}">{html.escape(_clip(project.title, 60))}</a>'
        detail = ["⚠️ не отправился" if item.get("hold") else QUEUE_WHY.get(item.get("why"), "⏳ ждёт отправки")]
        if item.get("manual_only"):
            detail = ["☑️ только по выбору"]
        elif item.get("why") == "failed":
            err = (item.get("err") or "").strip()
            if err:
                detail[0] += f": {html.escape(_clip(err, 100))}"
            tries = int(item.get("tries") or 1)
            nxt = item.get("next") or 0
            detail.append("сам больше не повторяю" if item.get("hold") else f"попытка {tries} из {max_tries}, следующая "
                          + (f"в {_when(nxt, tz, now)}" if nxt > now else "при ближайшей проверке"))
        detail.append(f"с {_when(item.get('at') or now, tz, now)}" + (" · кнопкой" if item.get("src") == "manual" else ""))
        lines += [f"{number}. {link}", "    " + " · ".join(detail)]
    if len(entries) > QUEUE_SHOWN:
        lines.append(f"… и ещё {len(entries) - QUEUE_SHOWN}")
    lines += ["", "Через 72 часа с публикации проект переходит в архив. «✖️ N» убирает из очереди, черновик остаётся в его сообщении."]
    return "\n".join(lines)


QUEUE_CLEAR_CONFIRM = ("🗑 <b>Очистить очередь?</b>\n"
                       "Эти отклики не уйдут сами. Черновики останутся в сообщениях проектов.")
QUEUE_SENDING = "Отправляю очередь. Итог пришлю сообщением."
QUEUE_BUSY = "Очередь уже отправляется или идёт проверка входа. Подожди немного."


def autopilot_limit_alert(limit: int) -> str:
    return (f"⚡ <b>Лимит на сегодня исчерпан</b>: {limit} из {limit}\n"
            "До завтра готовлю черновики, отправляешь кнопкой.")


# --- The main screen ---


def _pause_line(until: float | None, now: float) -> str:
    if until and until > now:
        return f"⏸ <b>На паузе</b> · ещё {duration(until - now)}"
    return "⏸ <b>На паузе</b>, пока не включишь"


def autopilot_state(pilot: autopilot.Autopilot, now: float | None = None) -> str:
    """One word for the status line: what the autopilot does right now."""
    now = time.time() if now is None else now
    mode = pilot.effective_mode
    if mode == autopilot.MODE_OFF:
        return "выключен"
    if pilot.paused(now):
        if pilot.pause_until == autopilot.PAUSE_FOREVER:
            return "на паузе"
        return f"на паузе, ещё {duration(pilot.pause_until - now)}"
    if mode == autopilot.MODE_AUTO and pilot.blocked:
        return "остановлен, нужен вход"
    if mode == autopilot.MODE_BROWSER:
        return "заполняю формы, отправляешь ты"
    return "отправляю сам" if mode == autopilot.MODE_AUTO else "готовлю черновики"


def format_main(*, categories: int, muted: int, active: bool, pause_until: float | None = None,
                pilot: autopilot.Autopilot | None = None, sent_today: int | None = None,
                manual_today: int | None = None, todo: int | None = None, ai_on: bool = True,
                now: float | None = None, balance: dict | None = None,
                updated: float | None = None, tz: str | None = None) -> str:
    """pilot is None for a subscriber: the screen then has no bid lines.
    updated: when the numbers were read; the screen redraws itself every minute."""
    now = time.time() if now is None else now
    footer = [] if updated is None else ["", f"<i>🔄 Обновлено в {updated_at(updated, tz)}, обновляю раз в минуту</i>"]
    if not active:
        head = _pause_line(pause_until, now)
    elif categories:
        head = f"🟢 <b>Слежу за проектами</b> · {categories_count(categories)}"
    else:
        head = "⚪️ <b>Категории не выбраны</b>\nДобавь хотя бы одну, и я начну присылать проекты."
    lines = [head]
    if pilot is None:
        if active and categories:
            lines.append("\nНовые проекты из твоих категорий приходят в этот чат.")
        if muted:
            lines.append(f"🔕 Без уведомлений: {categories_count(muted)}")
        return "\n".join(lines + footer)
    lines.append("")
    lines.append(f"⚡ Автопилот: <b>{autopilot_state(pilot, now)}</b>")
    if sent_today is not None:
        lines.append(f"📨 Сегодня отправлено: <b>{sent_today} из {pilot.daily_limit}</b>")
        if manual_today is not None and sent_today:
            by_hand = min(manual_today, sent_today)
            lines.append(f"      автопилот сам: <b>{sent_today - by_hand}</b> · по кнопке: <b>{by_hand}</b>")
    if todo is not None:
        lines.append(f"🎯 Без отклика: <b>{todo}</b>")
    if balance is not None:
        lines.append(f"💳 Баланс API: <b>{balance_text(balance)}</b>"
                     + ("" if balance["left"] is not None or balance["empty"] else " · «Отклики» → «Расходы»"))
    if muted:
        lines.append(f"🔕 Без уведомлений: {categories_count(muted)}")
    warnings = []
    if balance is not None and balance["empty"]:
        warnings.append("⚠️ На счёте Anthropic закончились деньги: фильтр и отклики не работают. Пополни баланс.")
    elif balance is not None and balance["left"] is not None and balance["left"] <= 0:
        warnings.append("⚠️ По моим подсчётам баланс API на нуле. Сверь его в консоли Anthropic.")
    if not ai_on:
        warnings.append("⚠️ ИИ отключён на сервере: фильтр и отклики не работают.")
    elif pilot.blocked and pilot.effective_mode == autopilot.MODE_AUTO:
        queued = f" В очереди: {pilot.queued}." if pilot.queued else ""
        warnings.append("⚠️ Нужна проверка Cloudflare или вход в Freelancehunt. Пока готовлю черновики, "
                        f"но не отправляю.{queued} Проверяю открытую вкладку без перезагрузки. "
                        "«📱 Открыть браузер» в «Автопилоте».")
    elif (sent_today is not None and sent_today >= pilot.daily_limit
          and pilot.effective_mode == autopilot.MODE_AUTO):
        warnings.append("⚠️ Лимит на сегодня исчерпан. Дальше готовлю черновики.")
    elif pilot.queued and pilot.effective_mode == autopilot.MODE_AUTO:
        warnings.append(f"⏳ В очереди откликов: {pilot.queued}. Отправлю сам, подробности в «⏳ Очередь».")
    elif pilot.queued and pilot.owner_sends:
        warnings.append(f"📱 Готовы к отправке: {pilot.queued}. Открой браузер в «⏳ Очередь», они уже вписаны в форму.")
    if warnings:
        lines += ["", *warnings]
    return "\n".join(lines + footer)


def updated_at(ts: float, tz: str | None) -> str:
    try:
        zone = ZoneInfo(tz or "Europe/Kyiv")
    except Exception:
        zone = ZoneInfo("Europe/Kyiv")
    return datetime.fromtimestamp(ts, zone).strftime("%H:%M:%S")


def format_welcome(category_label: str) -> str:
    return (
        "Привет. Я слежу за новыми проектами на Freelancehunt и присылаю их сюда.\n\n"
        f"Сейчас выбрано: <b>{html.escape(_label(category_label))}</b>.\n"
        "Выбери свои категории. Остальное можно не настраивать."
    )


def _label(value: str) -> str:
    """Keep summaries within Telegram's UTF-16 text budget."""
    return _clip_units(value or "пока не выбраны", 1500)


# --- Projects ---


def format_projects_page(label: str, projects: list[Project], page: int, total_pages: int, total: int,
                         *, hint: str = "", show_category: bool = False,
                         sent_ids: set[str] | None = None, first_number: int = 1) -> str:
    head = f"<b>{html.escape(_label(label))}</b>"
    counter = f"{total} шт." + (f" · стр. {page + 1} из {total_pages}" if total_pages > 1 else "")
    lines = [head, f"{hint} · {counter}" if hint else counter]
    for number, project in enumerate(projects, start=first_number):
        meta = [f"💰 {html.escape(project.budget)}" if project.budget else "💰 не указан"]
        if project.relative_time:
            meta.append(f"🕒 {html.escape(project.relative_time)}")
        if show_category and project.category_name:
            meta.append(f"📂 {html.escape(_clip(project.category_name, 30))}")
        if sent_ids and project.id in sent_ids:
            meta.append("✅ отклик отправлен")
        lines.append(
            f'\n<b>{number}.</b> <a href="{html.escape(project.url, quote=True)}">'
            f"{html.escape(_clip(project.title, 90))}</a>\n" + " · ".join(meta)
        )
    return "\n".join(lines)


def format_projects_page_header(category_label: str, page: int, total_pages: int, total: int) -> str:
    return format_projects_page(category_label, [], page, total_pages, total)


def format_empty_list(label: str, *, todo: bool = False) -> str:
    if todo:
        return f"<b>{html.escape(label)}</b>\n\nВсё разобрано: подходящих проектов без отклика нет."
    return (f"<b>{html.escape(_label(label))}</b>\n\n"
            "Пока пусто. Новые проекты появятся здесь после следующей проверки биржи.")


format_empty_history = format_empty_list

CATEGORY_PICKER = "📂 <b>Какую категорию показать?</b>"


# --- Categories ---


def format_categories(count: int, maximum: int) -> str:
    if not count:
        return ("📂 <b>Категории</b>\n"
                "Пока ни одной. Добавь категорию, и я начну присылать из неё новые проекты.")
    return (
        f"📂 <b>Категории</b> · {count} из {maximum}\n"
        "Из них приходят новые проекты. Нажми на категорию, чтобы настроить.\n"
        "🔔 уведомления включены · 🔕 выключены"
    )


def format_category(category: Category, *, muted: bool, autopilot_line: str = "", notice: str = "") -> str:
    lines = [notice, ""] if notice else []
    lines += [f"📂 <b>{html.escape(category.name)}</b>",
              f"Уведомления: <b>{'выключены' if muted else 'включены'}</b>"]
    if autopilot_line:
        lines.append(f"Автопилот: <b>{autopilot_line}</b>")
    lines.append(f"Номер на бирже: <code>{category.skill_id}</code>")
    if muted:
        lines += ["", "Новые проекты из этой категории не приходят в чат, но видны в «Проектах»."]
    return "\n".join(lines)


def format_category_delete(name: str) -> str:
    return (
        f"🗑 <b>Удалить «{html.escape(name)}»?</b>\n"
        "Проекты из этой категории перестанут приходить, твоё название для неё тоже удалится. "
        "Вернуть категорию можно через «Добавить»."
    )


def format_category_add(count: int, maximum: int, *, has_known: bool) -> str:
    body = ("Нажми на категорию, чтобы добавить. Можно несколько подряд." if has_known
            else "Все известные категории уже добавлены. Другую можно добавить по номеру.")
    return f"➕ <b>Добавить категорию</b> · сейчас {count} из {maximum}\n{body}"


def format_category_by_id(error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        "⌨️ <b>Категория по номеру</b>\n"
        "У каждой категории Freelancehunt есть номер. Открой её в списке проектов на сайте "
        "и скопируй ссылку из адресной строки: номер стоит в конце, после «skills[]=».\n\n"
        "Пришли номер или ссылку целиком. Например: <code>180</code>"
    )


def format_category_rename(name: str, error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        "✏️ <b>Название категории</b>\n"
        f"Сейчас: <b>{html.escape(name)}</b>\n\n"
        "Пришли новое название, до 80 знаков. Его видишь только ты."
    )


# --- Autopilot ---

MODE_NAMES = {autopilot.MODE_AUTO: "Полный автопилот", autopilot.MODE_BROWSER: "Браузер",
              autopilot.MODE_DRAFT: "Черновики", autopilot.MODE_OFF: "Выключен"}
MAYBE_NAMES = {autopilot.MAYBE_NOTIFY: "только уведомляю", autopilot.MAYBE_DRAFT: "готовлю черновик",
               autopilot.MAYBE_SKIP: "не присылаю"}


def budget_name(pilot: autopilot.Autopilot) -> str:
    if not pilot.min_budget:
        return "любой"
    return f"от {pilot.min_budget:,} ₴".replace(",", " ") + ("" if pilot.bid_without_budget else ", без бюджета не беру")


def autopilot_categories_name(pilot: autopilot.Autopilot, skill_ids: list[int]) -> str:
    on = sum(1 for skill_id in skill_ids if skill_id not in pilot.off_skill_ids)
    return "все" if on == len(skill_ids) else f"{on} из {len(skill_ids)}"


def format_autopilot(pilot: autopilot.Autopilot, skill_ids: list[int], *, sent_today: int | None,
                     signed_in: bool | None, now: float | None = None) -> str:
    now = time.time() if now is None else now
    lines = [
        "⚡ <b>Автопилот</b>",
        {
            autopilot.MODE_AUTO: "Сам готовлю отклик, заполняю текст, сумму и срок и отправляю ставку. "
                                 "Если сайт попросит проверку, остановлю отправку и сообщу тебе.",
            autopilot.MODE_BROWSER: "Заполняю форму, ты проверяешь её и отправляешь ставку.",
            autopilot.MODE_DRAFT: "Готовлю текст, цену и срок. Ты решаешь, что отправить.",
            autopilot.MODE_OFF: "Только уведомляю о новых проектах.",
        }[pilot.effective_mode],
    ]
    if pilot.effective_mode != autopilot.MODE_OFF and pilot.paused(now):
        left = "" if pilot.pause_until == autopilot.PAUSE_FOREVER else f", ещё {duration(pilot.pause_until - now)}"
        lines += ["", f"⏸ На паузе{left}. Проекты приходят, отклики не готовлю."]
    lines += ["", f"Режим: <b>{MODE_NAMES[pilot.effective_mode]}</b>"]
    if sent_today is not None:
        lines.append(f"Сегодня отправлено: <b>{sent_today} из {pilot.daily_limit}</b>")
    lines += [
        f"Категории: <b>{autopilot_categories_name(pilot, skill_ids)}</b>",
        f"Под вопросом: <b>{MAYBE_NAMES[pilot.maybe]}</b>",
        f"Бюджет: <b>{budget_name(pilot)}</b>",
    ]
    if signed_in is not None:
        state = "ожидаю подтверждения" if pilot.blocked or not signed_in else "в порядке"
        lines.append(f"Вход в Freelancehunt: <b>{state}</b>")
    else:
        lines += ["", "Режим «Авто» недоступен: на сервере не включена отправка откликов."]
    return "\n".join(lines)


def format_autopilot_confirm(pilot: autopilot.Autopilot, skill_ids: list[int]) -> str:
    return (
        "⚡ <b>Включить полный автопилот?</b>\n"
        "Для подходящих проектов не старше 72 часов я сам подготовлю текст, заполню сумму и срок и отправлю ставку от твоего имени.\n\n"
        f"Лимит: до {pilot.daily_limit} в день\n"
        f"Категории: {autopilot_categories_name(pilot, skill_ids)}\n"
        f"Бюджет: {budget_name(pilot)}\n\n"
        "Каждый отправленный отклик покажу в чате."
    )


def format_autopilot_limit(pilot: autopilot.Autopilot, sent_today: int | None) -> str:
    today = f"\n\nСегодня: {sent_today} из {pilot.daily_limit}. Счётчик обнуляется в полночь." if sent_today is not None else ""
    return (
        "🎚 <b>Дневной лимит</b>\n"
        "Сколько откликов в день бот может отправить на биржу: и сам, и по твоей кнопке. "
        "Когда лимит исчерпан, до конца дня готовлю только черновики." + today
    )


AUTOPILOT_CATEGORIES = (
    "📂 <b>Категории автопилота</b>\n"
    "В отмеченных категориях автопилот работает. Из остальных проекты приходят обычным уведомлением."
)
AUTOPILOT_MAYBE = (
    "🤔 <b>Проекты под вопросом</b>\n"
    "Это проекты, в которых ИИ не уверен: тема близкая, но есть сомнение. Причину пишу в уведомлении. "
    "Сам на такие проекты не откликаюсь."
)
AUTOPILOT_BUDGET = (
    "💰 <b>Минимальный бюджет</b>\n"
    "На проекты дешевле автопилот не откликается: они приходят обычным уведомлением. "
    "На цену в твоём отклике это не влияет."
)
AUTOPILOT_PAUSE = (
    "⏸ <b>Пауза автопилота</b>\n"
    "Проекты продолжат приходить, но отклики я готовить и отправлять не буду. Режим и настройки сохранятся."
)

# --- Bids section ---


def format_bids(*, sent_today: int | None, limit: int, todo: int | None) -> str:
    lines = ["✍️ <b>Отклики</b>", ""]
    if sent_today is not None:
        lines.append(f"Сегодня отправлено: <b>{sent_today} из {limit}</b>")
    if todo is not None:
        lines.append(f"Без отклика: <b>{todo}</b> "
                     + plural(todo, "подходящий проект", "подходящих проекта", "подходящих проектов"))
    lines += ["", "Можно прислать сюда ссылку на любой проект Freelancehunt: подготовлю отклик."]
    return "\n".join(lines)


def format_report(title: str, report: str) -> str:
    return f"{title}\n\n{html.escape(_clip_units(report, 3500))}"


STATS_TITLE = "📊 <b>Статистика откликов</b>"
COSTS_TITLE = "💳 <b>Расходы на ИИ</b>"

# --- API balance: entered by the owner, the bot subtracts what it spends ---

LOW_BALANCE = Decimal("1")
BALANCE_BAD = "⚠️ Не понял сумму. Пришли число в долларах, например 25 или 12.50."


def balance_text(balance: dict) -> str:
    """The balance in a few words, for the main screen."""
    if balance["empty"]:
        return "закончился"
    if balance["left"] is None:
        return "не указан"
    left = max(balance["left"], Decimal(0))
    return f"≈ ${left:.2f}" + (" · мало" if left < LOW_BALANCE else "")


def _balance_details(balance: dict | None, tz: str | None) -> list[str]:
    if balance is None:
        return []
    lines = [f"Баланс API: <b>{balance_text(balance)}</b>"]
    if balance["left"] is not None:
        try:
            when = datetime.fromtimestamp(balance["since"], ZoneInfo(tz or "Europe/Kyiv")).strftime("%d.%m %H:%M")
        except Exception:
            when = time.strftime("%d.%m %H:%M", time.localtime(balance["since"]))
        lines.append(f"Указан ${balance['start']:.2f} {when}, с тех пор потрачено ${balance['spent']:.2f}.")
    return lines


def format_costs(report: str, balance: dict | None, tz: str | None, notice: str = "") -> str:
    head = [notice, ""] if notice else []
    details = _balance_details(balance, tz)
    return "\n".join([*head, COSTS_TITLE, *([""] + details if details else []), "",
                      html.escape(_clip_units(report, 3300))])


def format_balance_input(balance: dict | None, tz: str | None, error: str = "") -> str:
    lines = [error, ""] if error else []
    lines += ["💳 <b>Баланс API</b>",
              "Anthropic не отдаёт баланс программам, поэтому я веду его сам: ты присылаешь остаток "
              "из консоли Anthropic (раздел Billing), а я вычитаю всё, что трачу на фильтр и отклики. "
              "После пополнения пришли новый остаток.",
              "Считаю только расходы этого бота: если ключ используется где-то ещё, сверяй с консолью.",
              "", *_balance_details(balance, tz), "",
              "Пришли сумму в долларах. Например: <code>25</code> или <code>12.50</code>"]
    return "\n".join(lines)


# --- One button: bid on every project without a bid ---

BULK_ITEMS = 8


def format_bulk_confirm(count: int, sent_today: int | None, limit: int, *, owner_sends: bool = False) -> str:
    lines = ["⚡ <b>Откликнуться на все</b>",
             f"Без отклика: <b>{count}</b> "
             + plural(count, "подходящий проект", "подходящих проекта", "подходящих проектов")]
    left = None if sent_today is None else max(0, limit - sent_today)
    if left is not None:
        lines.append(f"Лимит на сегодня: осталось <b>{left} из {limit}</b>")
    lines.append("")
    if left == 0:
        lines.append("Лимит на сегодня исчерпан. Поднять его можно в «Автопилот» → «Лимит».")
    else:
        lines.append("На каждый проект подготовлю отклик и "
                     + ("впишу его в форму, отправишь в браузере. " if owner_sends else "сразу отправлю. ")
                     + "Если своей цены нет, ставлю бюджет "
                     "заказчика. Отклик без цены и бюджета или с незаполненным местом не отправляю: "
                     "покажу его в итоге.")
    return "\n".join(lines)


def format_bulk_progress(number: int, total: int, sent: int, title: str) -> str:
    return (f"⚡ <b>Откликаюсь на все</b> · {number} из {total}\n"
            f"Отправлено: <b>{sent}</b>\n\n"
            f"Сейчас: {html.escape(_clip(title, 90))}")


def bulk_stop_reason(exc: Exception) -> str:
    """Why the whole pass ends, not just one bid."""
    if getattr(exc, "reason", "") == "limit":
        return "дневной лимит откликов исчерпан. Поднять его можно в «Автопилот» → «Лимит»."
    if getattr(exc, "reason", "") == "site_limit":
        return str(exc)
    return f"{exc} Пройди проверку («Автопилот» → «📱 Открыть браузер») и запусти ещё раз."


def _bulk_items(items: list[tuple[Project, str]]) -> list[str]:
    lines = [f'• <a href="{html.escape(project.url, quote=True)}">{html.escape(_clip(project.title, 60))}</a>'
             + (f": {html.escape(_clip(reason, 120))}" if reason else "")
             for project, reason in items[:BULK_ITEMS]]
    if len(items) > BULK_ITEMS:
        lines.append(f"… и ещё {len(items) - BULK_ITEMS}")
    return lines


def format_bulk_summary(*, sent: int, needs: list[tuple[Project, str]], failed: list[tuple[Project, str]],
                        skipped: int = 0, stopped: str = "", left: int = 0,
                        queued: list[tuple[Project, str]] | None = None) -> str:
    # The "browser" mode: the bids are ready, the owner sends them.
    yours = bool(queued) and all(why == QUEUE_WHY["browser"] for _, why in queued)
    if yours:
        lines = ["⚡ <b>Отклики готовы</b>"]
    else:
        lines = ["⚡ <b>Отклики отправлены</b>" if sent else "⚡ <b>Ни один отклик не ушёл</b>",
                 f"✅ Отправлено: <b>{sent}</b>"]
    if queued:
        lines += ["", ("📱 Готовы, отправь через браузер в «⏳ Очередь»" if yours else "⏳ В очереди, отправлю сам")
                  + f": <b>{len(queued)}</b>", *_bulk_items(queued)]
    if needs:
        lines += ["", f"✍️ Нужен ты: <b>{len(needs)}</b>", *_bulk_items(needs)]
    if failed:
        lines += ["", f"⚠️ Не получилось: <b>{len(failed)}</b>", *_bulk_items(failed)]
    if skipped:
        lines += ["", f"⏭ Отклик уже был: {skipped}"]
    if stopped:
        lines += ["", f"⏹ Остановился: {html.escape(stopped)}"]
        if left:
            lines.append(f"Не дошёл до {left} " + plural(left, "проекта", "проектов", "проектов") + ".")
    if needs or failed:
        lines += ["", "Эти проекты остались в «Без отклика»."]
    return "\n".join(lines)

# --- Profile and bid style ---


def format_profile(profile: dict, *, owner: bool = False, rules: int | None = None,
                   examples: int | None = None, cases: int | None = None, notice: str = "") -> str:
    name = html.escape(profile.get("name") or "") or "не указано"
    url = html.escape(profile.get("portfolio_url") or "") or "не указано"
    head = [notice, ""] if notice else []
    if not owner:
        return "\n".join([*head, "👤 <b>Профиль</b>", "", f"Имя: <b>{name}</b>", f"Портфолио: {url}"])
    lines = [*head, "👤 <b>Профиль и стиль откликов</b>", "Всё здесь влияет только на твои отклики.", "",
             f"Имя: <b>{name}</b>", f"Портфолио: {url}"]
    if rules is not None:
        lines.append(f"Правила откликов: {f'заданы, {rules} зн.' if rules else 'не заданы'}")
    if examples is not None:
        lines.append(f"Примеры откликов: {examples} шт.")
    if cases is not None:
        lines.append(f"Кейсы: {cases} шт.")
    return "\n".join(lines)


def format_profile_name(current: str, error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        "✏️ <b>Имя</b>\n"
        "Так ИИ подписывает твои отклики.\n"
        f"Сейчас: <b>{html.escape(current) or 'не указано'}</b>\n\n"
        "Пришли имя одним сообщением, до 80 знаков."
    )


def format_profile_url(current: str, error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        "🔗 <b>Портфолио</b>\n"
        "Ссылка, которую ИИ вставляет в отклики.\n"
        f"Сейчас: {html.escape(current) or 'не указано'}\n\n"
        "Пришли ссылку, которая начинается с https://"
    )


def format_rules(rules: str, notice: str = "") -> str:
    body = html.escape(_clip_units(rules, 3000)) or "Правила пока не заданы."
    return (notice + "\n\n" if notice else "") + (
        "📝 <b>Правила откликов</b>\n"
        "Твоя инструкция для ИИ: опыт, тон, язык, чего не писать. Применяется к каждому новому отклику.\n\n"
        f"<blockquote expandable>{body}</blockquote>"
    )


def format_rules_edit(error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        "📝 <b>Новые правила откликов</b>\n"
        "Пришли текст одним сообщением, до 3500 знаков. Он заменит текущий целиком.\n"
        "Имя и портфолио писать не нужно: они берутся из профиля."
    )


def format_examples(count: int | None, notice: str = "") -> str:
    now = f" Сейчас примеров: <b>{count}</b>." if count is not None else ""
    return (notice + "\n\n" if notice else "") + (
        "📑 <b>Примеры откликов</b>\n"
        f"Образцы, на стиль которых ИИ равняется: длина, структура, обороты.{now}\n\n"
        "Чтобы изменить, скачай файл, поправь и загрузи обратно."
    )


def format_cases(count: int | None, notice: str = "") -> str:
    now = f" Сейчас кейсов: <b>{count}</b>." if count is not None else ""
    return (notice + "\n\n" if notice else "") + (
        "🗂 <b>Мои кейсы</b>\n"
        f"Факты о твоих проектах: что делал, цифры, гарантия, бонус. ИИ берёт их в отклик "
        f"и ничего не придумывает сверх.{now}\n\n"
        "Чтобы изменить, скачай файл, поправь и загрузи обратно."
    )


def format_upload(what: str, error: str = "") -> str:
    return (error + "\n\n" if error else "") + (
        f"📤 <b>Загрузка: {what}</b>\n"
        "Пришли файл одним сообщением. Он заменит текущий целиком."
    )


EXAMPLES_FILE_CAPTION = "Примеры откликов. Поправь и загрузи через «Загрузить новый»."
CASES_FILE_CAPTION = "Мои кейсы. Поправь и загрузи через «Загрузить новый»."

# --- Pause ---

PAUSE_SCREEN = (
    "⏸ <b>Пауза</b>\n"
    "Пока пауза, новые проекты не приходят и отклики не отправляются. Настройки сохраняются. "
    "После паузы пришлю свежие проекты, которые вышли за это время.\n\n"
    "На сколько остановить?"
)
STOPPED = "⏸ Поставил на паузу. Проекты не приходят, настройки сохранены."
