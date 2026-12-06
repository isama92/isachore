"""The start date window: a start date may be set at most a year either side of the
household's today. Every overdue walk and "skip all" costs one step or one row per missed slot
from the start date, so an unbounded one (year 1) was ~740k of each, and year 9999 has no next
slot at all. A date a chore already has is kept, however old."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models import Chore, ChoreOccurrence, Household, OccurrenceStatus, RepeatPeriod, User

MakeUser = Callable[..., Awaitable[User]]
MakeHousehold = Callable[..., Awaitable[Household]]
MakeChore = Callable[..., Awaitable[Chore]]
MakeOccurrence = Callable[..., Awaitable[ChoreOccurrence]]
AuthClient = Callable[[User], Awaitable[AsyncClient]]

# Today is 5 Dec 2026 in UTC, so the window is 5 Dec 2025 to 5 Dec 2027.
PINNED_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
FIRST = date(2025, 12, 5)
LAST = date(2027, 12, 5)
# Outside the window, as a chore created before the bound existed could still have.
OLD = date(2020, 1, 1)


# The suite accepts any start date by default (`_open_start_date_window` in conftest).
pytestmark = pytest.mark.usefixtures("start_date_window")


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now", lambda: PINNED_NOW)


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "title": "Water the plants",
        "start_date": PINNED_NOW.date().isoformat(),
        "repeats": "daily",
        "assignment_type": "manual",
    }
    base.update(overrides)
    return base


async def _chore_count(session: AsyncSession, household_id: int) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(Chore).where(Chore.household_id == household_id)
        )
    ).scalar_one()


async def _organiser(make_user: MakeUser, make_household: MakeHousehold) -> tuple[User, int]:
    user = await make_user()
    household = await make_household(members=[user])
    return user, household.id


# --- create ------------------------------------------------------------------


@pytest.mark.parametrize("start", [FIRST, LAST], ids=["a-year-back", "a-year-ahead"])
async def test_create_accepts_the_window_edges(
    make_user: MakeUser,
    make_household: MakeHousehold,
    auth_client: AuthClient,
    start: date,
) -> None:
    user, household_id = await _organiser(make_user, make_household)
    client = await auth_client(user)

    resp = await client.post(
        "/api/v1/chores",
        json=_payload(household_id=household_id, start_date=start.isoformat()),
    )
    assert resp.status_code == 201
    assert resp.json()["start_date"] == start.isoformat()


@pytest.mark.parametrize(
    "start",
    [date(2025, 12, 4), date(2027, 12, 6), date(1, 1, 1), date(9999, 12, 31)],
    ids=["a-day-too-early", "a-day-too-late", "year-1", "year-9999"],
)
async def test_create_refuses_a_start_date_outside_the_window(
    make_user: MakeUser,
    make_household: MakeHousehold,
    auth_client: AuthClient,
    db_session: AsyncSession,
    start: date,
) -> None:
    user, household_id = await _organiser(make_user, make_household)
    client = await auth_client(user)

    resp = await client.post(
        "/api/v1/chores",
        json=_payload(household_id=household_id, start_date=start.isoformat()),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "The start date must be between 2025-12-05 and 2027-12-05."
    assert await _chore_count(db_session, household_id) == 0


async def test_create_needs_no_start_date_for_an_unscheduled_chore(
    make_user: MakeUser, make_household: MakeHousehold, auth_client: AuthClient
) -> None:
    user, household_id = await _organiser(make_user, make_household)
    client = await auth_client(user)

    resp = await client.post(
        "/api/v1/chores",
        json=_payload(household_id=household_id, start_date=None, repeats="manual"),
    )
    assert resp.status_code == 201
    assert resp.json()["start_date"] is None


@pytest.mark.parametrize(
    ("start", "expected"),
    [(date(2025, 12, 5), 400), (date(2027, 12, 6), 201)],
    ids=["utc-first-day-is-too-early", "utc-day-after-last-is-allowed"],
)
async def test_the_window_is_around_the_households_today(
    make_user: MakeUser,
    make_household: MakeHousehold,
    auth_client: AuthClient,
    monkeypatch: pytest.MonkeyPatch,
    start: date,
    expected: int,
) -> None:
    # 11:00Z on the 5th is already the 6th in Kiritimati (UTC+14), so the window there is
    # 6 Dec 2025 to 6 Dec 2027. UTC's today would give the opposite answer for both dates.
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 12, 5, 11, 0, tzinfo=UTC))
    user = await make_user()
    household = await make_household(members=[user], timezone="Pacific/Kiritimati")
    client = await auth_client(user)

    resp = await client.post(
        "/api/v1/chores",
        json=_payload(household_id=household.id, start_date=start.isoformat()),
    )
    assert resp.status_code == expected


# --- edit --------------------------------------------------------------------


async def test_edit_keeps_a_start_date_the_chore_already_has(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    # The decision NOT to check: the form resends the stored date on every save, so checking
    # it unconditionally would lock every chore older than the window out of being edited.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=OLD, repeats=RepeatPeriod.daily)
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(title="Renamed", start_date=OLD.isoformat()),
    )
    assert resp.status_code == 200
    assert resp.json()["title"] == "Renamed"
    assert resp.json()["start_date"] == OLD.isoformat()


@pytest.mark.parametrize(
    "stored", [PINNED_NOW.date(), OLD], ids=["from-an-in-range-date", "from-an-old-date"]
)
async def test_edit_refuses_changing_the_start_date_to_one_outside_the_window(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
    stored: date,
) -> None:
    # From an old date too: the exemption is for the date the chore has, not for any chore
    # that is already outside the window.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=stored, repeats=RepeatPeriod.daily)
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(title="Renamed", start_date="2019-06-01"),
    )
    assert resp.status_code == 400
    after = (await client.get(f"/api/v1/chores/{chore.id}")).json()
    assert after["title"] == "Clean the bathroom"
    assert after["start_date"] == stored.isoformat()


async def test_rescheduling_a_never_completed_chore_holds_its_kept_date_to_the_window(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    # The date is unchanged, but a never-closed chore restarts from it under the new rule, so
    # keeping it would bring the backlog back: yearly from 2020 is a handful of slots, daily
    # is thousands (from year 1, ~740k).
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=OLD, repeats=RepeatPeriod.yearly)
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date=OLD.isoformat(), repeats="daily")
    )
    assert resp.status_code == 400
    assert (await client.get(f"/api/v1/chores/{chore.id}")).json()["repeats"] == "yearly"


async def test_rescheduling_a_chore_with_history_keeps_its_old_date(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    make_occurrence: MakeOccurrence,
    auth_client: AuthClient,
) -> None:
    # The decision NOT to check: with a closure behind it the open slot is only snapped, never
    # restarted from the start date, so refusing would make an old chore unschedulable for no
    # gain. A skip counts as a closure here, as everywhere the chain is structural.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=OLD, repeats=RepeatPeriod.yearly)
    await make_occurrence(
        chore=chore,
        scheduled_for=datetime(2026, 1, 1, tzinfo=UTC),
        status=OccurrenceStatus.done,
        completed_by=user,
        completed_at=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        skipped=True,
    )
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}",
        json=_payload(start_date=OLD.isoformat(), repeats="weekly", repeat_interval=2),
    )
    assert resp.status_code == 200
    assert resp.json()["repeats"] == "weekly"
    assert resp.json()["start_date"] == OLD.isoformat()


async def test_edit_accepts_moving_an_old_start_date_into_the_window(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, start_date=OLD, repeats=RepeatPeriod.daily)
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date=FIRST.isoformat())
    )
    assert resp.status_code == 200
    assert resp.json()["start_date"] == FIRST.isoformat()


async def test_scheduling_an_unscheduled_chore_holds_the_new_date_to_the_window(
    make_user: MakeUser,
    make_household: MakeHousehold,
    make_chore: MakeChore,
    auth_client: AuthClient,
) -> None:
    # No start date to None-to-date is a change like any other.
    user = await make_user()
    household = await make_household(members=[user])
    chore = await make_chore(household=household, repeats=RepeatPeriod.manual)
    client = await auth_client(user)

    resp = await client.patch(
        f"/api/v1/chores/{chore.id}", json=_payload(start_date=OLD.isoformat())
    )
    assert resp.status_code == 400
    assert (await client.get(f"/api/v1/chores/{chore.id}")).json()["repeats"] == "manual"
