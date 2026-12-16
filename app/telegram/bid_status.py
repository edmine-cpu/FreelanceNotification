"""Whether the owner already has a bid on a project, for the project card."""

import logging

from app.ai.store import AIStore
from app.projects import Project

log = logging.getLogger(__name__)


async def bid_placed(ai_store: AIStore | None, source, user_id: int, project: Project) -> bool:
    """Marked in the bot, or found among the account's bids on Freelancehunt
    (e.g. placed by hand on the site). A bid found on the site is also marked
    in the bot, so the outcome tracker reports on it."""
    if ai_store is not None and ai_store.bid_sent(user_id, project.id):
        return True
    if source is None or not hasattr(source, "has_my_bid"):
        return False
    try:
        found = await source.has_my_bid(project.id, project.published_ts)
    except Exception:
        log.warning("could not check own bid on project %s", project.id)
        return False
    if found and ai_store is not None:
        ai_store.mark_bid_sent(user_id, project.id)
    return found
