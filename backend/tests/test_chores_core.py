from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app.core.chores as chores_module
from app.core.chores import (
    DueStatus,
    RecurrenceRule,
    advance_anchor,
    days_since,
    days_until_due,
    due_slots,
    due_status,
    end_of_local_day,
    first_occurrence,
    first_slot_on_or_after,
    local_day_bounds,
    next_occurrence_after,
    next_slot_after,
    slot_index,
    snap_to_slot,
    start_date_window,
)
from app.models import RepeatPeriod

# Every case here predates household timezones and was written against a UTC day, so they all
# pass UTC explicitly and keep asserting exactly what they always did. The zone-specific
# behaviour lives in test_timezones.py, which is where a non-UTC zone belongs.
UTC_ZONE = ZoneInfo("UTC")

# Monday-first weekday ordinals, as `date.weekday()` numbers them (NOT ISO-8601's 1..7).
# Naming them here is also what pins 0 = Monday for the whole suite.
MON, TUE, WED, THU, FRI, SAT, SUN = range(7)

# July 2026, for reading the dates below: Mondays fall on the 6th, 13th, 20th and 27th,
# so Tuesdays are the 7th, 14th, 21st and 28th, and Fridays the 3rd, 10th, 17th, 24th and
# 31st. August 2026 opens on a Saturday, so its first Tuesday is the 4th.

DAILY = RecurrenceRule.of(RepeatPeriod.daily)
WEEKLY = RecurrenceRule.of(RepeatPeriod.weekly)
MONTHLY = RecurrenceRule.of(RepeatPeriod.monthly)
YEARLY = RecurrenceRule.of(RepeatPeriod.yearly)
MANUAL = RecurrenceRule.of(RepeatPeriod.manual)


def repeating(repeats: RepeatPeriod, every: int) -> RecurrenceRule:
    """An unpinned rule with an interval: `repeating(RepeatPeriod.daily, 2)` repeats every
    other day."""
    return RecurrenceRule.of(repeats, every)


def weekly_on(*weekdays: int, every: int = 1) -> RecurrenceRule:
    """A weekly rule pinned to `weekdays`, recurring every `every` weeks."""
    return RecurrenceRule.of(RepeatPeriod.weekly, every, weekdays)


# --- RecurrenceRule normalisation and guards --------------------------------


def test_rule_sorts_and_deduplicates_weekdays() -> None:
    assert weekly_on(FRI, TUE, TUE).weekdays == (TUE, FRI)


def test_rule_normalises_weekdays_on_direct_construction_too() -> None:
    # Normalising in __post_init__ rather than only in `of` is what covers a DB row read
    # straight into the constructor. `_weekly_step` treats the tuple as sorted, so an
    # unsorted one would not raise - it would quietly schedule the wrong days.
    assert RecurrenceRule(RepeatPeriod.weekly, 1, (FRI, TUE, TUE)).weekdays == (TUE, FRI)


def test_rule_drops_weekdays_for_every_period_but_weekly() -> None:
    # Weekdays only mean something for `weekly`; `of` refuses to carry them elsewhere so a
    # stale set cannot silently reactivate when a chore is switched back to weekly.
    assert RecurrenceRule.of(RepeatPeriod.daily, weekdays=[TUE, FRI]).weekdays == ()
    assert RecurrenceRule.of(RepeatPeriod.monthly, weekdays=[TUE]).weekdays == ()
    assert RecurrenceRule.of(RepeatPeriod.manual, weekdays=[TUE]).weekdays == ()
    # An empty selection is the same thing as no selection: unpinned.
    assert RecurrenceRule.of(RepeatPeriod.weekly, weekdays=[]).weekdays == ()


def test_rule_pinned_only_when_weekly_with_weekdays() -> None:
    assert weekly_on(TUE).pinned is True
    assert WEEKLY.pinned is False
    assert RecurrenceRule.of(RepeatPeriod.daily, weekdays=[TUE]).pinned is False


def test_rule_rejects_out_of_range_interval() -> None:
    # Below 1 a slot walk would never advance; above the cap a yearly rule can push
    # _add_months past datetime's year range.
    with pytest.raises(ValueError, match="interval must be"):
        RecurrenceRule.of(RepeatPeriod.daily, 0)
    with pytest.raises(ValueError, match="interval must be"):
        RecurrenceRule.of(RepeatPeriod.daily, 366)
    # Both ends of the accepted range, so an off-by-one in the bound is fully caught.
    assert RecurrenceRule.of(RepeatPeriod.daily, 1).interval == 1
    assert RecurrenceRule.of(RepeatPeriod.daily, 365).interval == 365


def test_rule_rejects_out_of_range_weekday() -> None:
    with pytest.raises(ValueError, match="weekdays must be"):
        RecurrenceRule(RepeatPeriod.weekly, weekdays=(7,))
    with pytest.raises(ValueError, match="weekdays must be"):
        RecurrenceRule(RepeatPeriod.weekly, weekdays=(-1,))


# --- next_slot_after: period strides ----------------------------------------


def test_next_slot_daily_weekly_preserve_time() -> None:
    base = datetime(2026, 7, 18, 14, 30, tzinfo=UTC)
    assert next_slot_after(base, DAILY, UTC_ZONE) == datetime(2026, 7, 19, 14, 30, tzinfo=UTC)
    assert next_slot_after(base, WEEKLY, UTC_ZONE) == datetime(2026, 7, 25, 14, 30, tzinfo=UTC)


def test_next_slot_applies_the_interval() -> None:
    base = datetime(2026, 7, 18, tzinfo=UTC)
    assert next_slot_after(base, repeating(RepeatPeriod.daily, 3), UTC_ZONE) == datetime(
        2026, 7, 21, tzinfo=UTC
    )
    assert next_slot_after(base, repeating(RepeatPeriod.weekly, 2), UTC_ZONE) == datetime(
        2026, 8, 1, tzinfo=UTC
    )


def test_next_slot_monthly_clamps_day_and_rolls_year() -> None:
    # Jan 31 + 1 month -> Feb 28 (2026 is not a leap year); time-of-day preserved.
    assert next_slot_after(datetime(2026, 1, 31, 9, 0, tzinfo=UTC), MONTHLY, UTC_ZONE) == datetime(
        2026, 2, 28, 9, 0, tzinfo=UTC
    )
    # December rolls into the next year.
    assert next_slot_after(datetime(2026, 12, 15, tzinfo=UTC), MONTHLY, UTC_ZONE) == datetime(
        2027, 1, 15, tzinfo=UTC
    )
    # An interval that clears February keeps the 31st.
    assert next_slot_after(
        datetime(2026, 1, 31, tzinfo=UTC), repeating(RepeatPeriod.monthly, 2), UTC_ZONE
    ) == datetime(2026, 3, 31, tzinfo=UTC)


def test_next_slot_yearly_clamps_leap_day() -> None:
    leap_day = datetime(2028, 2, 29, tzinfo=UTC)
    # Feb 29 + 1 year -> Feb 28.
    assert next_slot_after(leap_day, YEARLY, UTC_ZONE) == datetime(2029, 2, 28, tzinfo=UTC)
    # + 2 years lands on a non-leap year too, so it still clamps.
    assert next_slot_after(leap_day, repeating(RepeatPeriod.yearly, 2), UTC_ZONE) == datetime(
        2030, 2, 28, tzinfo=UTC
    )
    # + 4 years lands on a leap year, so the 29th survives.
    assert next_slot_after(leap_day, repeating(RepeatPeriod.yearly, 4), UTC_ZONE) == datetime(
        2032, 2, 29, tzinfo=UTC
    )


def test_next_slot_manual_raises() -> None:
    with pytest.raises(ValueError, match="no recurrence interval"):
        next_slot_after(datetime(2026, 7, 18, tzinfo=UTC), MANUAL, UTC_ZONE)


# --- next_slot_after: weekday hops ------------------------------------------


def test_next_slot_single_weekday_is_a_whole_week_on() -> None:
    # Tue 21 Jul -> Tue 28 Jul.
    assert next_slot_after(datetime(2026, 7, 21, tzinfo=UTC), weekly_on(TUE), UTC_ZONE) == datetime(
        2026, 7, 28, tzinfo=UTC
    )


def test_next_slot_hops_between_weekdays_within_the_week() -> None:
    rule = weekly_on(TUE, FRI)
    # Tue 21 -> Fri 24 (+3), then Fri 24 -> Tue 28 (+4): twice a week, alternating stride.
    assert next_slot_after(datetime(2026, 7, 21, tzinfo=UTC), rule, UTC_ZONE) == datetime(
        2026, 7, 24, tzinfo=UTC
    )
    assert next_slot_after(datetime(2026, 7, 24, tzinfo=UTC), rule, UTC_ZONE) == datetime(
        2026, 7, 28, tzinfo=UTC
    )
    # Sun 19 is past both selected days, so it wraps to the next week's Tuesday.
    assert next_slot_after(datetime(2026, 7, 19, tzinfo=UTC), rule, UTC_ZONE) == datetime(
        2026, 7, 21, tzinfo=UTC
    )


def test_next_slot_from_an_unselected_weekday_snaps_onto_the_grid() -> None:
    # Wed 22 with only Mondays selected -> Mon 27 (+5): an off-grid row self-heals on its
    # very first step rather than staying off the selected weekdays forever.
    assert next_slot_after(datetime(2026, 7, 22, tzinfo=UTC), weekly_on(MON), UTC_ZONE) == datetime(
        2026, 7, 27, tzinfo=UTC
    )


def test_next_slot_weekdays_can_skip_the_weekend() -> None:
    # Mon-Fri expressed as five weekdays: Fri 24 -> Mon 27, never Sat or Sun.
    weekdays_only = weekly_on(MON, TUE, WED, THU, FRI)
    assert next_slot_after(datetime(2026, 7, 24, tzinfo=UTC), weekdays_only, UTC_ZONE) == datetime(
        2026, 7, 27, tzinfo=UTC
    )


def test_next_slot_adjacent_weekdays_are_one_day_apart() -> None:
    # Sat 18 -> Sun 19 for a weekend chore.
    assert next_slot_after(
        datetime(2026, 7, 18, tzinfo=UTC), weekly_on(SAT, SUN), UTC_ZONE
    ) == datetime(2026, 7, 19, tzinfo=UTC)
    # Sun -> Mon is the smallest step the week-crossing branch can produce (7 - 6 + 0), the
    # ">= 1" boundary that makes every walk over slots terminate.
    assert next_slot_after(datetime(2026, 7, 19, tzinfo=UTC), weekly_on(MON), UTC_ZONE) == datetime(
        2026, 7, 20, tzinfo=UTC
    )


def test_next_slot_interval_is_spent_only_on_crossing_the_week() -> None:
    # The crux of multi-weekday recurrence: hopping Tue -> Fri inside one week is free,
    # and only the Fri -> Tue crossing spends the two-week interval.
    fortnightly = weekly_on(TUE, FRI, every=2)
    assert next_slot_after(datetime(2026, 7, 21, tzinfo=UTC), fortnightly, UTC_ZONE) == datetime(
        2026, 7, 24, tzinfo=UTC
    )  # +3, same week
    assert next_slot_after(datetime(2026, 7, 24, tzinfo=UTC), fortnightly, UTC_ZONE) == datetime(
        2026, 8, 4, tzinfo=UTC
    )  # +11, two weeks on
    # A single weekday has no intra-week hop, so it always spends the interval.
    assert next_slot_after(
        datetime(2026, 7, 20, tzinfo=UTC), weekly_on(MON, every=2), UTC_ZONE
    ) == datetime(2026, 8, 3, tzinfo=UTC)


def test_next_slot_weekday_hop_preserves_time_of_day() -> None:
    assert next_slot_after(
        datetime(2026, 7, 21, 9, 15, tzinfo=UTC), weekly_on(TUE, FRI), UTC_ZONE
    ) == datetime(2026, 7, 24, 9, 15, tzinfo=UTC)


# --- snap_to_slot -----------------------------------------------------------


def test_snap_to_slot_leaves_a_valid_slot_alone_and_is_idempotent() -> None:
    rule = weekly_on(TUE, FRI)
    tuesday = datetime(2026, 7, 21, 8, 0, tzinfo=UTC)
    assert snap_to_slot(tuesday, rule, UTC_ZONE) == tuesday
    assert snap_to_slot(snap_to_slot(tuesday, rule, UTC_ZONE), rule, UTC_ZONE) == tuesday


def test_snap_to_slot_moves_forward_to_the_nearest_selected_weekday() -> None:
    # Wed 22 -> Fri 24 (+2), the nearest selected day forward, not backwards to Tuesday.
    assert snap_to_slot(
        datetime(2026, 7, 22, tzinfo=UTC), weekly_on(TUE, FRI), UTC_ZONE
    ) == datetime(2026, 7, 24, tzinfo=UTC)


def test_snap_to_slot_never_spends_the_interval() -> None:
    # Sat 18 -> Tue 21 (+3) even at a four-week interval: snapping re-phases the cycle from
    # the datetime it is given, so pinning weekdays onto a live chore moves its open
    # occurrence by days rather than by weeks.
    assert snap_to_slot(
        datetime(2026, 7, 18, tzinfo=UTC), weekly_on(TUE, every=4), UTC_ZONE
    ) == datetime(2026, 7, 21, tzinfo=UTC)


def test_snap_to_slot_is_identity_for_unpinned_rules() -> None:
    # Only a pinned rule has weekdays to snap to; for the rest (including manual, which
    # reconcile passes when a recurring chore becomes a one-off) any datetime is a
    # legitimate slot because the phase lives in the occurrence chain.
    wednesday = datetime(2026, 7, 22, tzinfo=UTC)
    for rule in (DAILY, WEEKLY, MONTHLY, YEARLY, MANUAL, repeating(RepeatPeriod.weekly, 3)):
        assert snap_to_slot(wednesday, rule, UTC_ZONE) == wednesday


# --- days_until_due / due_status --------------------------------------------


def test_days_until_due_is_date_based_and_normalises_tz() -> None:
    now = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
    # Due at 00:00 today is "today" (0), not overdue, despite being in the past.
    assert days_until_due(datetime(2026, 7, 18, 0, 0, tzinfo=UTC), now, UTC_ZONE) == 0
    assert days_until_due(datetime(2026, 7, 4, tzinfo=UTC), now, UTC_ZONE) == -14
    assert days_until_due(datetime(2026, 7, 20, 9, 0, tzinfo=UTC), now, UTC_ZONE) == 2


def test_due_status_buckets() -> None:
    assert due_status(-1) == DueStatus.overdue
    assert due_status(0) == DueStatus.today
    assert due_status(5) == DueStatus.soon


def test_days_since_is_date_based_and_normalises_tz() -> None:
    now = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
    # Anything earlier today reads as 0, whatever the time, so "Last done today" holds for
    # a completion at 00:01 and at 11:59 alike.
    assert days_since(datetime(2026, 7, 18, 0, 1, tzinfo=UTC), now, UTC_ZONE) == 0
    assert days_since(datetime(2026, 7, 18, 11, 59, tzinfo=UTC), now, UTC_ZONE) == 0
    assert days_since(datetime(2026, 7, 17, 23, 0, tzinfo=UTC), now, UTC_ZONE) == 1
    assert days_since(datetime(2026, 7, 4, tzinfo=UTC), now, UTC_ZONE) == 14
    # A non-UTC input is normalised, not compared naively: 01:00 in +02:00 is still the
    # 17th in UTC, so this is yesterday rather than today.
    assert (
        days_since(datetime(2026, 7, 18, 1, 0, tzinfo=timezone(timedelta(hours=2))), now, UTC_ZONE)
        == 1
    )


# --- advance_anchor (schedule-anchored recurrence) ------------------------


def test_advance_anchor_early_completion_advances_one_interval() -> None:
    # Completing tomorrow's occurrence today keeps it on the grid: next is the day
    # after tomorrow, not tomorrow again (the original bug).
    anchor = advance_anchor(
        datetime(2026, 7, 21, tzinfo=UTC),  # due tomorrow
        datetime(2026, 7, 20, 9, 0, tzinfo=UTC),  # completed today
        DAILY,
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 7, 21, tzinfo=UTC)
    assert next_slot_after(anchor, DAILY, UTC_ZONE) == datetime(2026, 7, 22, tzinfo=UTC)


def test_advance_anchor_on_time_completion_advances_to_next_day() -> None:
    anchor = advance_anchor(
        datetime(2026, 7, 20, tzinfo=UTC),  # due today
        datetime(2026, 7, 20, 14, 0, tzinfo=UTC),  # completed today
        DAILY,
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 7, 20, tzinfo=UTC)
    assert next_slot_after(anchor, DAILY, UTC_ZONE) == datetime(2026, 7, 21, tzinfo=UTC)


def test_advance_anchor_overdue_by_one_lands_tomorrow_not_today() -> None:
    # A chore due yesterday, completed today, is next due tomorrow (not today).
    anchor = advance_anchor(
        datetime(2026, 7, 19, tzinfo=UTC),  # due yesterday
        datetime(2026, 7, 20, 8, 0, tzinfo=UTC),  # completed today
        DAILY,
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 7, 20, tzinfo=UTC)
    assert next_slot_after(anchor, DAILY, UTC_ZONE) == datetime(2026, 7, 21, tzinfo=UTC)


def test_advance_anchor_missed_a_week_skips_backlog_to_tomorrow() -> None:
    # A daily chore ignored for a week clears in one completion: next due tomorrow,
    # the missed days are skipped rather than backfilled.
    anchor = advance_anchor(
        datetime(2026, 7, 13, tzinfo=UTC),  # due a week ago
        datetime(2026, 7, 20, 12, 0, tzinfo=UTC),  # completed today
        DAILY,
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 7, 20, tzinfo=UTC)
    assert next_slot_after(anchor, DAILY, UTC_ZONE) == datetime(2026, 7, 21, tzinfo=UTC)


def test_advance_anchor_weekly_overdue_preserves_weekday() -> None:
    # A weekly chore completed late on a different weekday stays on its original
    # weekday grid instead of jumping to the completion weekday.
    scheduled = datetime(2026, 6, 29, tzinfo=UTC)
    anchor = advance_anchor(
        scheduled,
        datetime(2026, 7, 15, 10, 0, tzinfo=UTC),  # a later, different weekday
        WEEKLY,
        UTC_ZONE,
    )
    # Last weekly slot on or before the completion date, still on the same weekday.
    assert anchor == datetime(2026, 7, 13, tzinfo=UTC)
    assert anchor.weekday() == scheduled.weekday()
    assert next_slot_after(anchor, WEEKLY, UTC_ZONE) == datetime(2026, 7, 20, tzinfo=UTC)


def test_advance_anchor_monthly_overdue_stays_on_day_of_month() -> None:
    anchor = advance_anchor(
        datetime(2026, 1, 15, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC), MONTHLY, UTC_ZONE
    )
    assert anchor == datetime(2026, 2, 15, tzinfo=UTC)
    assert next_slot_after(anchor, MONTHLY, UTC_ZONE) == datetime(2026, 3, 15, tzinfo=UTC)


def test_advance_anchor_normalises_away_completion_time_of_day() -> None:
    # The completion time-of-day must not leak into the anchor: a midnight-grid
    # occurrence completed at 23:59 stays on the midnight grid (no drift).
    anchor = advance_anchor(
        datetime(2026, 7, 18, tzinfo=UTC),
        datetime(2026, 7, 20, 23, 59, tzinfo=UTC),
        DAILY,
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 7, 20, tzinfo=UTC)
    assert (anchor.hour, anchor.minute) == (0, 0)


def test_advance_anchor_manual_returns_scheduled_for() -> None:
    # An unscheduled chore has no grid to roll forward on, so its slot stands. Unreachable
    # from next_occurrence_after (which handles `manual` itself), but the guard is what
    # keeps a direct call off next_slot_after's ValueError.
    scheduled = datetime(2026, 7, 20, tzinfo=UTC)
    assert (
        advance_anchor(scheduled, datetime(2026, 7, 25, tzinfo=UTC), MANUAL, UTC_ZONE) == scheduled
    )


def test_advance_anchor_keeps_the_cycle_phase_over_a_long_gap() -> None:
    # Every other Tuesday, scheduled Tue 7 Jul, left until Fri 7 Aug. The anchor walks the
    # chain (21 Jul, 4 Aug) rather than jumping at the completion date, so the successor
    # stays on the original fortnightly phase: 18 Aug, not 11 Aug.
    anchor = advance_anchor(
        datetime(2026, 7, 7, tzinfo=UTC),
        datetime(2026, 8, 7, 10, 0, tzinfo=UTC),
        weekly_on(TUE, every=2),
        UTC_ZONE,
    )
    assert anchor == datetime(2026, 8, 4, tzinfo=UTC)
    # The successor is the point of the test: collapsing the walk into a single "first slot
    # after the completion date" call would give 11 Aug, off the original phase.
    assert next_slot_after(anchor, weekly_on(TUE, every=2), UTC_ZONE) == datetime(
        2026, 8, 18, tzinfo=UTC
    )


# --- occurrence helpers (materialised model) --------------------------------


def test_first_occurrence_is_start_date_midnight_utc() -> None:
    assert first_occurrence(date(2026, 7, 10), WEEKLY, UTC_ZONE) == datetime(
        2026, 7, 10, tzinfo=UTC
    )
    assert first_occurrence(date(2026, 7, 10), MONTHLY, UTC_ZONE) == datetime(
        2026, 7, 10, tzinfo=UTC
    )


def test_first_occurrence_snaps_forward_to_a_selected_weekday() -> None:
    rule = weekly_on(TUE, FRI)
    # Mon 20 -> Tue 21, the first selected day on or after the start date.
    assert first_occurrence(date(2026, 7, 20), rule, UTC_ZONE) == datetime(2026, 7, 21, tzinfo=UTC)
    # Wed 22 -> Fri 24: forward only, never back to Tuesday.
    assert first_occurrence(date(2026, 7, 22), rule, UTC_ZONE) == datetime(2026, 7, 24, tzinfo=UTC)
    # Fri 24 already qualifies, so it is kept.
    assert first_occurrence(date(2026, 7, 24), rule, UTC_ZONE) == datetime(2026, 7, 24, tzinfo=UTC)


def test_first_occurrence_snap_does_not_wait_out_the_interval() -> None:
    # Sat 18 with "every two weeks on Tuesday" is due Tue 21, three days later. A
    # start-date-anchored lattice would have made this 10 days out (its own week's Tuesday
    # is already past, and the following week is the wrong parity), which is why the grid
    # is walked from the previous slot instead.
    assert first_occurrence(date(2026, 7, 18), weekly_on(TUE, every=2), UTC_ZONE) == datetime(
        2026, 7, 21, tzinfo=UTC
    )


def test_next_occurrence_after_early_completion_advances_one_interval() -> None:
    # Completing tomorrow's occurrence today: the successor is the day after tomorrow.
    assert next_occurrence_after(
        datetime(2026, 7, 21, tzinfo=UTC),  # due tomorrow
        datetime(2026, 7, 20, 9, 0, tzinfo=UTC),  # completed today
        DAILY,
        UTC_ZONE,
    ) == datetime(2026, 7, 22, tzinfo=UTC)


def test_next_occurrence_after_overdue_skips_backlog_to_tomorrow() -> None:
    # A daily chore a week overdue clears to tomorrow, missed days skipped not backfilled.
    assert next_occurrence_after(
        datetime(2026, 7, 13, tzinfo=UTC), datetime(2026, 7, 20, 12, 0, tzinfo=UTC), DAILY, UTC_ZONE
    ) == datetime(2026, 7, 21, tzinfo=UTC)


def test_next_occurrence_after_weekly_preserves_weekday() -> None:
    scheduled = datetime(2026, 6, 29, tzinfo=UTC)  # a Monday
    nxt = next_occurrence_after(
        scheduled, datetime(2026, 7, 15, 10, 0, tzinfo=UTC), WEEKLY, UTC_ZONE
    )
    assert nxt == datetime(2026, 7, 20, tzinfo=UTC)
    assert nxt.weekday() == scheduled.weekday()


def test_next_occurrence_after_monthly_clamps_day_of_month() -> None:
    # Jan 31 completed on time -> next is Feb 28 (day clamped), staying on the grid.
    assert next_occurrence_after(
        datetime(2026, 1, 31, tzinfo=UTC),
        datetime(2026, 1, 31, 9, 0, tzinfo=UTC),
        MONTHLY,
        UTC_ZONE,
    ) == datetime(2026, 2, 28, tzinfo=UTC)


def test_next_occurrence_after_manual_reopens_at_the_completion_moment() -> None:
    # An unscheduled chore is repeatable on demand, so it reopens immediately, anchored at
    # the completion moment rather than stepping any grid. Interval and weekdays are set
    # here to prove they are ignored (RecurrenceRule.of drops the weekdays anyway).
    completed_at = datetime(2026, 7, 25, 14, 37, tzinfo=UTC)
    assert (
        next_occurrence_after(
            datetime(2026, 7, 20, tzinfo=UTC),
            completed_at,
            RecurrenceRule.of(RepeatPeriod.manual, 3, [TUE, FRI]),
            UTC_ZONE,
        )
        == completed_at
    )


def test_next_occurrence_after_manual_keeps_the_time_of_day() -> None:
    # The full timestamp, NOT its midnight: uq_occurrence_chore_scheduled is per
    # (chore, scheduled_for), so a date would collide the second time an unscheduled chore
    # was done in one day. Two same-day completions must yield two distinct slots.
    morning = datetime(2026, 7, 25, 8, 0, tzinfo=UTC)
    evening = datetime(2026, 7, 25, 20, 0, tzinfo=UTC)
    first = next_occurrence_after(datetime(2026, 7, 20, tzinfo=UTC), morning, MANUAL, UTC_ZONE)
    second = next_occurrence_after(first, evening, MANUAL, UTC_ZONE)
    assert first != second
    assert (first, second) == (morning, evening)


# --- occurrence helpers: intervals and pinned weekdays ----------------------


def test_next_occurrence_after_garbage_on_tuesdays_skips_the_backlog() -> None:
    # "We take out the garbage on Tuesday", neglected for three weeks and finally done on
    # Sat 25 Jul: due the coming Tuesday (28th), with the missed Tuesdays skipped.
    nxt = next_occurrence_after(
        datetime(2026, 7, 7, tzinfo=UTC),
        datetime(2026, 7, 25, 11, 0, tzinfo=UTC),
        weekly_on(TUE),
        UTC_ZONE,
    )
    assert nxt == datetime(2026, 7, 28, tzinfo=UTC)
    assert nxt.weekday() == TUE


def test_next_occurrence_after_twice_a_week_alternates() -> None:
    # "We start the washing machine on Tuesday and on Friday": completing the Tuesday slot
    # yields the Friday, and completing that yields the following Tuesday.
    rule = weekly_on(TUE, FRI)
    friday = datetime(2026, 7, 24, tzinfo=UTC)
    assert (
        next_occurrence_after(
            datetime(2026, 7, 21, tzinfo=UTC),
            datetime(2026, 7, 21, 19, 0, tzinfo=UTC),
            rule,
            UTC_ZONE,
        )
        == friday
    )
    assert next_occurrence_after(
        friday, datetime(2026, 7, 24, 19, 0, tzinfo=UTC), rule, UTC_ZONE
    ) == datetime(2026, 7, 28, tzinfo=UTC)


def test_next_occurrence_after_twice_a_week_early_completion_takes_the_other_day() -> None:
    # Tuesday's slot done early on Monday goes to Friday, not back round to Tuesday.
    assert next_occurrence_after(
        datetime(2026, 7, 21, tzinfo=UTC),
        datetime(2026, 7, 20, 9, 0, tzinfo=UTC),
        weekly_on(TUE, FRI),
        UTC_ZONE,
    ) == datetime(2026, 7, 24, tzinfo=UTC)


def test_next_occurrence_after_twice_a_week_overdue_lands_on_the_next_selected_day() -> None:
    # Three weeks behind on the Tuesday slot, caught up on Wed 29 Jul -> Fri 31 Jul.
    assert next_occurrence_after(
        datetime(2026, 7, 7, tzinfo=UTC),
        datetime(2026, 7, 29, 20, 0, tzinfo=UTC),
        weekly_on(TUE, FRI),
        UTC_ZONE,
    ) == datetime(2026, 7, 31, tzinfo=UTC)


def test_next_occurrence_after_every_two_days_keeps_its_parity() -> None:
    # "We run the dishwasher every 2 days", started Mon 13 Jul, so the grid is the odd
    # days. Done early -> +2; a week behind -> the first grid day after the completion.
    every_other_day = repeating(RepeatPeriod.daily, 2)
    assert next_occurrence_after(
        datetime(2026, 7, 21, tzinfo=UTC),
        datetime(2026, 7, 20, 9, 0, tzinfo=UTC),
        every_other_day,
        UTC_ZONE,
    ) == datetime(2026, 7, 23, tzinfo=UTC)
    assert next_occurrence_after(
        datetime(2026, 7, 13, tzinfo=UTC),
        datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
        every_other_day,
        UTC_ZONE,
    ) == datetime(2026, 7, 21, tzinfo=UTC)


def test_next_occurrence_after_fortnightly_two_weekdays() -> None:
    # Every other Tue+Fri: +3 within the week, +11 across it.
    rule = weekly_on(TUE, FRI, every=2)
    assert next_occurrence_after(
        datetime(2026, 7, 21, tzinfo=UTC), datetime(2026, 7, 21, 9, 0, tzinfo=UTC), rule, UTC_ZONE
    ) == datetime(2026, 7, 24, tzinfo=UTC)
    assert next_occurrence_after(
        datetime(2026, 7, 24, tzinfo=UTC), datetime(2026, 7, 24, 9, 0, tzinfo=UTC), rule, UTC_ZONE
    ) == datetime(2026, 8, 4, tzinfo=UTC)


def test_next_occurrence_after_quarterly_skips_whole_quarters() -> None:
    # Every 3 months from 15 Jan, eight months late: whole quarters are skipped and the
    # day-of-month survives.
    assert next_occurrence_after(
        datetime(2026, 1, 15, tzinfo=UTC),
        datetime(2026, 9, 10, tzinfo=UTC),
        repeating(RepeatPeriod.monthly, 3),
        UTC_ZONE,
    ) == datetime(2026, 10, 15, tzinfo=UTC)


def test_next_occurrence_after_off_grid_row_self_heals() -> None:
    # An occurrence left on a Wednesday by an edit that pinned Tue+Fri moves onto the
    # selected weekdays as soon as it is completed.
    assert next_occurrence_after(
        datetime(2026, 7, 22, tzinfo=UTC),
        datetime(2026, 7, 22, 18, 0, tzinfo=UTC),
        weekly_on(TUE, FRI),
        UTC_ZONE,
    ) == datetime(2026, 7, 24, tzinfo=UTC)
    # With an interval the two routes onto the grid diverge, so pin the one taken here:
    # completing an off-grid Wednesday crosses the week boundary and so spends the
    # interval (+13, to Tue 4 Aug). Only `snap_to_slot`, which the edit path uses, moves
    # the shorter +6 without spending it.
    assert next_occurrence_after(
        datetime(2026, 7, 22, tzinfo=UTC),
        datetime(2026, 7, 22, 18, 0, tzinfo=UTC),
        weekly_on(TUE, every=2),
        UTC_ZONE,
    ) == datetime(2026, 8, 4, tzinfo=UTC)
    assert snap_to_slot(
        datetime(2026, 7, 22, tzinfo=UTC), weekly_on(TUE, every=2), UTC_ZONE
    ) == datetime(2026, 7, 28, tzinfo=UTC)


# --- end_of_local_day (dating a completion on its due day) -----------------


def test_end_of_local_day_is_the_last_instant_not_the_next_midnight() -> None:
    slot = datetime(2026, 8, 6, tzinfo=UTC)
    assert end_of_local_day(slot, UTC_ZONE) == datetime(2026, 8, 6, 23, 59, 59, 999999, tzinfo=UTC)
    # The trap this exists to avoid: `local_day_bounds`' upper bound is exclusive, so it is
    # the *next* local midnight and belongs to the following date. Dating a completion with
    # it would read as a day late and let `advance_anchor` roll a slot.
    assert end_of_local_day(slot, UTC_ZONE) != local_day_bounds(slot, UTC_ZONE)[1]
    assert end_of_local_day(slot, UTC_ZONE).astimezone(UTC_ZONE).date() == date(2026, 8, 6)


def test_end_of_local_day_reads_the_day_the_moment_falls_in_not_the_day_it_is_called_on() -> None:
    # Every caller passes a slot, never `now`, so the argument is load-bearing: a moment
    # halfway through a day must yield that day's end, not that moment plus something.
    assert end_of_local_day(datetime(2026, 8, 6, 14, 30, tzinfo=UTC), UTC_ZONE) == end_of_local_day(
        datetime(2026, 8, 6, tzinfo=UTC), UTC_ZONE
    )


def test_advance_anchor_does_not_roll_for_a_completion_at_the_end_of_the_slots_own_day() -> None:
    # The whole derivation behind recording a completion on its due day: dated at the end of
    # the day it was due, the completion date equals the slot's date, so `advance_anchor`'s
    # loop never runs and the successor is exactly one interval on - the missed days are not
    # jumped over. Contrast test_advance_anchor_missed_a_week_skips_backlog_to_tomorrow,
    # which is the same chore dated `now` instead.
    slot = datetime(2026, 8, 6, tzinfo=UTC)
    anchor = advance_anchor(slot, end_of_local_day(slot, UTC_ZONE), DAILY, UTC_ZONE)
    assert anchor == slot
    assert next_occurrence_after(slot, end_of_local_day(slot, UTC_ZONE), DAILY, UTC_ZONE) == (
        datetime(2026, 8, 7, tzinfo=UTC)
    )


# --- slot_index (calendar turns) ---------------------------------------------


def _midnight(day: date, tz: ZoneInfo = UTC_ZONE) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz)


def test_slot_index_daily_counts_days_from_the_start() -> None:
    start = date(2026, 7, 27)  # a Monday
    assert slot_index(start, _midnight(start), DAILY, UTC_ZONE) == 0
    assert slot_index(start, _midnight(date(2026, 8, 2)), DAILY, UTC_ZONE) == 6  # Sunday
    assert slot_index(start, _midnight(date(2026, 8, 3)), DAILY, UTC_ZONE) == 7  # next Monday


def test_slot_index_daily_interval_floors_an_off_grid_day() -> None:
    # Every other day from the 27th: the 29th is slot 1, and the 30th (off the lattice, as a
    # re-phasing edit can leave a slot) still reads as slot 1 rather than raising or looping.
    rule = repeating(RepeatPeriod.daily, 2)
    start = date(2026, 7, 27)
    assert slot_index(start, _midnight(date(2026, 7, 29)), rule, UTC_ZONE) == 1
    assert slot_index(start, _midnight(date(2026, 7, 30)), rule, UTC_ZONE) == 1
    assert slot_index(start, _midnight(date(2026, 7, 31)), rule, UTC_ZONE) == 2


def test_slot_index_unpinned_weekly_counts_weeks() -> None:
    start = date(2026, 7, 6)
    assert slot_index(start, _midnight(date(2026, 7, 27)), WEEKLY, UTC_ZONE) == 3
    every_two = repeating(RepeatPeriod.weekly, 2)
    assert slot_index(start, _midnight(date(2026, 7, 27)), every_two, UTC_ZONE) == 1


def test_slot_index_pinned_weekly_counts_each_selected_day() -> None:
    # Mon + Thu from Monday the 6th: 6 (0), 9 (1), 13 (2), 16 (3), 20 (4).
    rule = weekly_on(MON, THU)
    start = date(2026, 7, 6)
    assert slot_index(start, _midnight(date(2026, 7, 16)), rule, UTC_ZONE) == 3
    assert slot_index(start, _midnight(date(2026, 7, 20)), rule, UTC_ZONE) == 4
    # A Saturday sits after Thursday's slot and before Monday's.
    assert slot_index(start, _midnight(date(2026, 7, 18)), rule, UTC_ZONE) == 3


def test_slot_index_pinned_weekly_counts_from_the_snapped_first_slot() -> None:
    # A Saturday start on a Monday-pinned rule opens on the following Monday, which is slot 0.
    rule = weekly_on(MON)
    assert slot_index(date(2026, 7, 4), _midnight(date(2026, 7, 6)), rule, UTC_ZONE) == 0
    assert slot_index(date(2026, 7, 4), _midnight(date(2026, 7, 13)), rule, UTC_ZONE) == 1


def test_slot_index_monthly_counts_calendar_months() -> None:
    start = date(2026, 1, 31)
    # Jan 31 -> Feb 28 -> Mar 28 along the chain; counted by month, the drift cannot matter.
    assert slot_index(start, _midnight(date(2026, 3, 28)), MONTHLY, UTC_ZONE) == 2
    # The day is ignored on purpose: any day in March is the March slot.
    assert slot_index(start, _midnight(date(2026, 3, 1)), MONTHLY, UTC_ZONE) == 2
    assert (
        slot_index(
            start, _midnight(date(2026, 7, 15)), repeating(RepeatPeriod.monthly, 3), UTC_ZONE
        )
        == 2
    )


def test_slot_index_month_count_floors_between_slots() -> None:
    # "On or before": an off-lattice month (as a re-phasing edit leaves the chain) reads as the
    # slot before it, never the one after. Every count here is NOT a multiple of the step, so a
    # ceiling would answer one higher.
    every_two = repeating(RepeatPeriod.monthly, 2)
    start = date(2026, 1, 15)
    assert slot_index(start, _midnight(date(2026, 2, 1)), every_two, UTC_ZONE) == 0
    assert slot_index(start, _midnight(date(2026, 4, 1)), every_two, UTC_ZONE) == 1
    assert slot_index(start, _midnight(date(2026, 6, 1)), every_two, UTC_ZONE) == 2
    every_two_years = repeating(RepeatPeriod.yearly, 2)
    assert slot_index(date(2020, 3, 1), _midnight(date(2023, 3, 1)), every_two_years, UTC_ZONE) == 1


def test_slot_index_yearly_counts_whole_years() -> None:
    start = date(2024, 2, 29)
    assert slot_index(start, _midnight(date(2025, 2, 28)), YEARLY, UTC_ZONE) == 1
    assert (
        slot_index(start, _midnight(date(2030, 2, 28)), repeating(RepeatPeriod.yearly, 2), UTC_ZONE)
        == 3
    )


@pytest.mark.parametrize(
    ("start", "rule"),
    [
        (date(2026, 1, 31), MONTHLY),
        (date(2026, 1, 31), repeating(RepeatPeriod.monthly, 2)),
        (date(2026, 8, 31), repeating(RepeatPeriod.monthly, 5)),
        (date(2024, 2, 29), YEARLY),
        (date(2024, 2, 29), repeating(RepeatPeriod.yearly, 3)),
    ],
    ids=["monthly", "every-2-months", "every-5-months", "yearly-leap-day", "every-3-years"],
)
def test_slot_index_month_count_advances_one_per_chain_slot(
    start: date, rule: RecurrenceRule
) -> None:
    # What calendar turns rely on: walking the real occurrence chain, day-of-month drift and
    # all, every slot reads exactly one higher than the last. Across a DST change too.
    tz = ZoneInfo("Europe/Amsterdam")
    slot = first_occurrence(start, rule, tz)
    for expected in range(60):
        assert slot_index(start, slot, rule, tz) == expected
        slot = next_slot_after(slot, rule, tz)


def _count_grid_steps(monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Wrap `next_slot_after` as `slot_index` sees it and return a reader for the call count,
    so a test can pin how far it walks: thousands of cheap steps are invisible to timing but
    not to this."""
    calls = 0
    real = chores_module.next_slot_after

    def counting(dt: datetime, rule: RecurrenceRule, tz: ZoneInfo) -> datetime:
        nonlocal calls
        calls += 1
        return real(dt, rule, tz)

    monkeypatch.setattr(chores_module, "next_slot_after", counting)
    return lambda: calls


def test_slot_index_month_count_does_not_walk_from_a_distant_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ~24k monthly slots since year 1. Timing would not catch a walk that size, so count the
    # grid steps instead: the month count takes none.
    steps = _count_grid_steps(monkeypatch)
    slot = _midnight(date(2026, 11, 23))
    assert slot_index(date(1, 1, 1), slot, MONTHLY, UTC_ZONE) == 2025 * 12 + 10
    assert slot_index(date(1, 1, 1), slot, YEARLY, UTC_ZONE) == 2025
    assert steps() == 0


def test_slot_index_before_the_start_is_zero() -> None:
    # A start date moved into the future reads as "the first turn has not begun".
    start = date(2026, 7, 27)
    assert slot_index(start, _midnight(date(2026, 7, 20)), DAILY, UTC_ZONE) == 0


def test_slot_index_reads_the_slot_in_the_households_zone() -> None:
    # Amsterdam's local midnight on Monday 3 August is 22:00Z on the Sunday. Read in UTC that
    # would be slot 6; in the household's zone it is the Monday, slot 7.
    tz = ZoneInfo("Europe/Amsterdam")
    start = date(2026, 7, 27)
    slot = _midnight(date(2026, 8, 3), tz).astimezone(UTC)
    assert slot.day == 2
    assert slot_index(start, slot, DAILY, tz) == 7


def test_slot_index_refuses_an_unscheduled_rule() -> None:
    with pytest.raises(ValueError):
        slot_index(date(2026, 7, 27), _midnight(date(2026, 7, 28)), MANUAL, UTC_ZONE)


def _walked_slot_index(start: date, slot: datetime, rule: RecurrenceRule, tz: ZoneInfo) -> int:
    """The obvious definition, one grid step at a time: the reference the shortcuts must match."""
    first = first_occurrence(start, rule, tz)
    target = slot.astimezone(tz).date()
    if target <= first.astimezone(tz).date():
        return 0
    index, nxt = 0, next_slot_after(first, rule, tz)
    while nxt.astimezone(tz).date() <= target:
        index, nxt = index + 1, next_slot_after(nxt, rule, tz)
    return index


@pytest.mark.parametrize(
    "rule",
    [
        weekly_on(MON),
        weekly_on(TUE, FRI),
        weekly_on(TUE, FRI, every=2),
        weekly_on(*range(7), every=3),
    ],
    ids=["mon", "tue-fri", "tue-fri-every-2", "daily-ish-every-3"],
)
def test_slot_index_pinned_weekly_jump_matches_the_walk(rule: RecurrenceRule) -> None:
    # Every target day over ten weeks, from a start on each weekday, and across a DST change.
    tz = ZoneInfo("Europe/Amsterdam")
    for start in (date(2026, 10, 1) + timedelta(days=n) for n in range(7)):
        for offset in range(70):
            slot = _midnight(start + timedelta(days=offset), tz)
            assert slot_index(start, slot, rule, tz) == _walked_slot_index(start, slot, rule, tz)


def test_slot_index_pinned_weekly_does_not_walk_from_a_distant_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A start date in year 1 is accepted by the schema. Walking from it is ~700k steps; the
    # jump leaves at most two cycles (here 14 slots, plus the step that ends the loop).
    steps = _count_grid_steps(monkeypatch)
    rule = weekly_on(*range(7))
    start = date(1, 1, 1)  # a Monday
    slot = _midnight(start + timedelta(weeks=100_000, days=3))
    assert slot_index(start, slot, rule, UTC_ZONE) == 100_000 * 7 + 3
    assert steps() <= 2 * 7 + 1


# --- due_slots (what a multi-skip closes) ------------------------------------


def test_due_slots_lists_the_open_slot_and_every_missed_one_through_today() -> None:
    # Ignored for a week: the 13th through the 20th (today) are all due, eight slots.
    slots = due_slots(
        datetime(2026, 7, 13, tzinfo=UTC), datetime(2026, 7, 20, 12, 0, tzinfo=UTC), DAILY, UTC_ZONE
    )
    assert slots == [datetime(2026, 7, d, tzinfo=UTC) for d in range(13, 21)]


@pytest.mark.parametrize(
    "rule", [DAILY, weekly_on(TUE, FRI), MONTHLY, repeating(RepeatPeriod.daily, 3)]
)
def test_due_slots_ends_where_advance_anchor_rolls_to(rule: RecurrenceRule) -> None:
    # The contract "skip all" rests on: its last slot is the anchor a plain closure at `now`
    # rolls to, so both land on the same successor.
    scheduled = (
        datetime(2026, 1, 31, tzinfo=UTC) if rule is MONTHLY else datetime(2026, 7, 3, tzinfo=UTC)
    )
    now = datetime(2026, 7, 29, 9, 0, tzinfo=UTC)
    slots = due_slots(scheduled, now, rule, UTC_ZONE)
    assert slots[0] == scheduled
    assert slots[-1] == advance_anchor(scheduled, now, rule, UTC_ZONE)


def test_due_slots_follows_pinned_weekdays() -> None:
    # Tue/Fri from Tuesday the 7th, today Saturday the 18th: 7, 10, 14, 17.
    slots = due_slots(
        datetime(2026, 7, 7, tzinfo=UTC),
        datetime(2026, 7, 18, 10, 0, tzinfo=UTC),
        weekly_on(TUE, FRI),
        UTC_ZONE,
    )
    assert [s.day for s in slots] == [7, 10, 14, 17]


def test_due_slots_monthly_follows_the_drifting_chain() -> None:
    # Jan 31 -> Feb 28 -> Mar 28: the chain, not a day-exact lattice. Today Apr 27 is before
    # the April slot (the 28th), so three are due.
    slots = due_slots(
        datetime(2026, 1, 31, tzinfo=UTC), datetime(2026, 4, 27, tzinfo=UTC), MONTHLY, UTC_ZONE
    )
    assert slots == [
        datetime(2026, 1, 31, tzinfo=UTC),
        datetime(2026, 2, 28, tzinfo=UTC),
        datetime(2026, 3, 28, tzinfo=UTC),
    ]


def test_due_slots_is_judged_on_the_households_day() -> None:
    # 23:30 UTC on the 19th is already the 20th in Amsterdam, so the 20th's slot is due there.
    tz = ZoneInfo("Europe/Amsterdam")
    scheduled = datetime(2026, 7, 18, tzinfo=tz)
    slots = due_slots(scheduled, datetime(2026, 7, 19, 23, 30, tzinfo=UTC), DAILY, tz)
    assert [s.astimezone(tz).day for s in slots] == [18, 19, 20]
    # And local midnight survives a DST change along the walk.
    autumn = due_slots(
        datetime(2026, 10, 24, tzinfo=tz), datetime(2026, 10, 26, 12, 0, tzinfo=tz), DAILY, tz
    )
    assert all(s.astimezone(tz).hour == 0 for s in autumn)
    assert len(autumn) == 3


def test_due_slots_due_today_is_one_slot() -> None:
    slots = due_slots(
        datetime(2026, 7, 20, tzinfo=UTC), datetime(2026, 7, 20, 18, 0, tzinfo=UTC), DAILY, UTC_ZONE
    )
    assert slots == [datetime(2026, 7, 20, tzinfo=UTC)]


def test_due_slots_is_empty_for_a_future_slot_and_for_manual() -> None:
    now = datetime(2026, 7, 20, 18, 0, tzinfo=UTC)
    assert due_slots(datetime(2026, 7, 21, tzinfo=UTC), now, DAILY, UTC_ZONE) == []
    assert due_slots(datetime(2026, 7, 1, tzinfo=UTC), now, MANUAL, UTC_ZONE) == []


# --- first_slot_on_or_after: re-enabling a disabled chore ---------------------


def _walked(slot: datetime, day: date, rule: RecurrenceRule, tz: ZoneInfo) -> datetime:
    """The obvious definition, one step at a time: what the jump must agree with."""
    while slot.astimezone(tz).date() < day:
        slot = next_slot_after(slot, rule, tz)
    return slot


@pytest.mark.parametrize("zone", ["UTC", "Europe/Amsterdam", "America/Santiago"])
@pytest.mark.parametrize(
    ("rule", "start"),
    [
        (RecurrenceRule.of(RepeatPeriod.daily), date(2024, 3, 2)),
        (RecurrenceRule.of(RepeatPeriod.daily, 3), date(2024, 3, 2)),
        (RecurrenceRule.of(RepeatPeriod.weekly), date(2024, 3, 4)),
        (RecurrenceRule.of(RepeatPeriod.weekly, 2), date(2024, 3, 4)),
        (RecurrenceRule.of(RepeatPeriod.weekly, 3, [TUE, FRI]), date(2024, 3, 5)),
        (RecurrenceRule.of(RepeatPeriod.monthly), date(2024, 1, 31)),
        (RecurrenceRule.of(RepeatPeriod.monthly, 2), date(2024, 1, 31)),
        (RecurrenceRule.of(RepeatPeriod.monthly, 12), date(2024, 1, 31)),
        (RecurrenceRule.of(RepeatPeriod.monthly, 5), date(2024, 3, 15)),
        (RecurrenceRule.of(RepeatPeriod.yearly), date(2024, 2, 29)),
    ],
    ids=[
        "daily",
        "every-3-days",
        "weekly",
        "fortnightly",
        "every-3-weeks-tue-fri",
        "monthly-31st",
        "bimonthly-31st",
        "monthly-12-31st",
        "every-5-months",
        "yearly-29-feb",
    ],
)
def test_first_slot_on_or_after_agrees_with_walking(
    rule: RecurrenceRule, start: date, zone: str
) -> None:
    # The jump is an optimisation and must never pick a different chain: every target day
    # over two and a half years, across DST changes and month-end clamping.
    tz = ZoneInfo(zone)
    slot = first_occurrence(start, rule, tz)
    for offset in range(0, 900, 7):
        day = start + timedelta(days=offset)
        assert first_slot_on_or_after(slot, day, rule, tz) == _walked(slot, day, rule, tz), day


def test_first_slot_on_or_after_leaves_a_slot_already_there() -> None:
    slot = datetime(2026, 12, 12, tzinfo=UTC)
    assert first_slot_on_or_after(slot, date(2026, 12, 5), DAILY, UTC_ZONE) is slot


def test_first_slot_on_or_after_leaves_an_unscheduled_slot() -> None:
    slot = datetime(2020, 1, 1, 9, tzinfo=UTC)
    rule = RecurrenceRule.of(RepeatPeriod.manual)
    assert first_slot_on_or_after(slot, date(2026, 12, 5), rule, UTC_ZONE) is slot


@pytest.mark.parametrize(
    "rule",
    [
        RecurrenceRule.of(RepeatPeriod.daily),
        RecurrenceRule.of(RepeatPeriod.weekly, 1, [MON, WED, FRI]),
        RecurrenceRule.of(RepeatPeriod.monthly),
    ],
    ids=["daily", "weekly-pinned", "monthly"],
)
def test_first_slot_on_or_after_does_not_walk_from_year_one(
    rule: RecurrenceRule, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The start date is caller input: a walk from year 1 would be ~740k steps for a daily
    # chore inside one request. Counted through the module attribute the helper calls.
    calls = 0
    real = chores_module.next_slot_after

    def counting(*args: object) -> datetime:
        nonlocal calls
        calls += 1
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(chores_module, "next_slot_after", counting)
    slot = first_occurrence(date(1, 1, 1), rule, UTC_ZONE)
    result = first_slot_on_or_after(slot, date(2026, 12, 5), rule, UTC_ZONE)
    assert result.date() >= date(2026, 12, 5)
    assert calls <= 10


@pytest.mark.parametrize(
    ("today", "window"),
    [
        (date(2026, 12, 5), (date(2025, 12, 5), date(2027, 12, 5))),
        # 29 Feb has no twin a year either side: it clamps, like a yearly chore does.
        (date(2028, 2, 29), (date(2027, 2, 28), date(2029, 2, 28))),
        (date(2026, 1, 1), (date(2025, 1, 1), date(2027, 1, 1))),
    ],
    ids=["ordinary-day", "leap-day", "new-year"],
)
def test_start_date_window_is_a_calendar_year_either_side(
    today: date, window: tuple[date, date]
) -> None:
    assert start_date_window(today) == window
