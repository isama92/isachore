from datetime import date, datetime
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.core.chores import MAX_INTERVAL
from app.core.richtext import MAX_RICH_TEXT_LENGTH, sanitise_description
from app.models import AssignmentType, RepeatPeriod
from app.schemas.household import HouseholdMemberRead
from app.schemas.tag import TagRead

# A Monday-first weekday ordinal, as Python's `date.weekday()` numbers them (0 = Monday ..
# 6 = Sunday). NOT ISO-8601, which numbers weekdays 1..7, and not JavaScript's
# `Date.getDay()`, which starts at Sunday: the frontend indexes a Monday-first key array
# rather than calling getDay(), so the two agree.
Weekday = Annotated[int, Field(ge=0, le=6)]

# A rich text field: length-checked on the raw markup, then reduced to the allowlist in
# `app.core.richtext`, which is where the format and the reasoning behind it live.
#
# The cap sits *inside* the Annotated rather than on the field so the ordering is visible
# where it is defined. Pydantic runs constraints before an AfterValidator either way, and
# that is the order we want: the cap bounds what the server agrees to parse, and sanitising
# can only shrink from there, never rescue an oversized payload.
#
# This is the mirror image of NormalisedEmail (schemas/user.py), where the None sits outside
# the alias so the validator only sees the non-None member. Here it is inside, so the
# validator also runs for a missing value - deliberate, because collapsing blank HTML to
# NULL is the same job and `sanitise_description` handles None itself.
SanitisedHtml = Annotated[
    str | None,
    Field(max_length=MAX_RICH_TEXT_LENGTH),
    AfterValidator(sanitise_description),
]


def _normalised_schedule(
    repeats: RepeatPeriod,
    start_date: date | None,
    repeat_interval: int,
    weekdays: list[int] | None,
) -> tuple[date | None, int, list[int] | None]:
    """The canonical (start_date, repeat_interval, weekdays) triple: weekdays sorted and
    deduplicated but kept only for `weekly`, and the interval (forced to 1) plus the start
    date (forced to None) dropped for `manual`, which never recurs and so has nothing to
    start from - it opens at creation and reopens at each completion instead.

    Normalising rather than rejecting, because a 422 here would fire every time someone
    flipped the period from weekly to daily before the form cleared the weekday list -
    `turn_length` sets the same ignore-when-irrelevant precedent. Dropping the value rather
    than merely ignoring it stops a stale weekday set silently reactivating on a switch
    back to weekly, and the read-back (`weekdays: null`) makes the drop visible. An empty
    list means what NULL means, unpinned, so it collapses to None too.

    A *missing* start date is the one thing rejected rather than normalised, for the periods
    that need one: defaulting it would silently invent a schedule, and `first_occurrence`
    has no slot to open without it.
    """
    if repeats == RepeatPeriod.manual:
        return None, 1, None
    if start_date is None:
        # Reads as copy, not as a field name: the frontend's 422 formatter passes a
        # `value_error` through verbatim (lib/validationError.ts), deliberately, because a
        # generic would say less. So whatever is written here IS what the user is shown.
        raise ValueError("A start date is required unless the chore is unscheduled")
    if repeats != RepeatPeriod.weekly or not weekdays:
        return start_date, repeat_interval, None
    return start_date, repeat_interval, sorted(set(weekdays))


def _turns_follow_calendar(
    requested: bool, repeats: RepeatPeriod, assignment_type: AssignmentType, turn_length: int
) -> bool:
    """`turns_follow_calendar` where it means something, False everywhere else: it needs a
    turn longer than one slot, a grid to count slots on (not `manual` repeats) and a strategy
    that rotates (not the `manual` one). Normalised rather than rejected for the same reason
    as the schedule above: the form only shows the checkbox under "Take turns", so a stale
    True left over from a previous edit must not 422 or silently reactivate later."""
    return (
        requested
        and turn_length > 1
        and repeats != RepeatPeriod.manual
        and assignment_type != AssignmentType.manual
    )


class ChoreHouseholdRead(BaseModel):
    """The household a chore belongs to, embedded in both chore reads (it sits on
    ChoreReadBase) so the list column and the read-only edit header can show its name
    without a second request.

    Also embedded in `DueChoreRead`, `UnscheduledChoreRead`, `HistoryEntryRead` and the
    History filter options, which is what makes `timezone` here reach every household-scoped
    surface at once."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    # The zone this household's due dates are anchored to. On the wire so the frontend renders
    # a timestamp in the same zone the server judged it in - otherwise a slot stored at 22:00Z
    # shows as "4 Aug" beside a server-computed "Due today" that means the 5th. A plain `str`
    # for the same reason as on HouseholdListRead: read models do not re-validate.
    timezone: str


class ChoreReadBase(BaseModel):
    """Everything both chore reads carry. The two differ only in how they answer "is there
    a description": the detail read sends the HTML, the management list sends a flag."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    # None for an unscheduled chore, which has no start date (see the model).
    start_date: date | None
    repeats: RepeatPeriod
    assignment_type: AssignmentType
    # Completions one assignee holds before the chore hands off (1 = every completion).
    turn_length: int
    # True: a turn is `turn_length` grid slots counted from `start_date`, skipped or not.
    turns_follow_calendar: bool
    # Periods between occurrences (1 = every period), and the Monday-first weekdays a weekly
    # chore falls on. None means unpinned: the chore keeps whatever weekday its occurrences
    # already sit on. For a chore created unpinned that is its start date's weekday, but a
    # chore that was pinned and then unpinned keeps the weekday it was snapped to, so do not
    # present None as "derived from the start date".
    repeat_interval: int
    weekdays: list[int] | None
    # Parked: listed here and kept in Statistics, but never offered as work.
    disabled: bool
    created_at: datetime
    household: ChoreHouseholdRead
    # The full pool of people the chore can rotate between, in the data-minimised member
    # shape (no email). Load-bearing: GET /chores/{id} is open to every role, because the
    # description dialog on My Chores and Unscheduled fetches it, so a full UserRead here
    # handed a helper their housemates' email addresses - and this is the ONLY route that
    # exposed UserRead to a household peer at all. Everything the UI does with these is read a
    # name (`fullName` takes both parts), an `.id` or a `.length`, so this is the floor rather
    # than a step towards a narrower one.
    assignees: list[HouseholdMemberRead]
    # Who is on the hook right now (the open occurrence's assignee); None when the
    # chore is unassigned/shared. Every live chore has an open occurrence, whatever
    # its period, so this is not a "no occurrence" signal.
    current_assignee: HouseholdMemberRead | None = None
    tags: list[TagRead]


class ChoreRead(ChoreReadBase):
    """A single chore: create, `GET /chores/{id}` and patch. Open to every role, since the
    description dialog on My Chores and Unscheduled fetches it."""

    description: str | None


class ChoreListRead(ChoreReadBase):
    """A row of the management list.

    The management table never renders the HTML, and at 100 rows a page a
    `MAX_RICH_TEXT_LENGTH` field on each was by some way the largest payload in the app
    (measured on the dev seed with five described chores: 103 kB down to 12 kB). Whoever
    wants the description reads the chore.

    Unlike DueChoreRead / UnscheduledChoreRead, whose flag drives the marker icon on the
    ChoreRow, nothing on the management page renders this one *yet*: it is here so every
    chore list answers "is there a description" the same way, and so adding that marker
    later needs no API change.

    NULL is the only "no description" - `core.richtext` collapses visually-empty HTML on
    write - so this needs no emptiness check.
    """

    has_description: bool


class ChoreCreate(BaseModel):
    household_id: int
    title: str = Field(min_length=1, max_length=255)
    description: SanitisedHtml = None
    # Required for every period but `manual`, where it is dropped; see _normalised_schedule.
    start_date: date | None = None
    repeats: RepeatPeriod
    assignment_type: AssignmentType
    # >= 1; the "take turns" UI uses >= 2, 1 means hand off every completion.
    turn_length: int = Field(default=1, ge=1)
    # "Skips use up the turn": count turns in grid slots from `start_date` rather than completions.
    # Forced to False where it means nothing (see `_turns_follow_calendar`).
    turns_follow_calendar: bool = False
    # How many periods between occurrences. Capped at core.chores.MAX_INTERVAL, which is
    # what keeps a yearly rule's month arithmetic inside datetime's year range.
    repeat_interval: int = Field(default=1, ge=1, le=MAX_INTERVAL)
    # Which weekdays a weekly chore falls on; None or empty means unpinned.
    weekdays: list[Weekday] | None = None
    assignee_ids: list[int] = Field(default_factory=list)
    # Who starts on the hook. Used for `manual` (you set it); for the auto strategies
    # the initial assignee is derived, but an explicit pool member is honoured.
    current_assignee_id: int | None = None
    # Make the chore unassigned/shared, so it shows for every household member. Takes
    # precedence over `current_assignee_id`.
    #
    # A separate field because `current_assignee_id: null` already means something else, and
    # cannot be reinterpreted: it means "no explicit choice", and the update path then keeps a
    # still-valid assignee rather than clearing it (see _reconcile_open_occurrence). That
    # matters because `ChoreForm` submits null routinely whenever its picker is hidden - an
    # empty pool, or an auto strategy on the create page - so if null cleared the assignee,
    # editing a random chore's title would silently unassign it. "Nobody" and "no opinion" are
    # two different messages and each needs its own way to be said.
    clear_current_assignee: bool = False
    tag_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _canonicalise_schedule(self) -> Self:
        # Safe to assign in an "after" validator: validate_assignment is off, so this does
        # not re-trigger validation.
        self.start_date, self.repeat_interval, self.weekdays = _normalised_schedule(
            self.repeats, self.start_date, self.repeat_interval, self.weekdays
        )
        self.turns_follow_calendar = _turns_follow_calendar(
            self.turns_follow_calendar, self.repeats, self.assignment_type, self.turn_length
        )
        return self


class ChoreUpdate(BaseModel):
    """Full replace of an editable chore. The household is fixed at creation and
    intentionally not editable here."""

    title: str = Field(min_length=1, max_length=255)
    description: SanitisedHtml = None
    start_date: date | None = None
    repeats: RepeatPeriod
    assignment_type: AssignmentType
    turn_length: int = Field(default=1, ge=1)
    # "Skips use up the turn": count turns in grid slots from `start_date` rather than completions.
    # Forced to False where it means nothing (see `_turns_follow_calendar`).
    turns_follow_calendar: bool = False
    repeat_interval: int = Field(default=1, ge=1, le=MAX_INTERVAL)
    weekdays: list[Weekday] | None = None
    assignee_ids: list[int] = Field(default_factory=list)
    current_assignee_id: int | None = None
    # Make the chore unassigned/shared, so it shows for every household member. Takes
    # precedence over `current_assignee_id`.
    #
    # A separate field because `current_assignee_id: null` already means something else, and
    # cannot be reinterpreted: it means "no explicit choice", and the update path then keeps a
    # still-valid assignee rather than clearing it (see _reconcile_open_occurrence). That
    # matters because `ChoreForm` submits null routinely whenever its picker is hidden - an
    # empty pool, or an auto strategy on the create page - so if null cleared the assignee,
    # editing a random chore's title would silently unassign it. "Nobody" and "no opinion" are
    # two different messages and each needs its own way to be said.
    clear_current_assignee: bool = False
    tag_ids: list[int] = Field(default_factory=list)
    # Park the chore (see the model). Update-only: a new chore, a clone included, always
    # starts enabled. Optional, unlike the rest of this full replace: None keeps the current
    # value. The field arrived after token clients existed, so a client that predates it
    # sends no value, and reading that as False would re-enable every disabled chore it edits
    # (and roll its slot forward) behind the household's back.
    disabled: bool | None = None

    @model_validator(mode="after")
    def _canonicalise_schedule(self) -> Self:
        self.start_date, self.repeat_interval, self.weekdays = _normalised_schedule(
            self.repeats, self.start_date, self.repeat_interval, self.weekdays
        )
        self.turns_follow_calendar = _turns_follow_calendar(
            self.turns_follow_calendar, self.repeats, self.assignment_type, self.turn_length
        )
        return self
