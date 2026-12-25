// Contract under test: one row per login, showing what is LEFT; a login with no
// current reading shows no share; an install with no logins shows no card.
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, cleanup } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { AccountLimitRow } from '../api/client/telemetry'

const usageLimits = vi.fn()
vi.mock('../api/client', () => ({ api: { usageLimits: () => usageLimits(), kirocrewConfig: () => new Promise(() => {}) } }))
vi.mock('../providers', () => ({
  useProvider: () => ({
    id: 'acp',
    displayName: 'Kiro',
    capabilities: { usageBilling: true },
    fetchUsage: () => new Promise(() => {}),
  }),
}))

import UsageTab from '../pages/overview/UsageTab'
import { WeeklyLimitsCard } from '../pages/overview/WeeklyLimitsCard'

const SOON = Date.now() / 1000 + 86_400
const PAST = Date.now() / 1000 - 60

function mount(rows: AccountLimitRow[], ui = <WeeklyLimitsCard />) {
  usageLimits.mockResolvedValue({ rows, refreshing: false })
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

const row = (vendor: string, account: string, limits: AccountLimitRow['limits']): AccountLimitRow =>
  ({ vendor, account, as_of: PAST, limits })

afterEach(cleanup)

describe('WeeklyLimitsCard', () => {
  it('gives two logins of one vendor a row each, with the share left', async () => {
    mount([
      row('claude', 'Personal', [
        { scope: '', used_percent: 28, resets_at: SOON },
        { scope: 'Fable', used_percent: 11, resets_at: SOON },
      ]),
      row('claude', 'Work', [{ scope: '', used_percent: 25, resets_at: SOON }]),
      row('codex', '', [{ scope: '', used_percent: 100, resets_at: SOON }]),
    ])
    const bars = await screen.findAllByRole('progressbar')
    expect(bars.map(bar => [bar.getAttribute('aria-label'), bar.getAttribute('aria-valuenow')])).toEqual([
      ['Claude Code · Personal', '72'],
      ['Claude Code · Work', '75'],
      ['OpenAI Codex', '0'],
    ])
    expect(screen.getByText('72% left')).toBeTruthy()
    expect(screen.getByText(/Fable: 89% left/)).toBeTruthy()
  })

  it('shows no share for a login never read, or whose week has reset since', async () => {
    mount([
      row('claude', 'Personal', []),
      row('codex', '', [{ scope: '', used_percent: 100, resets_at: PAST }]),
    ])
    expect(await screen.findAllByRole('listitem')).toHaveLength(2)
    expect(screen.queryByRole('progressbar')).toBeNull()
    expect(screen.queryByText(/% left/)).toBeNull()
  })

  it('shows on the Usage tab while the slow usage report is still loading', async () => {
    mount([row('codex', '', [{ scope: '', used_percent: 40, resets_at: SOON }])], <UsageTab />)
    expect(await screen.findByText('60% left')).toBeTruthy()
  })

  it('shows no card when there is no login to report', async () => {
    const { container } = mount([])
    await vi.waitFor(() => expect(usageLimits).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })
})
