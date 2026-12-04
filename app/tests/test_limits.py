from promo.limits import DAY_MS, Claim, blocked_reason

NOW = 1_000 * DAY_MS


def test_no_claim_or_free_is_available():
    assert blocked_reason(None, 30, NOW) is None
    assert blocked_reason(Claim("free", None, None, None), 30, NOW) is None


def test_live_reservation_blocks_others_but_not_its_owner():
    c = Claim("reserved", "O-1", NOW - 1000, NOW + 60_000)
    assert blocked_reason(c, 30, NOW).startswith("customer_limit:held_by_pending_order:O-1")
    assert blocked_reason(c, 30, NOW, order_id="O-1") is None


def test_abandoned_reservation_expires_without_any_job():
    assert blocked_reason(Claim("reserved", "O-1", NOW - 10**6, NOW - 1), 30, NOW) is None


def test_consumed_blocks_for_exactly_the_window():
    c = Claim("consumed", "O-1", NOW - 30 * DAY_MS + 1, None)
    assert blocked_reason(c, 30, NOW) == "customer_limit:once_per_30_days:redeemed_by:O-1"
    assert blocked_reason(Claim("consumed", "O-1", NOW - 30 * DAY_MS, None), 30, NOW) is None
