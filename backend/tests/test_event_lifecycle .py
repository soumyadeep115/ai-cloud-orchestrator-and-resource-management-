"""Lifecycle states are derived from the clock; no state has to 'fire' on time."""

from datetime import datetime, timedelta, timezone

import pytest

from app.services import event_lifecycle as lc

START = datetime(2026, 10, 25, 10, 0, tzinfo=timezone.utc)
END = START + timedelta(hours=1)
LEAD = 600


def st(now, enabled=True, cancelled=False):
    return lc.compute_status(enabled, cancelled, START, END, now, LEAD)


def test_all_five_states_in_order():
    assert st(START - timedelta(seconds=LEAD + 1)) == lc.SCHEDULED
    assert st(START - timedelta(seconds=LEAD)) == lc.PREPARING           # boundary: lead window opens
    assert st(START - timedelta(seconds=1)) == lc.PREPARING
    assert st(START) == lc.ACTIVE                                        # boundary: start
    assert st(END - timedelta(seconds=1)) == lc.ACTIVE
    assert st(END) == lc.COMPLETED                                       # boundary: end is exclusive


def test_disabled_and_cancelled():
    mid = START + timedelta(minutes=5)
    assert st(mid, enabled=False) == lc.DISABLED
    assert st(START - timedelta(seconds=60), enabled=False) == lc.DISABLED
    assert st(mid, cancelled=True) == lc.CANCELLED
    assert st(mid, enabled=False, cancelled=True) == lc.CANCELLED        # cancelled wins
    assert st(END + timedelta(hours=1), enabled=False) == lc.COMPLETED   # a finished event is just finished


def test_naive_datetimes_are_treated_as_utc():
    naive_start = START.replace(tzinfo=None)
    assert lc.compute_status(True, False, naive_start, naive_start + timedelta(hours=1), START, LEAD) == lc.ACTIVE


def test_only_preparing_and_active_may_scale():
    assert set(lc.SCALING_STATUSES) == {lc.PREPARING, lc.ACTIVE}


def test_restart_recovery_is_just_recomputation():
    # the process was down through the whole preparing window: first look is already 'active'
    assert st(START + timedelta(minutes=3)) == lc.ACTIVE
    # ... or it was down until after the event: never scales
    assert st(END + timedelta(minutes=3)) == lc.COMPLETED