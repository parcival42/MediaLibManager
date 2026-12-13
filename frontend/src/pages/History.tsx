/**
 * History — per-file record of what the pipeline did (``file_events``).
 *
 * Reached from the overview's "happened" counts with a matching filter. Its
 * purpose is checking whether the rename rule set fits: each rename shows
 * old -> new name and the rule used, and the rule links to the rule editor.
 * Read-only; filter state lives in the URL so links and back navigation keep
 * it. Paginated server-side (a drop of thousands of files is normal).
 */
import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { Badge, Button, Card, EmptyState, Input, LoadingPane, PageHeader, Segmented, Select } from '../components/ui'
import { IconArrowLeft, IconArrowRight, IconSearch } from '../components/icons'
import type { Period } from './Overview'

interface EventItem {
  id: number
  ts: number
  file_id: number | null
  path: string
  filename: string
  directory: string
  event: string
  origin: string | null
  rule_id: number | null
  rule_name: string | null
  old_path: string | null
  old_filename: string | null
  reason: string | null
  detail: string | null
}

interface EventsPage {
  items: EventItem[]
  total: number
  rules: { id: number; name: string; count: number }[]
}

const PAGE = 50
const EVENTS = ['new', 'stripped', 'strip_failed', 'renamed', 'rename_skipped']
const REASONS: Record<string, string[]> = {
  rename_skipped: ['no_rule', 'error', 'unchanged'],
  strip_failed: ['failed', 'error'],
}
const ORIGINS = ['auto', 'rules', 'quick', 'single', 'manual']

export default function History() {
  const { t } = useI18n()
  const [params, setParams] = useSearchParams()
  const event = params.get('event') ?? 'renamed'
  const period = (params.get('period') as Period) ?? '24h'
  const reason = params.get('reason') ?? ''
  const origin = params.get('origin') ?? ''
  const ruleId = params.get('rule_id') ?? ''
  const search = params.get('q') ?? ''
  const page = Number(params.get('page') ?? '0') || 0

  // Changing any filter resets to the first page.
  const update = (changes: Record<string, string>) => {
    const next = new URLSearchParams(params)
    for (const [k, v] of Object.entries(changes)) {
      if (v) next.set(k, v)
      else next.delete(k)
    }
    if (!('page' in changes)) next.delete('page')
    setParams(next, { replace: true })
  }

  const [q, setQ] = useState(search)
  useEffect(() => {
    const id = setTimeout(() => {
      if (q !== search) update({ q })
    }, 300)
    return () => clearTimeout(id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [q])

  const { data, isLoading } = useQuery<EventsPage>({
    queryKey: ['events', event, period, reason, origin, ruleId, search, page],
    queryFn: () => {
      const qs = new URLSearchParams({ event, period, offset: String(page * PAGE), limit: String(PAGE) })
      if (reason) qs.set('reason', reason)
      if (origin) qs.set('origin', origin)
      if (ruleId) qs.set('rule_id', ruleId)
      if (search) qs.set('q', search)
      return api<EventsPage>(`/api/events?${qs}`)
    },
    placeholderData: (prev) => prev,
  })

  const total = data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / PAGE))
  const isRename = event === 'renamed' || event === 'rename_skipped'

  return (
    <div className="flex flex-col md:h-full">
      <PageHeader
        title={t('history_title')}
        subtitle={`${total.toLocaleString()} ${t('history_entries')}`}
        actions={
          <Segmented<Period>
            value={period}
            onChange={(v) => update({ period: v })}
            options={[
              { value: '24h', label: t('period_24h') },
              { value: '7d', label: t('period_7d') },
              { value: '30d', label: t('period_30d') },
            ]}
          />
        }
      />

      <div className="mb-3 flex flex-wrap items-center gap-3">
        <Segmented
          value={event}
          onChange={(v) => update({ event: v, reason: '' })}
          options={EVENTS.map((e) => ({ value: e, label: t(`event_${e}`) }))}
        />
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-3">
        {REASONS[event] && (
          <Select value={reason} onChange={(e) => update({ reason: e.target.value })} aria-label={t('history_reason')}>
            <option value="">{t('history_all_reasons')}</option>
            {REASONS[event].map((r) => (
              <option key={r} value={r}>
                {t(`reason_${r}`)}
              </option>
            ))}
          </Select>
        )}
        {isRename && (
          <Select value={ruleId} onChange={(e) => update({ rule_id: e.target.value })} aria-label={t('history_rule')}>
            <option value="">{t('history_all_rules')}</option>
            {data?.rules.map((r) => (
              <option key={r.id} value={String(r.id)}>
                {r.name} ({r.count.toLocaleString()})
              </option>
            ))}
          </Select>
        )}
        {event !== 'new' && (
          <Select value={origin} onChange={(e) => update({ origin: e.target.value })} aria-label={t('history_origin')}>
            <option value="">{t('history_all_origins')}</option>
            {ORIGINS.map((o) => (
              <option key={o} value={o}>
                {t(`origin_${o}`)}
              </option>
            ))}
          </Select>
        )}
        <div className="relative w-full sm:ml-auto sm:w-auto">
          <span className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3">
            <IconSearch />
          </span>
          <Input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder={t('search')}
            aria-label={t('search')}
            className="w-full pl-9 sm:w-64"
          />
        </div>
      </div>

      <div className="md:min-h-0 md:flex-1 md:overflow-auto">
        {isLoading ? (
          <LoadingPane />
        ) : !data || data.items.length === 0 ? (
          <EmptyState text={t('history_empty')} />
        ) : (
          <Card className="divide-y divide-line">
            {data.items.map((it) => (
              <EventRow key={it.id} item={it} />
            ))}
          </Card>
        )}
      </div>

      {total > PAGE && (
        <div className="mt-3 flex items-center justify-end gap-3 text-sm text-ink-3">
          <span className="tabular-nums">
            {page + 1} / {pages}
          </span>
          <Button
            size="sm"
            variant="subtle"
            disabled={page === 0}
            onClick={() => update({ page: String(page - 1) })}
            aria-label={t('previous')}
          >
            <IconArrowLeft />
          </Button>
          <Button
            size="sm"
            variant="subtle"
            disabled={page + 1 >= pages}
            onClick={() => update({ page: String(page + 1) })}
            aria-label={t('next')}
          >
            <IconArrowRight />
          </Button>
        </div>
      )}
    </div>
  )
}

function EventRow({ item }: { item: EventItem }) {
  const { t } = useI18n()
  const time = new Date(item.ts * 1000).toLocaleString([], {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
  const renamed = item.event === 'renamed' && item.old_filename

  return (
    // Below sm the time, the entry and its rule/origin stack instead of sitting
    // in three columns, so the file name keeps the full width.
    <div className="flex flex-col gap-1 px-4 py-2.5 text-sm sm:flex-row sm:items-start sm:gap-4">
      <span className="text-xs tabular-nums text-ink-3 sm:w-24 sm:shrink-0 sm:pt-0.5">{time}</span>
      <div className="min-w-0 flex-1">
        {renamed ? (
          <div className="break-all">
            <span className="text-ink-3 line-through decoration-ink-3/50">{item.old_filename}</span>
            <span className="mx-2 text-ink-3">→</span>
            <span className="text-ink-1">{item.filename}</span>
          </div>
        ) : (
          <div className="break-all text-ink-1">{item.filename}</div>
        )}
        <div className="mt-0.5 break-all text-xs text-ink-3">{item.directory}</div>
        {(item.reason || item.detail) && (
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs">
            {item.reason && (
              <Badge tone={item.reason === 'error' || item.reason === 'failed' ? 'danger' : 'neutral'}>
                {t(`reason_${item.reason}`)}
              </Badge>
            )}
            {item.detail && <span className="text-ink-3">{item.detail}</span>}
          </div>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs sm:shrink-0 sm:flex-col sm:items-end">
        {item.rule_id != null && (
          <Link
            to={`/rename?tab=rules&rule=${item.rule_id}`}
            className="text-accent hover:underline"
            title={t('history_open_rule')}
          >
            {item.rule_name}
          </Link>
        )}
        {item.origin && <span className="text-ink-3">{t(`origin_${item.origin}`)}</span>}
      </div>
    </div>
  )
}
