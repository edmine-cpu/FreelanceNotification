"""Bid eligibility is measured from publication, never from draft creation."""

import time

MAX_AGE = 72 * 3600


def expired(published_ts: int, now: float | None = None) -> bool:
    return published_ts > 0 and (time.time() if now is None else now) - published_ts > MAX_AGE


def can_bid(published_ts: int) -> bool:
    return published_ts > 0 and not expired(published_ts)
