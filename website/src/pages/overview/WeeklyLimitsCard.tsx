import { Gauge } from 'lucide-react'
import { useQuery } from '@tanstack/react-query'
import { Card, CardTitle } from '../../components/ui'
import ErrorNotice from '../../components/ErrorNotice'
import { api } from '../../api/client'
import { acpBackendName } from '../../api/acpBackend'
import type { AccountLimit, AccountLimitRow } from '../../api/client/telemetry'
import { failedWithNoData } from '../../api/queryState'
import { reportForError } from '../../utils/errorReport'
import { metricColor } from '../../utils/metricColor'
import { fmtDateFields, fmtPercentFloor, fmtRelative } from '../../i18n/format'
import { i18nT } from '../../i18n/t'

/** A reading older than this says its age; a fresher one is as good as now. */
const AGE_SHOWN_AFTER_MS = 15 * 60_000

/** The share left, floored so a nearly spent week never reads as more than it has. */
function leftText(limit: AccountLimit): string {
  return i18nT('pages.overview.weeklyLimits.left', { left: fmtPercentFloor(leftOf(limit) / 100) })
}

/** Never more than a week away, so the weekday helps and the year does not. */
const RESET_FIELDS = { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' } as const

function leftOf(limit: AccountLimit): number {
  return Math.min(100, Math.max(0, 100 - limit.used_percent))
}

/** The week this reading describes is over, so its share says nothing about now. */
function isOver(limit: AccountLimit, now: number): boolean {
  return limit.resets_at !== null && limit.resets_at * 1000 <= now
}

function LimitRow({ row, now }: { row: AccountLimitRow; now: number }) {
  const vendor = acpBackendName({ id: row.vendor })
  const name = row.account ? `${vendor} · ${row.account}` : vendor
  const current = row.limits.filter(limit => !isOver(limit, now))
  const week = current.find(limit => !limit.scope)
  const left = week ? leftOf(week) : 0
  const notes = current.filter(limit => limit.scope).map(limit => `${limit.scope}: ${leftText(limit)}`)
  if (row.as_of !== null && now - row.as_of * 1000 > AGE_SHOWN_AFTER_MS) {
    notes.push(i18nT('pages.overview.planLimits.reported_at', { relative: fmtRelative(row.as_of * 1000, { now }) }))
  }
  return (
    <li className="flex flex-col gap-1">
      <div className="flex items-baseline justify-between gap-3 text-[13px]">
        <span className="min-w-0 break-words font-medium text-text">{name}</span>
        <span className={`shrink-0 text-[15px] font-semibold tabular-nums ${week ? metricColor(week.used_percent / 100) : 'text-muted'}`}>
          {week ? leftText(week) : i18nT('pages.overview.planLimits.summary_no_reading')}
        </span>
      </div>
      {week && (
        <div
          role="progressbar"
          aria-label={name}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.floor(left)}
          aria-valuetext={leftText(week)}
          className="h-1.5 overflow-hidden rounded-full bg-border"
        >
          <div className={`h-full rounded-full bg-current ${metricColor(week.used_percent / 100)}`} style={{ width: `${left}%` }} />
        </div>
      )}
      <div className="flex flex-wrap justify-between gap-x-3 text-[11px] text-muted">
        <span>{notes.join(' · ')}</span>
        {week && week.resets_at !== null && (
          <span>{i18nT('pages.overview.planLimits.resets_at', { time: fmtDateFields(week.resets_at * 1000, RESET_FIELDS) })}</span>
        )}
      </div>
    </li>
  )
}

/**
 * How much of the week each subscription login has left, one row per login so two
 * logins of one vendor stand apart. The numbers are the vendors' own. No login, no card.
 */
export function WeeklyLimitsCard() {
  const query = useQuery({
    queryKey: ['usage-limits'],
    queryFn: () => api.usageLimits(),
    // A phone picked up again shows the current week, not the one it was put down on.
    refetchOnWindowFocus: 'always',
    refetchInterval: q => (q.state.data?.refreshing ? 3_000 : 60_000),
  })
  if (failedWithNoData(query)) {
    return (
      <Card>
        <ErrorNotice message={i18nT('pages.overview.weeklyLimits.load_failed')} report={reportForError(query.error)} askAgent />
      </Card>
    )
  }
  const rows = query.data?.rows ?? []
  if (!rows.length) return null
  return (
    <Card data-testid="weekly-limits-card">
      <CardTitle><Gauge className="lucide-inline" /> {i18nT('pages.overview.weeklyLimits.title')}</CardTitle>
      <ul className="flex flex-col gap-3">
        {rows.map(row => <LimitRow key={`${row.vendor}:${row.account}`} row={row} now={query.dataUpdatedAt} />)}
      </ul>
    </Card>
  )
}
