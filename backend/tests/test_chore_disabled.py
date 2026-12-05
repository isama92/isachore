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


async def test_patch_without_the_field_enables(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    # PATCH is a documented full replace, so an omitted field takes its default.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, disabled=True)
    client = await auth_client(user)

    resp = await client.patch(f"/api/v1/chores/{chore.id}", json=_payload())
    assert resp.json()["disabled"] is False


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
