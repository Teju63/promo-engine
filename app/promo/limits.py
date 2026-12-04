"""Once-per-N-days customer limits: the one rule for reading a claim row, used at quote time
(read-only, advisory) and at redemption time (under a row lock, authoritative)."""
from dataclasses import dataclass

DAY_MS = 86_400_000


@dataclass(frozen=True)
class Claim:
    status: str                 # free | reserved | consumed
    order_id: str | None
    claimed_ms: int | None
    hold_expires_ms: int | None


def blocked_reason(claim: Claim | None, window_days: int, now_ms: int, order_id: str | None = None) -> str | None:
    """None if the offer is available to `order_id` now, else a reason for the trace.

    A reservation by a pending order blocks others only until it expires, so an abandoned
    order frees the offer by itself: no sweeper job, no API call.
    """
    if claim is None or claim.status == "free":
        return None
    if order_id is not None and claim.order_id == order_id:
        return None
    if claim.status == "reserved":
        if claim.hold_expires_ms is not None and claim.hold_expires_ms > now_ms:
            return f"customer_limit:held_by_pending_order:{claim.order_id}"
        return None
    if now_ms - claim.claimed_ms < window_days * DAY_MS:
        return f"customer_limit:once_per_{window_days}_days:redeemed_by:{claim.order_id}"
    return None
