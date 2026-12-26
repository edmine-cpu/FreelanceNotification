"""The owner's autopilot settings: what the bot does with a matching project.

The settings live in the user's StateStore preferences and are changed from the
bot. They decide only *whether* a bid is prepared or sent; the bid's text and
price come from app.ai and are not affected.
"""

import time
from dataclasses import dataclass
from decimal import Decimal

from app.ai.pricing import parse_budget
from app.projects import Project

MODE_OFF = "off"      # notifications only
MODE_DRAFT = "draft"  # the bid is prepared, the owner sends it with a button
MODE_AUTO = "auto"    # the bid is prepared and sent
# The bid is prepared and written into the form of the remote browser; only the owner sends it.
MODE_BROWSER = "browser"
MODES = (MODE_OFF, MODE_DRAFT, MODE_AUTO, MODE_BROWSER)

# What to do with projects the filter is unsure about.
MAYBE_NOTIFY = "notify"
MAYBE_DRAFT = "draft"
MAYBE_SKIP = "skip"
MAYBE_MODES = (MAYBE_NOTIFY, MAYBE_DRAFT, MAYBE_SKIP)

LIMIT_PRESETS = (5, 10, 20, 30, 50)
MAX_LIMIT = 200
BUDGET_PRESETS = (0, 1000, 3000, 5000, 10000)  # UAH; 0 = any
PAUSE_FOREVER = float("inf")

# Decisions for one project.
ACT_NONE = ""
ACT_DRAFT = "draft"
ACT_AUTO = "auto"
ACT_QUEUE = "queue"  # prepare and put in the queue for the owner's browser


@dataclass(frozen=True)
class Autopilot:
    mode: str
    daily_limit: int
    off_skill_ids: frozenset[int] = frozenset()
    # False when the server has no signed-in browser: "auto" and "browser" then work as "draft".
    can_submit: bool = False
    maybe: str = MAYBE_NOTIFY
    min_budget: int = 0
    bid_without_budget: bool = True
    pause_until: float = 0
    # "session": Freelancehunt asked to sign in again; bids are only prepared.
    blocked: str = ""
    # Complete bids waiting for the block to lift (app.telegram.bid_queue).
    queued: int = 0

    def paused(self, now: float | None = None) -> bool:
        return self.pause_until > (time.time() if now is None else now)

    @property
    def effective_mode(self) -> str:
        return MODE_DRAFT if self.mode in (MODE_AUTO, MODE_BROWSER) and not self.can_submit else self.mode

    @property
    def owner_sends(self) -> bool:
        """The bot never sends a bid itself: it fills the forms, the owner presses "send"."""
        return self.effective_mode == MODE_BROWSER

    def budget_fits(self, project: Project, rates: dict[str, float] | None = None) -> bool:
        if not self.min_budget:
            return True
        amount = budget_uah(project.budget, rates or {})
        return self.bid_without_budget if amount is None else amount >= self.min_budget

    def decide(self, project: Project, tier: str, *, rates: dict[str, float] | None = None,
               now: float | None = None) -> str:
        """ACT_AUTO: prepare and send; ACT_QUEUE: prepare for the owner's browser;
        ACT_DRAFT: prepare only; ACT_NONE: just notify."""
        mode = self.effective_mode
        if mode == MODE_OFF or self.paused(now) or project.skill_id in self.off_skill_ids:
            return ACT_NONE
        if tier == "maybe":
            # Never sent without the owner: the filter itself is unsure.
            return ACT_DRAFT if self.maybe == MAYBE_DRAFT else ACT_NONE
        if tier != "core" or not self.budget_fits(project, rates):
            return ACT_NONE
        if mode == MODE_BROWSER:
            return ACT_QUEUE
        return ACT_AUTO if mode == MODE_AUTO and not self.blocked else ACT_DRAFT


def budget_uah(raw: str, rates: dict[str, float]) -> Decimal | None:
    """The project's budget in UAH for the minimum-budget check; None when it
    is missing or in a currency without a known rate. rates: units per 1 USD."""
    amount, currency = parse_budget(raw or "")
    if amount is None:
        return None
    if currency in ("", "UAH"):
        return amount
    usd = {"USD": 1.0, **rates}
    if currency not in usd or "UAH" not in usd:
        return None
    return amount / Decimal(str(usd[currency])) * Decimal(str(usd["UAH"]))


def resolve(prefs: dict, *, default_limit: int, can_submit: bool, draft_default: bool = False) -> Autopilot:
    """Preferences over the server defaults. Without a saved mode the bot keeps
    doing what the server configuration asked for before the setting existed."""
    mode = prefs.get("autopilot_mode")
    if mode not in MODES:
        mode = MODE_AUTO if can_submit else (MODE_DRAFT if draft_default else MODE_OFF)
    limit = prefs.get("autopilot_limit")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        limit = default_limit
    raw_off = prefs.get("autopilot_off_skills")
    off = frozenset(x for x in raw_off if type(x) is int) if isinstance(raw_off, list) else frozenset()
    maybe = prefs.get("autopilot_maybe")
    budget = prefs.get("autopilot_min_budget")
    pause = prefs.get("autopilot_pause_until")
    if pause == "inf":
        pause = PAUSE_FOREVER
    blocked = prefs.get("autopilot_blocked")
    return Autopilot(
        mode=mode, daily_limit=limit, off_skill_ids=off, can_submit=can_submit,
        maybe=maybe if maybe in MAYBE_MODES else MAYBE_NOTIFY,
        min_budget=budget if type(budget) is int and budget > 0 else 0,
        bid_without_budget=prefs.get("autopilot_no_budget") is not False,
        pause_until=float(pause) if isinstance(pause, (int, float)) and not isinstance(pause, bool) else 0,
        blocked=blocked if isinstance(blocked, str) else "",
        queued=len(prefs["autopilot_queue"]) if isinstance(prefs.get("autopilot_queue"), list) else 0,
    )


async def load(store, settings, bidder) -> Autopilot:
    """The current settings of the user behind `store`."""
    return resolve(
        await store.prefs(),
        default_limit=getattr(settings, "fh_auto_submit_daily_limit", 20),
        can_submit=bidder is not None,
        draft_default=getattr(settings, "ai_auto_bid", False),
    )
