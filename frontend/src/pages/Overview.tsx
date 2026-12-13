/**
 * Overview — the central check page after dropping files into the library.
 *
 * Answers three questions with numbers only (never file lists): what is
 * running now, what is still pending, and what happened in the selected
 * period. Every "happened" count opens the History page with a matching
 * filter; pending counts link to where that work can be inspected.
 */
import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { formatSize } from '../utils'
import { Card, LoadingPane, PageHeader, ProgressBar, SectionTitle, Segmented } from '../components/ui'
import { IconArrowRight } from '../components/icons'

export type Period = '24h' | '7d' | '30d'

interface OverviewData {
  library: {
    total: number
    total_bytes: number
    by_type: Record<string, { count: number; bytes: number }>
  }
  lifetime: { stripped: number; deleted_files: number; freed_bytes: number }
  pending: {
    enrichment: number
    enrichment_errors: number
    rename: number
    strip: number
    dedup: number
  }
  events: Record<string, number>
  rename_skipped_by_reason: Record<string, number>
}

interface EnrichStatus {
  pending: number
  percent: number
  paused: boolean
  active: boolean
  deep_backfill?: {
    enabled: boolean
    active: boolean
    total?: number | null
    done?: number | null
    pending?: number | null
  }
}

interface Task {
  id: string
  type: string
  status: string
  progress: number
  params?: Record<string, unknown>
}

const ACTIVE_TASK = new Set(['queued', 'running'])
const TYPES = ['video', 'image', 'audio', 'other']

export default function Overview() {
  const { t } = useI18n()
  const [period, setPeriod] = useState<Period>('24h')

  const { data } = useQuery<OverviewData>({
    queryKey: ['overview', period],
    queryFn: () => api<OverviewData>(`/api/overview?period=${period}`),
    refetchInterval: 15000,
  })

  return (
    <div className="flex flex-col md:h-full">
      <PageHeader
        title={t('nav_overview')}
        subtitle={data ? <LibraryLine data={data} /> : undefined}
        actions={
          <Segmented<Period>
            value={period}
            onChange={setPeriod}
            options={[
              { value: '24h', label: t('period_24h') },
              { value: '7d', label: t('period_7d') },
              { value: '30d', label: t('period_30d') },
            ]}
          />
        }
      />

      {!data ? (
        <LoadingPane />
      ) : (
        <div className="space-y-5 md:min-h-0 md:flex-1 md:overflow-auto md:pr-1">
          <RunningCard />

          <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)]">
            <section>
              <SectionTitle title={t('ov_pending_title')} description={t('ov_pending_desc')} />
              <Card className="divide-y divide-line">
                <CountRow label={t('ov_pending_enrichment')} value={data.pending.enrichment} />
                <CountRow
                  label={t('ov_pending_enrich_errors')}
                  value={data.pending.enrichment_errors}
                  to="/library?status=error"
                  tone={data.pending.enrichment_errors ? 'danger' : undefined}
                />
                <CountRow label={t('ov_pending_strip')} value={data.pending.strip} to="/metadata" />
                <CountRow label={t('ov_pending_rename')} value={data.pending.rename} />
                <CountRow label={t('ov_pending_dedup')} value={data.pending.dedup} />
              </Card>
            </section>

            <section>
              <SectionTitle title={t('ov_happened_title')} description={t(`ov_happened_desc_${period}`)} />
              <Card className="divide-y divide-line">
                <CountRow label={t('event_new')} value={data.events.new ?? 0} to={historyLink('new', period)} />
                <CountRow
                  label={t('event_stripped')}
                  value={data.events.stripped ?? 0}
                  to={historyLink('stripped', period)}
                />
                <CountRow
                  label={t('event_strip_failed')}
                  value={data.events.strip_failed ?? 0}
                  to={historyLink('strip_failed', period)}
                  tone={data.events.strip_failed ? 'warn' : undefined}
                />
                <CountRow
                  label={t('event_renamed')}
                  value={data.events.renamed ?? 0}
                  to={historyLink('renamed', period)}
                />
                <CountRow
                  label={t('event_rename_skipped')}
                  value={(data.rename_skipped_by_reason.no_rule ?? 0) + (data.rename_skipped_by_reason.error ?? 0)}
                  to={historyLink('rename_skipped', period)}
                  tone={data.rename_skipped_by_reason.error ? 'warn' : undefined}
                  hint={<SkippedHint byReason={data.rename_skipped_by_reason} />}
                />
              </Card>
            </section>
          </div>
        </div>
      )}
    </div>
  )
}

export function historyLink(event: string, period: Period, extra: Record<string, string> = {}) {
  const params = new URLSearchParams({ event, period, ...extra })
  return `/history?${params}`
}

/** Library totals plus the lifetime totals, as one compact subtitle line. */
function LibraryLine({ data }: { data: OverviewData }) {
  const { t } = useI18n()
  const parts = TYPES.filter((ty) => data.library.by_type[ty]?.count).map(
    (ty) => `${t(`type_${ty}`)} ${data.library.by_type[ty].count.toLocaleString()}`,
  )
  return (
    <span className="flex flex-col gap-0.5">
      <span>
        <span className="font-semibold tabular-nums text-ink-1">{data.library.total.toLocaleString()}</span>{' '}
        {t('files_indexed')} · {formatSize(data.library.total_bytes)}
        {parts.length > 0 && <> · {parts.join(' · ')}</>}
      </span>
      <span className="text-xs">
        {t('ov_lifetime')}: {data.lifetime.stripped.toLocaleString()} {t('ov_lifetime_stripped')} ·{' '}
        {data.lifetime.deleted_files.toLocaleString()} {t('ov_lifetime_deleted')} ·{' '}
        {formatSize(data.lifetime.freed_bytes)} {t('ov_lifetime_freed')}
      </span>
    </span>
  )
}

/** "Not renamed" splits into reasons; "unchanged" (name already fits the
 * rule) is not a problem and is only shown as a side note. */
function SkippedHint({ byReason }: { byReason: Record<string, number> }) {
  const { t } = useI18n()
  const parts = ['no_rule', 'error', 'unchanged']
    .filter((r) => byReason[r])
    .map((r) => `${t(`reason_${r}`)} ${byReason[r].toLocaleString()}`)
  return parts.length ? <>{parts.join(' · ')}</> : null
}

function CountRow({
  label,
  value,
  to,
  tone,
  hint,
}: {
  label: ReactNode
  value: number
  to?: string
  tone?: 'warn' | 'danger'
  hint?: ReactNode
}) {
  const valueClass =
    tone === 'danger' ? 'text-danger' : tone === 'warn' ? 'text-warn' : value ? 'text-ink-1' : 'text-ink-3'
  const body = (
    <>
      <span className="min-w-0 flex-1">
        <span className="block text-sm text-ink-2">{label}</span>
        {hint && <span className="mt-0.5 block text-xs text-ink-3">{hint}</span>}
      </span>
      <span className={`font-head text-xl font-semibold tabular-nums ${valueClass}`}>{value.toLocaleString()}</span>
      <span className={`w-4 ${to ? 'text-ink-3' : ''}`}>{to && <IconArrowRight width={16} height={16} />}</span>
    </>
  )
  const cls = 'flex items-center gap-3 px-4 py-3'
  return to ? (
    <Link to={to} className={`${cls} transition hover:bg-surface-3`}>
      {body}
    </Link>
  ) : (
    <div className={cls}>{body}</div>
  )
}

/** One compact line: enrichment progress and the current task, if any. */
function RunningCard() {
  const { t } = useI18n()
  const { data: enrich } = useQuery<EnrichStatus>({
    queryKey: ['enrichment', 'status'],
    queryFn: () => api<EnrichStatus>('/api/enrichment/status'),
    refetchInterval: (query) =>
      query.state.data?.pending || query.state.data?.deep_backfill?.active ? 2000 : 15000,
  })
  // Same key and source as the top nav's task chip.
  const { data: tasks } = useQuery<Task[]>({
    queryKey: ['tasks'],
    queryFn: () => api<Task[]>('/api/tasks'),
    refetchInterval: (query) => (query.state.data?.some((x) => ACTIVE_TASK.has(x.status)) ? 2000 : 8000),
  })
  const running = tasks?.find((x) => x.status === 'running')
  const queued = tasks?.filter((x) => x.status === 'queued').length ?? 0
  const enrichBusy = !!enrich?.pending
  // Deep-hash backfill: idle work of the same worker, shown once enrichment is done.
  const deep = enrich?.deep_backfill
  const deepShown = !enrichBusy && !!deep?.enabled && (deep.active || (deep.pending ?? 0) > 0)

  return (
    <section>
      <SectionTitle title={t('ov_running_title')} />
      <Card className="flex flex-wrap items-center gap-x-6 gap-y-3 px-4 py-3">
        <div className="flex min-w-[220px] flex-1 items-center gap-3">
          <span className="shrink-0 text-sm text-ink-2">{t('enrichment')}</span>
          {enrich && enrichBusy ? (
            <>
              <ProgressBar percent={enrich.percent} tone={enrich.paused ? 'warn' : 'accent'} className="flex-1" />
              {enrich.paused && <span className="shrink-0 text-xs text-warn">{t('enrich_paused')}</span>}
            </>
          ) : deep && deepShown ? (
            <>
              <ProgressBar
                percent={deep.total ? (100 * (deep.done ?? 0)) / deep.total : 0}
                tone={deep.active ? 'accent' : 'muted'}
                className="flex-1"
              />
              <span className="shrink-0 text-xs text-ink-3">
                {t('ov_deep_backfill')}
                {deep.pending != null && ` · ${deep.pending.toLocaleString()} ${t('ov_deep_left')}`}
                {!deep.active && ` · ${t('ov_deep_waiting')}`}
              </span>
            </>
          ) : (
            <span className="text-sm text-ink-3">{t('ov_idle')}</span>
          )}
        </div>
        <div className="flex min-w-[220px] flex-1 items-center gap-3">
          <span className="shrink-0 text-sm text-ink-2">{t('nav_tasks')}</span>
          {running ? (
            <>
              <span className="truncate text-sm text-ink-1">
                {t(`task_type_${running.type}`)}
                {running.params?.auto ? ` (${t('origin_auto')})` : ''}
              </span>
              <ProgressBar percent={running.progress} className="flex-1" />
            </>
          ) : (
            <span className="text-sm text-ink-3">{t('ov_idle')}</span>
          )}
          {queued > 0 && (
            <span className="shrink-0 text-xs text-ink-3">
              +{queued} {t('ov_queued')}
            </span>
          )}
        </div>
        <Link to="/tasks" className="ml-auto flex items-center gap-1 text-xs text-ink-3 transition hover:text-ink-1">
          {t('ov_to_tasks')}
          <IconArrowRight width={14} height={14} />
        </Link>
      </Card>
    </section>
  )
}
