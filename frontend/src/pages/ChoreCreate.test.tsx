import { describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes } from 'react-router'
import ChoreCreate from './ChoreCreate'
import { formatDate, startDateWindow, todayISO } from '../lib/chores'
import { mockFetch, renderWithProviders, membershipsFor } from '../test/utils'
import { makeChore, makeHousehold, makeHouseholdMember, makeTag, makeUser } from '../test/fixtures'
import type { Page } from '../lib/types'

// jsdom cannot drive a contenteditable, so the rich text editor is swapped for a textarea with
// the same contract. See src/test/richTextEditorMock.tsx for why, and
// src/components/rich-text/RichTextEditor.test.tsx for the real editor's own coverage.
vi.mock('@/components/rich-text/RichTextEditor', () => import('../test/richTextEditorMock'))

const me = makeUser({ id: 1, first_name: 'Alex', last_name: 'Kim' })

// The members and tags endpoints carry a query string, so match them by pattern.
const MEMBERS = /\/api\/v1\/households\/\d+\/members/
const TAGS = /\/api\/v1\/tags(\?|$)/

function page<T>(items: T[]): Page<T> {
  return { items, total: items.length, page: 1, page_size: 100 }
}

function postBody(mock: ReturnType<typeof mockFetch>): Record<string, unknown> {
  const call = mock.mock.calls.find(([, init]) => init?.method === 'POST')
  if (!call) throw new Error('no POST call recorded')
  return JSON.parse(String(call[1]?.body)) as Record<string, unknown>
}

function jsonBody(data: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    statusText: `HTTP ${status}`,
    json: async () => data,
  } as Response
}

// A single-household set of mocks (the common case).
function singleHouseholdMocks() {
  return mockFetch([
    { path: /\/api\/v1\/households(\?|$)/, method: 'GET', body: page([makeHousehold({ id: 1 })]) },
    {
      path: MEMBERS,
      method: 'GET',
      body: page([makeHouseholdMember({ id: 2, first_name: 'Jo', last_name: 'Ng' })]),
    },
    { path: TAGS, method: 'GET', body: page([makeTag({ id: 3, name: 'deep-clean' })]) },
    { path: '/api/v1/chores', method: 'POST', status: 201, body: makeChore() },
  ])
}

// Two households whose local dates can never agree: +14 and -11 are 25 hours apart, so they sit
// on different calendar days at every instant. That is what lets the household-switch test below
// assert a change without pinning a clock.
function twoZoneMocks() {
  return mockFetch([
    {
      path: /\/api\/v1\/households(\?|$)/,
      method: 'GET',
      body: page([
        makeHousehold({ id: 1, name: 'East', timezone: 'Pacific/Kiritimati' }),
        makeHousehold({ id: 2, name: 'West', timezone: 'Pacific/Niue' }),
      ]),
    },
    { path: MEMBERS, method: 'GET', body: page([]) },
    { path: TAGS, method: 'GET', body: page([]) },
    { path: '/api/v1/chores', method: 'POST', status: 201, body: makeChore() },
  ])
}

function withRoutes(state?: unknown) {
  return renderWithProviders(
    <Routes>
      <Route path="/chores/new" element={<ChoreCreate />} />
      <Route path="/chores" element={<div>chores-list</div>} />
    </Routes>,
    {
      authValue: { user: me, memberships: membershipsFor('organiser', 1, 2) },
      route: '/chores/new',
      state,
    },
  )
}

// A start date inside the window the form allows (a year either side of the household's
// today) and not today itself, so a clone that carries it reads differently from one that fell
// back. Relative rather than fixed, or the clone tests would start failing a year on.
const CLONED_START = (() => {
  const [y, m, d] = todayISO(makeHousehold().timezone).split('-').map(Number)
  return new Date(Date.UTC(y, m - 1, d + 10)).toISOString().slice(0, 10)
})()

// The prefill payload a chore's "Clone" action pushes into router state.
function cloneState(overrides: Record<string, unknown> = {}) {
  return {
    clone: {
      household_id: 1,
      title: 'Scrub the tub',
      description: 'Do it well',
      start_date: CLONED_START,
      repeats: 'daily',
      assignment_type: 'least_done',
      assignee_ids: [2],
      tag_ids: [3],
      repeat_interval: 1,
      turn_length: 1,
      turns_follow_calendar: false,
      weekdays: [],
      ...overrides,
    },
  }
}

describe('ChoreCreate', () => {
  it('renders member and tag options after loading', async () => {
    singleHouseholdMocks()
    renderWithProviders(<ChoreCreate />, { authValue: { user: me }, route: '/chores/new' })

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    // Members and tags both live behind searchable multi-selects; open each to
    // see their options.
    await user.click(await screen.findByRole('button', { name: 'Assignees' }))
    expect(await screen.findByRole('option', { name: 'Jo Ng' })).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.getByLabelText('Title')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Tags' }))
    expect(await screen.findByRole('option', { name: 'deep-clean' })).toBeInTheDocument()
  })

  it('labels the notes field as Description', async () => {
    singleHouseholdMocks()
    renderWithProviders(<ChoreCreate />, { authValue: { user: me }, route: '/chores/new' })

    expect(await screen.findByLabelText('Description')).toBeInTheDocument()
    expect(screen.queryByLabelText('Notes')).not.toBeInTheDocument()
  })

  it('hides the household select for a single household but still sends household_id', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    await screen.findByLabelText('Title')
    expect(screen.queryByRole('combobox', { name: 'Household' })).not.toBeInTheDocument()
    await userEvent.type(screen.getByLabelText('Title'), 'Scrub the tub')
    await userEvent.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ title: 'Scrub the tub', household_id: 1 })
  })

  it('offers no Disabled checkbox and sends no flag', async () => {
    // A new chore always starts enabled; POST /chores has no such field.
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    await userEvent.type(await screen.findByLabelText('Title'), 'Scrub the tub')
    expect(screen.queryByRole('checkbox', { name: 'Disabled' })).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).not.toHaveProperty('disabled')
  })

  it('creates a chore with the selected assignees and tags, then navigates', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Scrub the tub')
    // Pick the assignee via the searchable multi-select, then close it.
    await user.click(screen.getByRole('button', { name: 'Assignees' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.keyboard('{Escape}')
    // Pick the tag via the searchable multi-select, then close it.
    await user.click(screen.getByRole('button', { name: 'Tags' }))
    await user.click(await screen.findByRole('option', { name: 'deep-clean' }))
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Daily' }))
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Least done' }))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    expect(await screen.findByText('chores-list')).toBeInTheDocument()
    expect(postBody(fetchMock)).toMatchObject({
      title: 'Scrub the tub',
      household_id: 1,
      repeats: 'daily',
      assignment_type: 'least_done',
      assignee_ids: [2],
      tag_ids: [3],
      // Unset recurrence detail: every period, unpinned.
      repeat_interval: 1,
      weekdays: null,
    })
  })

  it('pins the selected weekdays, reporting them Monday-first', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Washing machine')
    // Weekly is the default, so the weekday row already shows. Click out of order.
    await user.click(screen.getByRole('button', { name: 'Friday' }))
    await user.click(screen.getByRole('button', { name: 'Tuesday' }))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ repeats: 'weekly', weekdays: [1, 4] })
  })

  it('submits a typed interval and names the period beside it', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Dishwasher')
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Daily' }))
    // The unit agrees with the number in the box, singular at one.
    expect(screen.getByText('day')).toBeInTheDocument()
    await user.clear(screen.getByLabelText('Repeat every'))
    await user.type(screen.getByLabelText('Repeat every'), '14')
    expect(screen.getByLabelText('Repeat every')).toHaveValue(14)
    expect(screen.getByText('days')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ repeats: 'daily', repeat_interval: 14 })
  })

  it('hides the schedule controls for an unscheduled chore and submits them unset', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Fix the shelf')
    // The start date is on screen for the default (weekly) period, so its disappearance
    // below is the switch's doing rather than something the form never rendered. Matched by
    // role: the trigger's accessible name carries the formatted date as well as the label.
    expect(screen.getByRole('button', { name: /Start date/ })).toBeInTheDocument()
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Unscheduled' }))

    expect(screen.queryByLabelText('Repeat every')).not.toBeInTheDocument()
    expect(screen.queryByRole('toolbar', { name: 'On these days' })).not.toBeInTheDocument()
    expect(screen.queryByText(/without pinning a day/)).not.toBeInTheDocument()
    // Nothing about an unscheduled chore is dated, so the start date goes too.
    expect(screen.queryByRole('button', { name: /Start date/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      repeats: 'manual',
      repeat_interval: 1,
      weekdays: null,
      start_date: null,
    })
  })

  it('restores the start date when the period stops being unscheduled', async () => {
    // Round trip: an unscheduled chore holds no start date, so switching back to a period
    // that needs one must refill it rather than leaving the field blank (which the API
    // would reject) - and it must be visible again for the user to change.
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Water the plants')
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Unscheduled' }))
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Daily' }))

    expect(screen.getByRole('button', { name: /Start date/ })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    // Today in the selected HOUSEHOLD's zone, not the viewer's: `start_date` is a calendar
    // date the backend reads in that zone, so the two genuinely differ for part of every day.
    expect(postBody(fetchMock)).toMatchObject({
      repeats: 'daily',
      start_date: todayISO(makeHousehold().timezone),
    })
  })

  it('drops pinned weekdays when the period stops being weekly, keeping the interval', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Deep clean')
    await user.click(screen.getByRole('button', { name: 'Tuesday' }))
    await user.clear(screen.getByLabelText('Repeat every'))
    await user.type(screen.getByLabelText('Repeat every'), '3')
    // Monthly cannot be pinned, so the row goes away and the stale day must not be sent.
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Monthly' }))
    expect(screen.queryByRole('toolbar', { name: 'On these days' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      repeats: 'monthly',
      repeat_interval: 3,
      weekdays: null,
    })
  })

  it('falls back to an interval of one when the field is cleared', async () => {
    // Only the cleared case is worth testing: min={1} makes 0 a native constraint
    // violation, so the click might never reach the submit handler at all.
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Bins')
    await user.clear(screen.getByLabelText('Repeat every'))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ repeat_interval: 1 })
  })

  it('bounds the interval to what the API accepts', async () => {
    // The bound mirrors the backend's MAX_INTERVAL. It matters because an over-cap value
    // comes back as a pydantic 422 whose `detail` is a list, which the api wrapper cannot
    // translate, so the form would surface the browser's own untranslated status text.
    // Asserted as the attribute rather than by typing 9999 and submitting: `max` makes
    // that a native constraint violation, so the click never reaches the submit handler
    // (the same reason there is no "typing 0" case for `min`).
    singleHouseholdMocks()
    withRoutes()

    const field = await screen.findByLabelText('Repeat every')
    expect(field).toHaveAttribute('min', '1')
    expect(field).toHaveAttribute('max', '365')
  })

  it('shows take turns only for auto strategies, and no assignee picker until the pool has a member', async () => {
    singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await screen.findByLabelText('Title')
    // Manual is the default: no take-turns checkbox, and no current-assignee picker
    // until the pool has a member. This absence is the pool check, NOT the
    // manual-only gate; the filled-pool case below is what pins that.
    expect(screen.queryByRole('checkbox', { name: 'Take turns' })).not.toBeInTheDocument()
    expect(
      screen.queryByRole('combobox', { name: 'Currently assigned to' }),
    ).not.toBeInTheDocument()

    // Switching to an auto strategy reveals take turns. The picker stays absent, but
    // with an empty pool that says nothing about the strategy either way.
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    expect(screen.getByRole('checkbox', { name: 'Take turns' })).toBeInTheDocument()
    expect(
      screen.queryByRole('combobox', { name: 'Currently assigned to' }),
    ).not.toBeInTheDocument()
  })

  it('submits a turn length when take turns is enabled', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Water plants')
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    await user.click(screen.getByRole('checkbox', { name: 'Take turns' }))
    // The turn-length field appears (defaulting to 2) once take turns is on, and
    // accepts a multi-digit value (the field is string-backed, so it can be cleared).
    const turnLength = screen.getByLabelText('Turn length')
    expect(turnLength).toHaveValue(2)
    await user.clear(turnLength)
    await user.type(turnLength, '14')
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      assignment_type: 'alphabetical',
      turn_length: 14,
      // On by default for a new chore, and shown as soon as take turns is.
      turns_follow_calendar: true,
    })
  })

  it('offers ignore skipped only under take turns, and submits it unticked', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Bins')
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    expect(
      screen.queryByRole('checkbox', { name: 'Skips use up the turn' }),
    ).not.toBeInTheDocument()

    await user.click(screen.getByRole('checkbox', { name: 'Take turns' }))
    const skipsUseUpTurn = screen.getByRole('checkbox', { name: 'Skips use up the turn' })
    expect(skipsUseUpTurn).toBeChecked()
    // The turn-length hint switches to the calendar wording while it is on.
    expect(screen.getByText(/counted from the start date/)).toBeInTheDocument()
    await user.click(skipsUseUpTurn)
    expect(
      screen.getByText('Completions before the chore hands off to the next person.'),
    ).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ turn_length: 2, turns_follow_calendar: false })
  })

  it('never submits ignore skipped once it is hidden', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Bins')
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    await user.click(screen.getByRole('checkbox', { name: 'Take turns' }))
    expect(screen.getByRole('checkbox', { name: 'Skips use up the turn' })).toBeChecked()
    // Unscheduled has no calendar to follow: the option goes, and so must the value, even
    // though take turns and the checkbox's own state are both still on.
    await user.click(screen.getByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Unscheduled' }))
    expect(
      screen.queryByRole('checkbox', { name: 'Skips use up the turn' }),
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ turn_length: 2, turns_follow_calendar: false })
  })

  it('sends ignore skipped as false when take turns was never ticked', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    // Rotating and scheduled, so only the take-turns clause can be what turns it off - and the
    // checkbox's own state starts on for a new chore.
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Bins')
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ turn_length: 1, turns_follow_calendar: false })
  })

  it('sends ignore skipped as false once the strategy goes back to manual', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    // Take turns ticked and the chore scheduled, so only the strategy clause is left to stop it.
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Bins')
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    await user.click(screen.getByRole('checkbox', { name: 'Take turns' }))
    expect(screen.getByRole('checkbox', { name: 'Skips use up the turn' })).toBeChecked()
    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Manual' }))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      assignment_type: 'manual',
      turns_follow_calendar: false,
    })
  })

  it('keeps the ignore skipped choice of a clone that takes turns', async () => {
    singleHouseholdMocks()
    withRoutes(cloneState({ turn_length: 7, turns_follow_calendar: false }))

    expect(await screen.findByRole('checkbox', { name: 'Skips use up the turn' })).not.toBeChecked()
  })

  it('gives a clone that never took turns the new-chore default', async () => {
    singleHouseholdMocks()
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    // The source's false was forced by the API (turn length 1), so it says nothing about intent.
    withRoutes(cloneState())

    await user.click(await screen.findByRole('checkbox', { name: 'Take turns' }))
    expect(screen.getByRole('checkbox', { name: 'Skips use up the turn' })).toBeChecked()
  })

  it('gives a clone whose false was forced by the manual strategy the new-chore default', async () => {
    singleHouseholdMocks()
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    // Takes turns and is scheduled, so only the strategy clause can discard the source's false.
    withRoutes(
      cloneState({ assignment_type: 'manual', turn_length: 3, turns_follow_calendar: false }),
    )

    await user.click(await screen.findByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    expect(screen.getByRole('checkbox', { name: 'Skips use up the turn' })).toBeChecked()
  })

  it('gives a clone whose false was forced by being unscheduled the new-chore default', async () => {
    singleHouseholdMocks()
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    withRoutes(
      cloneState({
        repeats: 'manual',
        start_date: '',
        turn_length: 3,
        turns_follow_calendar: false,
      }),
    )

    await user.click(await screen.findByRole('combobox', { name: 'Repeats' }))
    await user.click(await screen.findByRole('option', { name: 'Daily' }))
    expect(screen.getByRole('checkbox', { name: 'Skips use up the turn' })).toBeChecked()
  })

  it('explains take turns and ignore skipped behind an info icon', async () => {
    singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.click(await screen.findByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))
    await user.click(screen.getByRole('checkbox', { name: 'Take turns' }))

    await user.click(screen.getByRole('button', { name: 'About skips using up the turn' }))
    expect(await screen.findByText(/The turn follows the calendar/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'About taking turns' })).toBeInTheDocument()
  })

  it('resets the current assignee to shared when it is removed from the pool', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Dishes')
    // Manual: add Jo and pick them as the current assignee.
    await user.click(screen.getByRole('button', { name: 'Assignees' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('combobox', { name: 'Currently assigned to' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    // Remove Jo from the pool: the current-assignee picker disappears and submit
    // sends current_assignee_id: null (shared) rather than a stale id.
    await user.click(screen.getByRole('button', { name: 'Remove Jo Ng' }))
    expect(
      screen.queryByRole('combobox', { name: 'Currently assigned to' }),
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ assignee_ids: [], current_assignee_id: null })
  })

  it('still hides the current-assignee picker for an auto strategy with a filled pool', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Dishes')
    // The pool must be non-empty for this to mean anything: the picker is hidden for
    // an empty pool whatever the strategy, so switching strategy alone proves nothing.
    await user.click(screen.getByRole('button', { name: 'Assignees' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.keyboard('{Escape}')
    expect(screen.getByRole('combobox', { name: 'Currently assigned to' })).toBeInTheDocument()

    await user.click(screen.getByRole('combobox', { name: 'Assignment' }))
    await user.click(await screen.findByRole('option', { name: 'Alphabetical' }))

    // Creating is not where you override a rotation: let alphabetical pick its own
    // first assignee. The edit page is the one that passes allowAssigneeOverride.
    expect(
      screen.queryByRole('combobox', { name: 'Currently assigned to' }),
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      assignment_type: 'alphabetical',
      current_assignee_id: null,
    })
  })

  it('lets manual pick the current assignee and submits it', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes()

    const user = userEvent.setup({ pointerEventsCheck: 0 })
    await user.type(await screen.findByLabelText('Title'), 'Dishes')
    // Manual (the default): pick a pool member, which reveals the current-assignee select.
    await user.click(screen.getByRole('button', { name: 'Assignees' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('combobox', { name: 'Currently assigned to' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      assignment_type: 'manual',
      current_assignee_id: 2,
      turn_length: 1,
    })
  })

  it('lets a multi-household user pick the household and resets stale assignees', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const path = url.split('?')[0]
      const method = (init?.method ?? 'GET').toUpperCase()
      if (method === 'GET' && path.endsWith('/api/v1/households')) {
        return jsonBody(
          page([
            makeHousehold({ id: 1, name: 'Flat 3B' }),
            makeHousehold({ id: 2, name: 'Beach House' }),
          ]),
        )
      }
      if (method === 'GET' && /\/households\/1\/members/.test(url)) {
        return jsonBody(page([makeHouseholdMember({ id: 2, first_name: 'Jo', last_name: 'Ng' })]))
      }
      if (method === 'GET' && /\/households\/2\/members/.test(url)) {
        return jsonBody(page([makeHouseholdMember({ id: 5, first_name: 'Mia', last_name: 'Fox' })]))
      }
      if (method === 'GET' && path.endsWith('/api/v1/tags')) return jsonBody(page([]))
      if (method === 'POST' && path.endsWith('/api/v1/chores')) return jsonBody(makeChore(), 201)
      return jsonBody(undefined, 204)
    })
    vi.stubGlobal('fetch', fetchMock)
    withRoutes()
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    // Defaults to the lowest-id household (Flat 3B) and its member.
    await user.type(await screen.findByLabelText('Title'), 'Scrub the tub')
    await user.click(await screen.findByRole('button', { name: 'Assignees' }))
    await user.click(await screen.findByRole('option', { name: 'Jo Ng' }))
    await user.keyboard('{Escape}')

    // Switch to Beach House: its member appears in the picker, the previous one is gone.
    await user.click(screen.getByRole('combobox', { name: 'Household' }))
    await user.click(await screen.findByRole('option', { name: 'Beach House' }))
    await user.click(await screen.findByRole('button', { name: 'Assignees' }))
    expect(await screen.findByRole('option', { name: 'Mia Fox' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Jo Ng' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('option', { name: 'Mia Fox' }))
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')!
    const body = JSON.parse(String(call[1]?.body)) as Record<string, unknown>
    // The chore lands in Beach House with only its own member (Jo Ng dropped).
    expect(body).toMatchObject({ household_id: 2, assignee_ids: [5] })
  })

  it('picks a start date from the calendar and submits it', async () => {
    const fetchMock = mockFetch([
      {
        path: /\/api\/v1\/households(\?|$)/,
        method: 'GET',
        body: page([makeHousehold({ id: 1 })]),
      },
      { path: MEMBERS, method: 'GET', body: page([]) },
      { path: TAGS, method: 'GET', body: page([]) },
      { path: '/api/v1/chores', method: 'POST', status: 201, body: makeChore() },
    ])
    withRoutes()
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    await user.type(await screen.findByLabelText('Title'), 'Dust the shelves')
    await user.click(screen.getByRole('button', { name: /Start date/ }))
    await user.click(await screen.findByText('15'))
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(String(postBody(fetchMock).start_date)).toMatch(/-15$/)
  })

  it('carries the recurrence detail through a clone', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes(cloneState({ repeats: 'weekly', repeat_interval: 3, weekdays: [1, 4] }))
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    await screen.findByLabelText('Title')
    expect(screen.getByLabelText('Repeat every')).toHaveValue(3)
    expect(screen.getByRole('button', { name: 'Tuesday' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Friday' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Monday' })).toHaveAttribute('aria-pressed', 'false')

    await user.click(screen.getByRole('button', { name: 'Add chore' }))
    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ repeat_interval: 3, weekdays: [1, 4] })
  })

  it('prefills the form from clone state and creates a faithful copy in the same household', async () => {
    const fetchMock = singleHouseholdMocks()
    withRoutes(cloneState())
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    // Fields are seeded from the source chore, and its assignee is pre-selected.
    expect(await screen.findByLabelText('Title')).toHaveValue('Scrub the tub')
    expect(screen.getByLabelText('Description')).toHaveValue('Do it well')
    const assigneeTrigger = await screen.findByRole('button', { name: 'Assignees' })
    expect(within(assigneeTrigger).getByText('Jo Ng')).toBeInTheDocument()
    // Same household as the source, so nothing is dropped and no note shows.
    expect(screen.queryByText(/were not added/)).not.toBeInTheDocument()
    // Its start date is inside the window, so it is kept and nothing says otherwise.
    expect(screen.queryByText(/replaced with today/)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      household_id: 1,
      title: 'Scrub the tub',
      description: 'Do it well',
      start_date: CLONED_START,
      repeats: 'daily',
      assignment_type: 'least_done',
      assignee_ids: [2],
      tag_ids: [3],
    })
  })

  it.each(['first', 'last'] as const)(
    'lets the calendar pick the %s day of the window and nothing past it',
    async (edge) => {
      // A clone opens the calendar on its own date's month, which puts the edge in view.
      const window = startDateWindow(todayISO(makeHousehold().timezone))
      const [y, m, d] = window[edge].split('-').map(Number)
      const beyond = new Date(Date.UTC(y, m - 1, d + (edge === 'first' ? -1 : 1)))
        .toISOString()
        .slice(0, 10)
      singleHouseholdMocks()
      withRoutes(cloneState({ start_date: window[edge] }))
      const user = userEvent.setup({ pointerEventsCheck: 0 })

      await screen.findByLabelText('Title')
      await user.click(screen.getByRole('button', { name: /Start date/ }))
      const grid = await screen.findByRole('grid')
      const day = (iso: string) => grid.querySelector(`[data-day="${iso}"]`)
      expect(day(window[edge])).not.toHaveAttribute('data-disabled')
      // The day past the edge can be in a month the calendar does not show at all, which is
      // fine too; if it is shown as an outside day, it must be greyed out.
      const past = day(beyond)
      expect(past === null || past.hasAttribute('data-disabled')).toBe(true)
    },
  )

  it('starts a clone with a start date outside the window on today instead, and says so', async () => {
    // The API refuses a start date more than a year from today, so carrying the source chore's
    // old date would make the clone fail on submit. Replacing it silently could move a weekly
    // chore to another weekday unnoticed, hence the note.
    const fetchMock = singleHouseholdMocks()
    withRoutes(cloneState({ start_date: '2019-06-01' }))
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    await screen.findByLabelText('Title')
    expect(await screen.findByRole('status')).toHaveTextContent(
      `The original start date, ${formatDate('2019-06-01')}, is more than a year from today, so it was replaced with today.`,
    )
    expect(screen.getByRole('button', { name: /Start date/ })).toHaveTextContent(
      formatDate(todayISO(makeHousehold().timezone)),
    )
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock).start_date).toBe(todayISO(makeHousehold().timezone))
  })

  it('drops clone assignees/tags absent from the chosen household and notes it', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const path = url.split('?')[0]
      const method = (init?.method ?? 'GET').toUpperCase()
      if (method === 'GET' && path.endsWith('/api/v1/households')) {
        return jsonBody(
          page([
            makeHousehold({ id: 1, name: 'Flat 3B' }),
            makeHousehold({ id: 2, name: 'Beach House' }),
          ]),
        )
      }
      if (method === 'GET' && /\/households\/1\/members/.test(url)) {
        return jsonBody(page([makeHouseholdMember({ id: 2, first_name: 'Jo', last_name: 'Ng' })]))
      }
      if (method === 'GET' && /\/households\/2\/members/.test(url)) {
        return jsonBody(page([makeHouseholdMember({ id: 5, first_name: 'Mia', last_name: 'Fox' })]))
      }
      if (method === 'GET' && path.endsWith('/api/v1/tags')) {
        // Only the source household (1) owns the cloned tag.
        return url.includes('household_id=1')
          ? jsonBody(page([makeTag({ id: 3, name: 'deep-clean' })]))
          : jsonBody(page([]))
      }
      if (method === 'POST' && path.endsWith('/api/v1/chores')) return jsonBody(makeChore(), 201)
      return jsonBody(undefined, 204)
    })
    vi.stubGlobal('fetch', fetchMock)
    withRoutes(cloneState())
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    // Opens in the source household with its assignee prefilled and no note.
    const assigneeTrigger = await screen.findByRole('button', { name: 'Assignees' })
    expect(within(assigneeTrigger).getByText('Jo Ng')).toBeInTheDocument()
    expect(screen.queryByText(/were not added/)).not.toBeInTheDocument()

    // Switch to Beach House: the source's assignee and tag don't belong there.
    await user.click(screen.getByRole('combobox', { name: 'Household' }))
    await user.click(await screen.findByRole('option', { name: 'Beach House' }))

    // The dropped-assignee/tag note appears once members/tags reload.
    expect(await screen.findByText(/1 assignee was not added/)).toBeInTheDocument()
    expect(screen.getByText(/1 tag was not added/)).toBeInTheDocument()
    // The picker now offers Beach House's member, not the source's.
    await user.click(screen.getByRole('button', { name: 'Assignees' }))
    expect(await screen.findByRole('option', { name: 'Mia Fox' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Jo Ng' })).not.toBeInTheDocument()
    await user.keyboard('{Escape}')

    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')!
    const body = JSON.parse(String(call[1]?.body)) as Record<string, unknown>
    // Lands in Beach House with the non-member assignee and tag dropped.
    expect(body).toMatchObject({ household_id: 2, assignee_ids: [], tag_ids: [] })
  })

  it('surfaces a create error and stays on the form', async () => {
    mockFetch([
      {
        path: /\/api\/v1\/households(\?|$)/,
        method: 'GET',
        body: page([makeHousehold({ id: 1 })]),
      },
      { path: MEMBERS, method: 'GET', body: page([]) },
      { path: TAGS, method: 'GET', body: page([]) },
      {
        path: '/api/v1/chores',
        method: 'POST',
        status: 400,
        body: { detail: 'Tags must belong to your household' },
      },
    ])
    renderWithProviders(<ChoreCreate />, { authValue: { user: me }, route: '/chores/new' })

    await userEvent.type(await screen.findByLabelText('Title'), 'Something')
    await userEvent.click(screen.getByRole('button', { name: 'Add chore' }))

    expect(await screen.findByText('Tags must belong to your household')).toBeInTheDocument()
  })

  it('offers only the households the user organises', async () => {
    // Same reason as TagCreate: the form would submit a household_id the API refuses. The
    // default lands on the lowest-id *organised* household, not the lowest-id household.
    const fetchMock = mockFetch([
      {
        path: /\/api\/v1\/households(\?|$)/,
        method: 'GET',
        body: page([
          makeHousehold({ id: 1, name: 'Flat 3B' }),
          makeHousehold({ id: 2, name: 'Beach House' }),
        ]),
      },
      { path: MEMBERS, method: 'GET', body: page([]) },
      { path: TAGS, method: 'GET', body: page([]) },
      { path: '/api/v1/chores', method: 'POST', status: 201, body: makeChore() },
    ])
    renderWithProviders(
      <Routes>
        <Route path="/chores/new" element={<ChoreCreate />} />
        <Route path="/chores" element={<div>chores-list</div>} />
      </Routes>,
      {
        authValue: {
          user: me,
          memberships: [
            { household_id: 1, role: 'deputy', owned: false },
            { household_id: 2, role: 'organiser', owned: false },
          ],
        },
        route: '/chores/new',
      },
    )
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    // Household 1 is the lowest id, so an unfiltered list would default to it; only 2
    // qualifies, and with a single option the picker does not render at all.
    await user.type(await screen.findByLabelText('Title'), 'Scrub the tub')
    expect(screen.queryByRole('combobox', { name: 'Household' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add chore' }))

    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({ household_id: 2 })
  })

  it('re-derives the start date when the household changes zone', async () => {
    // `start_date` is a calendar date the backend reads in the household's zone, so an
    // untouched one has to follow a household switch. It used to be frozen at mount from
    // whichever household happened to load first, which is a silent day out for anyone whose
    // households straddle midnight.
    const fetchMock = twoZoneMocks()
    withRoutes()
    const user = userEvent.setup({ pointerEventsCheck: 0 })

    await user.type(await screen.findByLabelText('Title'), 'Bins')
    // Household 1 (Kiritimati) is the default: lowest id.
    expect(screen.getByRole('button', { name: /Start date/ })).toHaveTextContent(
      formatDate(todayISO('Pacific/Kiritimati')),
    )

    await user.click(screen.getByRole('combobox', { name: 'Household' }))
    await user.click(await screen.findByRole('option', { name: 'West' }))

    expect(screen.getByRole('button', { name: /Start date/ })).toHaveTextContent(
      formatDate(todayISO('Pacific/Niue')),
    )
    await user.click(screen.getByRole('button', { name: 'Add chore' }))
    await screen.findByText('chores-list')
    expect(postBody(fetchMock)).toMatchObject({
      household_id: 2,
      start_date: todayISO('Pacific/Niue'),
    })
  })
})
