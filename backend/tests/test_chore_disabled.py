"""Disabled chores: parked rather than deleted. Kept on the management list and in Statistics
history, never offered as work, and restarted from today when switched back on."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models import (
    AssignmentType,
    Chore,
    ChoreOccurrence,
    Household,
    HouseholdLogAction,
    HouseholdLogEntry,
    HouseholdRole,
    OccurrenceStatus,
    RepeatPeriod,
    User,
)

MakeUser = Callable[..., Awaitable[User]]
MakeHousehold = Callable[..., Awaitable[Household]]
MakeChore = Callable[..., Awaitable[Chore]]
MakeOccurrence = Callable[..., Awaitable[ChoreOccurrence]]
AuthClient = Callable[[User], Awaitable[AsyncClient]]

MON = 0
# A Saturday, so a Monday-pinned chore has a slot to snap forward to.
PINNED_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
LONG_AGO = date(2026, 10, 1)


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "title": "Water the plants",
        "start_date": LONG_AGO.isoformat(),
        "repeats": "daily",
        "assignment_type": "manual",
    }
    base.update(overrides)
    return base


async def _open_slot(session: AsyncSession, chore_id: int) -> datetime:
    session.expire_all()
    return (
        await session.execute(
            select(ChoreOccurrence.scheduled_for).where(
                ChoreOccurrence.chore_id == chore_id,
                ChoreOccurrence.status == OccurrenceStatus.open,
            )
        )
    ).scalar_one()


# --- the edit -----------------------------------------------------------


async def test_patch_disables_and_enables_a_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily)
    client = await auth_client(user)

    resp = await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=True))
    assert resp.status_code == 200
    assert resp.json()["disabled"] is True
    assert (await client.get(f"/api/v1/chores/{chore.id}")).json()["disabled"] is True

    resp = await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=False))
    assert resp.json()["disabled"] is False


async def test_patch_without_the_field_leaves_it_alone(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A client that predates the field (a token script, the future mobile app) must not
    # re-enable a chore, or roll its overdue slot, just by editing something else.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    chore_id = chore.id
    client = await auth_client(user)

    resp = await client.patch(f"/api/v1/chores/{chore_id}", json=_payload(title="Renamed"))
    assert resp.status_code == 200
    assert resp.json()["disabled"] is True
    assert await _open_slot(db_session, chore_id) == datetime(2026, 10, 1, tzinfo=UTC)


async def test_helper_cannot_disable_a_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    helper = await make_user()
    household = await make_household(members=[helper], roles={helper.id: HouseholdRole.helper})
    chore = await make_chore(household=household)
    client = await auth_client(helper)

    resp = await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=True))
    assert resp.status_code == 403


async def test_create_ignores_disabled(
    make_user: MakeUser,
    make_household: MakeHousehold,
    auth_client: AuthClient,
) -> None:
    # Update-only by decision: a new chore, a clone of a disabled one included, starts enabled.
    user = await make_user()
    household = await make_household(members=[user])
    client = await auth_client(user)

    resp = await client.post(
        "/api/v1/chores", json=_payload(household_id=household.id, disabled=True)
    )
    assert resp.status_code == 201
    assert resp.json()["disabled"] is False


async def test_toggling_logs_the_field(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        title="Water the plants",
        start_date=LONG_AGO,
        repeats=RepeatPeriod.daily,
    )
    client = await auth_client(user)

    await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=True))

    entries = (
        (await db_session.execute(select(HouseholdLogEntry).order_by(HouseholdLogEntry.id)))
        .scalars()
        .all()
    )
    assert [(e.action, e.changed_fields) for e in entries] == [
        (HouseholdLogAction.chore_updated, ["disabled"])
    ]


# --- re-enabling restarts from today -------------------------------------


async def test_reenabling_restarts_the_chore_from_today(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    client = await auth_client(user)

    resp = await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=False))
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 5, tzinfo=UTC)


async def test_reenabling_snaps_a_pinned_chore_to_its_next_weekday(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        start_date=LONG_AGO,
        repeats=RepeatPeriod.weekly,
        weekdays=[MON],
        disabled=True,
    )
    client = await auth_client(user)

    await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(repeats="weekly", weekdays=[MON], disabled=False),
    )
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 7, tzinfo=UTC)


async def test_reenabling_keeps_a_future_start_date(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    client = await auth_client(user)

    await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date="2027-01-10", disabled=False)
    )
    assert await _open_slot(db_session, chore.id) == datetime(2027, 1, 10, tzinfo=UTC)


async def test_reenabling_walks_past_a_slot_already_done(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Done today, then parked: today's slot is taken, so the restart has to land on tomorrow
    # rather than collide with the done row (a 409 no retry clears).
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        start_date=date(2026, 12, 6),
        repeats=RepeatPeriod.daily,
        disabled=True,
    )
    await make_occurrence(
        chore=chore,
        scheduled_for=datetime(2026, 12, 5, tzinfo=UTC),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=PINNED_NOW,
    )
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date="2026-10-01", disabled=False)
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 6, tzinfo=UTC)


@pytest.mark.parametrize("disabled", [True, False], ids=["stays-disabled", "stays-enabled"])
async def test_an_edit_that_does_not_reenable_leaves_the_slot_alone(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    disabled: bool,
) -> None:
    # The re-seed belongs to the off -> on transition alone. With a completion behind it the
    # chore is past its first slot, so without the transition the slot is snapped (the
    # identity for daily) and stays weeks overdue: making the re-seed unconditional fails here.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        start_date=date(2026, 10, 2),
        repeats=RepeatPeriod.daily,
        disabled=disabled,
    )
    await make_occurrence(
        chore=chore,
        scheduled_for=datetime(2026, 10, 1, tzinfo=UTC),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=datetime(2026, 10, 1, 9, tzinfo=UTC),
    )
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(title="Water the cactus", disabled=disabled),
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore.id) == datetime(2026, 10, 2, tzinfo=UTC)


# --- hidden from the work views, refused as work --------------------------


async def test_home_hides_a_disabled_chore_and_its_progress(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    today = datetime.now(UTC).date()
    await make_chore(household=household, title="Bins", start_date=today)
    await make_chore(household=household, title="Plants", start_date=today, disabled=True)
    client = await auth_client(user)

    body = (await client.get("/api/v1/home")).json()
    assert [i["title"] for i in body["items"]] == ["Bins"]
    assert body["progress"] == {"done_today": 0, "total_today": 1}


async def test_unscheduled_hides_a_disabled_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    await make_chore(household=household, title="Oven", repeats=RepeatPeriod.manual)
    await make_chore(
        household=household, title="Plants", repeats=RepeatPeriod.manual, disabled=True
    )
    client = await auth_client(user)

    items = (await client.get("/api/v1/unscheduled")).json()["items"]
    assert [i["title"] for i in items] == ["Oven"]


@pytest.mark.parametrize("action", ["complete", "skip"])
async def test_completing_or_skipping_a_disabled_chore_is_refused(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    action: str,
) -> None:
    # Scheduled, open and overdue: every other clause is satisfied, so the enabled twin goes
    # through and only the flag tells the two apart.
    user = await make_user()
    household = await make_household(members=[user])
    disabled = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    enabled = await make_chore(household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily)
    client = await auth_client(user)

    resp = await client.post(f"/api/v1/chores/{disabled.id}/{action}")
    assert resp.status_code == 400
    assert resp.json()["detail"] == f"This chore is disabled. Enable it before you {action} it."
    assert (await client.post(f"/api/v1/chores/{enabled.id}/{action}")).status_code == 201


# --- still on the management list ----------------------------------------


async def test_management_list_shows_and_filters_disabled_chores(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    await make_chore(household=household, title="Bins")
    await make_chore(household=household, title="Plants", disabled=True)
    client = await auth_client(user)

    async def titles(query: str) -> list[tuple[str, bool]]:
        items = (await client.get(f"/api/v1/chores?sort_by=title{query}")).json()["items"]
        return [(i["title"], i["disabled"]) for i in items]

    assert await titles("") == [("Bins", False), ("Plants", True)]
    assert await titles("&disabled=true") == [("Plants", True)]
    assert await titles("&disabled=false") == [("Bins", False)]


# --- Statistics: history kept, live snapshot not --------------------------


async def test_stats_keep_history_but_drop_the_live_snapshot(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    now = datetime.now(UTC)
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    chore = await make_chore(
        household=household, title="Plants", disabled=True, with_occurrence=False
    )
    # Its open occurrence is weeks overdue: counted as live, it would be "currently overdue".
    await make_occurrence(chore=chore, scheduled_for=today - timedelta(days=30))
    await make_occurrence(
        chore=chore,
        scheduled_for=today - timedelta(days=31),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=today - timedelta(days=3),
    )
    client = await auth_client(user)

    body = (await client.get("/api/v1/stats")).json()
    assert body["kpis"]["completed_in_range"] == 1
    assert body["kpis"]["currently_overdue"] == 0
    assert body["kpis"]["active_chores"] == 0
    assert body["status_breakdown"] == {"overdue": 0, "today": 0, "soon": 0}

    options = (await client.get("/api/v1/stats/chores")).json()
    assert [(o["title"], o["disabled"]) for o in options] == [("Plants", True)]
    assert (await client.get(f"/api/v1/stats/chores/{chore.id}")).status_code == 200


async def test_reenabling_keeps_a_slot_that_is_not_overdue(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Parked for a day, a weekly chore due next Saturday must not come back due today: only a
    # stale (overdue) slot is restarted. The start date is long past, so a restart would land
    # on today rather than coincide with the slot it already has.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        start_date=LONG_AGO,
        repeats=RepeatPeriod.weekly,
        disabled=True,
        with_occurrence=False,
    )
    await make_occurrence(
        chore=chore,
        scheduled_for=datetime(2026, 11, 28, tzinfo=UTC),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=datetime(2026, 11, 28, 9, tzinfo=UTC),
    )
    await make_occurrence(chore=chore, scheduled_for=datetime(2026, 12, 12, tzinfo=UTC))
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(repeats="weekly", disabled=False)
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 12, tzinfo=UTC)


async def test_reenabling_reads_today_in_the_household_zone(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 11:00Z on the 5th is already the 6th in Kiritimati (UTC+14): restarting on the UTC date
    # would land a day early, in the household's past.
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 12, 5, 11, 0, tzinfo=UTC))
    user = await make_user()
    household = await make_household(members=[user], timezone="Pacific/Kiritimati")
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    client = await auth_client(user)

    await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=False))
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


async def test_reenabling_an_unscheduled_chore_leaves_its_slot(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No start date, so no grid to restart on: "available since" stands.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.manual, disabled=True
    )
    chore_id = chore.id
    client = await auth_client(user)
    before = await _open_slot(db_session, chore_id)

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_payload(repeats="manual", start_date=None, disabled=False),
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore_id) == before


async def test_stats_keep_the_skips_of_a_disabled_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    now = datetime.now(UTC)
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    chore = await make_chore(household=household, title="Plants", disabled=True)
    await make_occurrence(
        chore=chore,
        scheduled_for=today - timedelta(days=4),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=today - timedelta(days=3),
        skipped=True,
    )
    client = await auth_client(user)

    body = (await client.get("/api/v1/stats")).json()
    assert body["kpis"]["skipped_in_range"] == 1
    assert [(s["title"], s["count"]) for s in body["most_skipped"]] == [("Plants", 1)]


# --- re-enabling keeps the chore's own schedule ---------------------------


async def _parked_chore_with_history(
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    household: Household,
    user: User,
    *,
    repeats: RepeatPeriod,
    repeat_interval: int,
    start: date,
    open_slot: datetime,
) -> int:
    """A disabled chore with one completion behind it and an open slot weeks overdue, so the
    edit takes the snap branch and the phase lives only in the occurrence chain."""
    chore = await make_chore(
        household=household,
        start_date=start,
        repeats=repeats,
        repeat_interval=repeat_interval,
        disabled=True,
        with_occurrence=False,
    )
    chore_id = chore.id
    await make_occurrence(
        chore=chore,
        scheduled_for=datetime(start.year, start.month, start.day, tzinfo=UTC),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=datetime(start.year, start.month, start.day, 9, tzinfo=UTC),
    )
    await make_occurrence(chore=chore, scheduled_for=open_slot)
    return chore_id


@pytest.mark.parametrize(
    ("repeats", "interval", "start", "open_slot", "expected"),
    [
        # On the 1st: comes back on 1 January, not on the 5th it was switched back on.
        ("monthly", 1, date(2026, 9, 1), datetime(2026, 10, 1, tzinfo=UTC), date(2027, 1, 1)),
        # A Monday chore, unpinned: comes back on Monday the 7th, not Saturday the 5th.
        ("weekly", 1, date(2026, 10, 5), datetime(2026, 10, 12, tzinfo=UTC), date(2026, 12, 7)),
        # Every 2 weeks from Monday 5 Oct: 19 Oct, ... 30 Nov, 14 Dec. Not the 7th.
        ("weekly", 2, date(2026, 10, 5), datetime(2026, 10, 19, tzinfo=UTC), date(2026, 12, 14)),
    ],
    ids=["monthly-day-of-month", "weekly-weekday", "fortnightly-phase"],
)
async def test_reenabling_keeps_the_chores_own_schedule(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    repeats: str,
    interval: int,
    start: date,
    open_slot: datetime,
    expected: date,
) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore_id = await _parked_chore_with_history(
        make_chore,
        make_occurrence,
        household,
        user,
        repeats=RepeatPeriod(repeats),
        repeat_interval=interval,
        start=start,
        open_slot=open_slot,
    )
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_payload(
            repeats=repeats,
            repeat_interval=interval,
            start_date=start.isoformat(),
            disabled=False,
        ),
    )
    assert resp.status_code == 200
    slot = await _open_slot(db_session, chore_id)
    assert slot == datetime(expected.year, expected.month, expected.day, tzinfo=UTC)


async def test_reenabling_a_never_done_chore_keeps_its_start_dates_phase(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No completions, so the slot is re-seeded from the start date and THEN rolled: a
    # Monday start comes back on a Monday.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household,
        start_date=date(2026, 10, 5),
        repeats=RepeatPeriod.weekly,
        disabled=True,
    )
    client = await auth_client(user)

    await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(repeats="weekly", start_date="2026-10-05", disabled=False),
    )
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 7, tzinfo=UTC)


# --- calendar turns: parked weeks pass turns -------------------------------


async def _calendar_turn_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    *,
    open_slot: datetime,
    turns_follow_calendar: bool = True,
    on_the_hook: str | None = "anna",
) -> tuple[Household, list[User], int]:
    """Daily, alphabetical, 7-slot calendar turns from Monday 5 Oct, parked with Anna on the
    hook (or nobody, with `on_the_hook=None`). Turn k is days 7k..7k+6 from the start."""
    anna = await make_user(email="anna@example.com", first_name="Anna")
    ben = await make_user(email="ben@example.com", first_name="Ben")
    cleo = await make_user(email="cleo@example.com", first_name="Cleo")
    household = await make_household(members=[anna, ben, cleo])
    chore = await make_chore(
        household=household,
        start_date=date(2026, 10, 5),
        repeats=RepeatPeriod.daily,
        assignment_type=AssignmentType.alphabetical,
        turn_length=7,
        turns_follow_calendar=turns_follow_calendar,
        assignees=[anna, ben, cleo],
        disabled=True,
        with_occurrence=False,
    )
    chore_id = chore.id
    held = anna if on_the_hook == "anna" else None
    await make_occurrence(chore=chore, scheduled_for=open_slot, assignee=held)
    return household, [anna, ben, cleo], chore_id


def _turn_payload(people: list[User], **overrides: object) -> dict[str, object]:
    return _payload(
        start_date="2026-10-05",
        assignment_type="alphabetical",
        turn_length=7,
        turns_follow_calendar=True,
        assignee_ids=[u.id for u in people],
        **overrides,
    )


async def _assignee(session: AsyncSession, chore_id: int) -> int | None:
    session.expire_all()
    return (
        await session.execute(
            select(ChoreOccurrence.assignee_id).where(
                ChoreOccurrence.chore_id == chore_id,
                ChoreOccurrence.status == OccurrenceStatus.open,
            )
        )
    ).scalar_one()


async def test_reenabling_a_calendar_turn_chore_hands_over_across_a_boundary(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Parked on 20 Oct (turn 2), back on 5 Dec (turn 8): the turn passes once, to Ben. The
    # form resends the shown assignee (Anna), which is not a choice.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 10, 20, tzinfo=UTC),
    )
    anna, ben, _ = people
    anna_id, ben_id = anna.id, ben.id
    client = await auth_client(anna)

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_turn_payload(people, current_assignee_id=anna_id, disabled=False),
    )
    assert resp.status_code == 200
    assert await _assignee(db_session, chore_id) == ben_id


async def test_reenabling_within_the_same_turn_keeps_the_assignee(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Parked on Tue 1 Dec, back on Sat 5 Dec: both in turn 8, so Anna keeps it.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 12, 1, tzinfo=UTC),
    )
    anna_id = people[0].id
    client = await auth_client(people[0])

    await client.patch(f"/api/v1/chores/{chore_id}", json=_turn_payload(people, disabled=False))
    assert await _assignee(db_session, chore_id) == anna_id


async def test_reenabling_honours_an_assignee_chosen_in_the_same_edit(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Across a boundary (would hand to Ben), but the edit picked Cleo: the choice stands.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 10, 20, tzinfo=UTC),
    )
    cleo_id = people[2].id
    client = await auth_client(people[0])

    await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_turn_payload(people, current_assignee_id=cleo_id, disabled=False),
    )
    assert await _assignee(db_session, chore_id) == cleo_id


async def test_reenabling_honours_a_clear_in_the_same_edit(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 10, 20, tzinfo=UTC),
    )
    client = await auth_client(people[0])

    await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_turn_payload(people, clear_current_assignee=True, disabled=False),
    )
    assert await _assignee(db_session, chore_id) is None


async def test_an_ordinary_edit_never_hands_a_calendar_turn_over(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The handover belongs to re-enabling alone. Here an ENABLED chore's start date moves
    # from 7 Dec back to 5 Oct, which re-seeds its never-done slot nine turns earlier: a
    # crossing, but an edit, not weeks passing, so Anna keeps it.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 12, 7, tzinfo=UTC),
    )
    anna_id = people[0].id
    client = await auth_client(people[0])
    enabled = _turn_payload(people, current_assignee_id=anna_id, disabled=False)
    await client.patch(f"/api/v1/chores/{chore_id}", json=enabled | {"start_date": "2026-12-07"})

    resp = await client.patch(f"/api/v1/chores/{chore_id}", json=enabled)
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore_id) == datetime(2026, 10, 5, tzinfo=UTC)
    assert await _assignee(db_session, chore_id) == anna_id


async def test_reenabling_an_unassigned_chore_hands_over_only_once(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Parked with nobody on the hook, re-enabled by a client that sends no assignee choice.
    # A closure over the same span hands over from "nobody", which is the strategy's first
    # pick: Anna. Handing over from the pick the reconcile step had just made gave Ben.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 10, 20, tzinfo=UTC),
        on_the_hook=None,
    )
    anna_id = people[0].id
    client = await auth_client(people[0])

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}", json=_turn_payload(people, disabled=False)
    )
    assert resp.status_code == 200
    assert await _assignee(db_session, chore_id) == anna_id


async def test_reenabling_with_an_earlier_start_date_passes_no_turn(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Never done, parked on 7 Dec. The re-enabling edit moves the start date a week earlier,
    # to Mon 28 Sep, so it re-seeds there, which rolls to 5 Dec (turn 9 from 28 Sep; the
    # parked slot is turn 10). The slot went backwards and the chore never waited past 7 Dec,
    # so no turn passed: Anna keeps it. Measuring from the parked slot (10 vs 9) or from the
    # re-seeded one (0 vs 9) both read turns that never went by.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 12, 7, tzinfo=UTC),
    )
    anna_id = people[0].id
    client = await auth_client(people[0])

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_turn_payload(people, current_assignee_id=anna_id, disabled=False)
        | {"start_date": "2026-09-28"},
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore_id) == datetime(2026, 12, 5, tzinfo=UTC)
    assert await _assignee(db_session, chore_id) == anna_id


@pytest.mark.parametrize(
    ("parked_with_calendar_turns", "edit"),
    [
        # Switched on in the re-enabling edit: the parked weeks were never counted in turns.
        (False, {}),
        # Resized in the same edit: the old turns do not map onto the new ones.
        (True, {"turn_length": 3}),
        # Switched off in the same edit: there are no calendar turns to pass any more.
        (True, {"turns_follow_calendar": False}),
    ],
    ids=["turned-on", "resized", "turned-off"],
)
async def test_reenabling_passes_turns_only_under_unchanged_calendar_turns(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    parked_with_calendar_turns: bool,
    edit: dict[str, object],
) -> None:
    # Each case crosses a boundary (parked 20 Oct, back 5 Dec) and is alphabetical, so a
    # handover would move the chore to Ben: only the turn settings tell the cases apart.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    _, people, chore_id = await _calendar_turn_chore(
        make_user,
        make_household,
        make_chore,
        make_occurrence,
        open_slot=datetime(2026, 10, 20, tzinfo=UTC),
        turns_follow_calendar=parked_with_calendar_turns,
    )
    anna_id = people[0].id
    client = await auth_client(people[0])

    resp = await client.patch(
        f"/api/v1/chores/{chore_id}",
        json=_turn_payload(people, current_assignee_id=anna_id, disabled=False) | edit,
    )
    assert resp.status_code == 200
    assert await _assignee(db_session, chore_id) == anna_id


async def test_reenabling_from_an_ancient_start_date_is_cheap(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A start date can no longer be *set* outside a year of today, but one a chore already has
    # is kept however old (a row from before the bound), and the edit resends it unchanged. A
    # never-done daily chore re-enabled from 1900 must land on today without stepping ~46k
    # slots (the step count is pinned in test_chores_core; this is the endpoint end of it).
    # Not year 1: a slot that early cannot be converted between zones in Python at all.
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=date(1900, 1, 1), repeats=RepeatPeriod.daily, disabled=True
    )
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date="1900-01-01", disabled=False)
    )
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore.id) == datetime(2026, 12, 5, tzinfo=UTC)


# --- undo stays allowed ------------------------------------------------------


async def test_undo_is_allowed_on_a_disabled_chore(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
) -> None:
    # The decision NOT to refuse: correcting history is not work. Complete first while
    # enabled (so the mechanism is live), then disable, then undo.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily)
    client = await auth_client(user)
    done = (await client.post(f"/api/v1/chores/{chore.id}/complete")).json()
    await client.patch(f"/api/v1/chores/{chore.id}", json=_payload(disabled=True))

    assert (await client.delete(f"/api/v1/completions/{done['id']}")).status_code == 204


async def test_a_reenabled_never_done_chore_stays_on_today_after_another_edit(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Re-enabling rolled the slot to today. A later edit that leaves the date and schedule
    # alone must not re-seed it from the start date, or the backlog the roll cleared comes
    # straight back (from year 1 on a pre-bound chore, ~740k slots).
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(
        household=household, start_date=LONG_AGO, repeats=RepeatPeriod.daily, disabled=True
    )
    chore_id = chore.id
    client = await auth_client(user)

    await client.patch(f"/api/v1/chores/{chore_id}", json=_payload(disabled=False))
    assert await _open_slot(db_session, chore_id) == datetime(2026, 12, 5, tzinfo=UTC)

    resp = await client.patch(f"/api/v1/chores/{chore_id}", json=_payload(title="Renamed"))
    assert resp.status_code == 200
    assert await _open_slot(db_session, chore_id) == datetime(2026, 12, 5, tzinfo=UTC)
