/**
 * Tasks page — the serial queue's window: one running (or queued) task at a
 * time plus the persisted history. Shows status, live progress and logs, and
 * lets the user cancel anything that has not finished.
 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import {
  Badge,
  Button,
  Card,
  EmptyState,
  LoadingPane,
  PageHeader,
  ProgressBar,
  SectionTitle,
  type Tone,
} from '../components/ui'
import { IconChevron } from '../components/icons'
import { formatDuration } from '../utils'

interface Task {
  id: string
  type: string
  status: string
  progress: number
  params?: Record<string, unknown>
  result?: Record<string, unknown>
  log?: string
  created_at?: number
  started_at?: number
  ended_at?: number
}

interface EnrichStatus {
  total: number
  done: number
  error: number
  pending: number
  steps_total: number
  steps_done: number
  steps_pending: number
  percent: number
  paused: boolean
  active: boolean
  current_file: string | null
  frontier_stage: number | null
  phase_done: number | null
  phase_total: number | null
  eta_seconds: number | null
  deep_backfill: DeepBackfillStatus
}

/** Deep-hash backfill, idle work of the same worker (only counted while on). */
interface DeepBackfillStatus {
  enabled: boolean
  active: boolean
  total?: number | null
  done?: number | null
  pending?: number | null
  current_files?: string[]
  eta_seconds?: number | null
}

interface ErrorFile {
  id: number
  path: string
  error: string | null
}

interface DirWatchStatus {
  enabled: boolean
  interval_minutes: number
  cutoff: number | null
  last_check_at: number | null
  next_check_at: number | null
  dirs_changed_last_check: number | null
  tasks_enqueued_last_check: number | null
  batch_in_flight: boolean
  last_error: string | null
}

const ACTIVE = new Set(['queued', 'running'])

const STATUS_TONE: Record<string, Tone> = {
  queued: 'neutral',
  running: 'accent',
  done: 'accent',
  error: 'danger',
  cancelled: 'warn',
  interrupted: 'warn',
}

function fmtTime(ts?: number): string {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString()
}

function fmtElapsed(t: Task): string {
  if (!t.started_at) return '—'
  const end = t.ended_at ?? Date.now() / 1000
  return formatDuration(Math.max(0, end - t.started_at)) || '0:00'
}

function StatusPill({ status }: { status: string }) {
  const { t } = useI18n()
  return (
    <Badge tone={STATUS_TONE[status] ?? 'neutral'} dot pulse={status === 'running'}>
      {t(`task_status_${status}`)}
    </Badge>
  )
}

function TaskCard({ task }: { task: Task }) {
  const { t } = useI18n()
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)

  // Fetch the full row (incl. log) only while expanded; keep it live for an
  // active task so the log/progress refresh in place.
  const detail = useQuery<Task>({
    queryKey: ['task', task.id],
    queryFn: () => api<Task>(`/api/tasks/${task.id}`),
    enabled: open,
    refetchInterval: open && ACTIVE.has(task.status) ? 1000 : false,
  })
  const full = detail.data ?? task

  const cancel = useMutation({
    mutationFn: () => api(`/api/tasks/${task.id}/cancel`, { method: 'POST' }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
      qc.invalidateQueries({ queryKey: ['task', task.id] })
    },
  })

  const typeLabel = t(`task_type_${task.type}`)
  const cancellable = ACTIVE.has(task.status)

  return (
    <Card>
      {/* Wraps on narrow screens: the title keeps at least 12rem and the status
          pill / cancel button move to a second line instead of squeezing it. */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 py-3">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          className="flex min-w-[12rem] flex-1 items-center gap-3 rounded-lg text-left"
        >
          <IconChevron
            className={`shrink-0 text-ink-3 transition-transform ${open ? 'rotate-0' : '-rotate-90'}`}
          />
          <div className="min-w-0">
            <div className="truncate text-sm font-medium text-ink-1">
              {typeLabel === `task_type_${task.type}` ? task.type : typeLabel}
            </div>
            <div className="mt-0.5 truncate text-[11px] text-ink-3">
              {t('task_started')}: {fmtTime(task.started_at ?? task.created_at)} · {t('task_duration')}:{' '}
              {fmtElapsed(task)}
            </div>
          </div>
        </button>

        <StatusPill status={task.status} />

        {cancellable && (
          <Button
            variant="subtle"
            size="sm"
            onClick={() => cancel.mutate()}
            disabled={cancel.isPending || cancel.isSuccess}
          >
            {cancel.isSuccess ? t('task_cancelling') : t('task_cancel')}
          </Button>
        )}
      </div>

      {task.status === 'running' && (
        <div className="px-4 pb-3">
          <ProgressBar percent={task.progress} />
        </div>
      )}

      {open && (
        <div className="space-y-3 border-t border-line px-4 py-3 text-xs">
          {full.params && Object.keys(full.params).length > 0 && (
            <Detail label={t('task_params')} value={full.params} />
          )}
          {full.result && Object.keys(full.result).length > 0 && (
            <Detail label={t('task_result')} value={full.result} />
          )}
          <div>
            <div className="mb-1 font-medium text-ink-2">{t('task_log')}</div>
            <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded-lg border border-line bg-bg/60 p-3 font-mono text-[11px] leading-relaxed text-ink-2">
              {full.log?.trim() || t('task_no_log')}
            </pre>
          </div>
        </div>
      )}
    </Card>
  )
}

function EnrichmentBlock() {
  const { t } = useI18n()
  const qc = useQueryClient()
  const [errorsOpen, setErrorsOpen] = useState(false)

  // Continuous background worker (see backend/app/enrich/worker.py) — not part
  // of the task queue, so it gets its own data source and its own card.
  const { data } = useQuery<EnrichStatus>({
    queryKey: ['enrichment', 'status'],
    queryFn: () => api<EnrichStatus>('/api/enrichment/status'),
    refetchInterval: (query) =>
      query.state.data?.pending || query.state.data?.deep_backfill?.active ? 2000 : 15000,
  })

  const errors = useQuery<ErrorFile[]>({
    queryKey: ['enrichment', 'errors'],
    queryFn: () => api<ErrorFile[]>('/api/enrichment/errors'),
    enabled: errorsOpen,
  })

  const retryMut = useMutation({
    mutationFn: (fileId: number) => api(`/api/enrichment/errors/${fileId}/retry`, { method: 'POST' }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['enrichment', 'errors'] })
      qc.invalidateQueries({ queryKey: ['enrichment', 'status'] })
    },
  })

  if (!data || data.total === 0) return null

  // Count by stage-steps, not files: it matches the (stage-weighted) bar and
  // ticks down from the first phase. File-level `pending` only drops in the
  // final MD5 phase, which made the bar and the number look out of sync.
  const label = data.paused
    ? t('enrich_paused')
    : data.pending
      ? `${t('enrichment')} · ${data.steps_pending.toLocaleString()} ${t('enrich_steps_remaining')}`
      : t('enrich_done')

  const barTone = data.paused ? 'warn' : data.pending ? 'accent' : 'muted'
  const deep = data.deep_backfill

  return (
    <Card>
      <div className="flex items-center gap-3 px-4 py-3">
        <span
          className={`h-2 w-2 shrink-0 rounded-full ${
            data.paused
              ? 'bg-warn'
              : data.active
                ? 'animate-pulse bg-accent shadow-glow'
                : 'bg-accent/50'
          }`}
        />
        <div className="min-w-0 flex-1">
          <div className="text-sm font-medium text-ink-1">{label}</div>
          <ProgressBar percent={data.percent} tone={barTone} className="mt-1.5" />
          {data.active && !data.paused && data.frontier_stage !== null && (
            <div className="mt-1.5 text-[11px] text-ink-3">
              <div className="flex flex-wrap items-baseline justify-between gap-x-4">
                <span className="font-medium text-ink-2">
                  {t('enrich_phase_label')} {data.frontier_stage + 1}/3 ({t(`enrich_phase_${data.frontier_stage}`)}).{' '}
                  {t('enrich_phase_progress')}: {(data.phase_done ?? 0).toLocaleString()} / {(data.phase_total ?? 0).toLocaleString()}
                </span>
                {data.eta_seconds !== null && (
                  <span className="shrink-0 font-medium text-ink-2">
                    {t('enrich_phase_eta')}: {formatDuration(data.eta_seconds)}
                  </span>
                )}
              </div>
              {data.current_file && (
                <div className="mt-0.5 truncate font-mono">{data.current_file}</div>
              )}
            </div>
          )}
        </div>
      </div>

      {deep?.enabled && (deep.active || (deep.pending ?? 0) > 0) && (
        <div className="flex items-center gap-3 border-t border-line px-4 py-3">
          <span
            className={`h-2 w-2 shrink-0 rounded-full ${
              deep.active ? 'animate-pulse bg-accent shadow-glow' : 'bg-accent/50'
            }`}
          />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-baseline justify-between gap-x-4">
              <span className="text-sm font-medium text-ink-1">
                {deep.active ? t('deep_backfill_running') : t('deep_backfill_waiting')}
                {deep.pending != null && ` · ${deep.pending.toLocaleString()} ${t('deep_backfill_videos_left')}`}
              </span>
              {deep.active && deep.eta_seconds != null && (
                <span className="shrink-0 text-[11px] font-medium text-ink-2">
                  {t('deep_backfill_eta')}: {formatDuration(deep.eta_seconds)}
                </span>
              )}
            </div>
            <ProgressBar
              percent={deep.total ? (100 * (deep.done ?? 0)) / deep.total : 0}
              tone={deep.active ? 'accent' : 'muted'}
              className="mt-1.5"
            />
            {deep.active && (deep.current_files?.length ?? 0) > 0 && (
              <div className="mt-1.5 text-[11px] text-ink-3">
                {deep.current_files!.map((f) => (
                  <div key={f} className="truncate font-mono">{f}</div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {data.error > 0 && (
        <button
          type="button"
          onClick={() => setErrorsOpen((v) => !v)}
          aria-expanded={errorsOpen}
          className="flex w-full items-center gap-2 border-t border-line px-4 py-2 text-left text-xs font-medium text-danger transition hover:bg-surface-3"
        >
          <IconChevron
            className={`shrink-0 transition-transform ${errorsOpen ? 'rotate-0' : '-rotate-90'}`}
          />
          {t('enrich_errors_label')}: {data.error}
        </button>
      )}

      {errorsOpen && data.error > 0 && (
        <div className="max-h-72 space-y-1.5 overflow-auto border-t border-line px-4 py-3">
          {errors.data?.map((f) => (
            <div
              key={f.id}
              className="flex items-center justify-between gap-3 rounded-lg border border-line bg-bg/60 px-3 py-2 text-xs"
            >
              <div className="min-w-0 flex-1">
                <div className="truncate font-mono text-ink-2">{f.path}</div>
                <div className="mt-0.5 text-danger">{f.error || t('enrich_error_unknown')}</div>
              </div>
              <Button
                variant="subtle"
                size="sm"
                onClick={() => retryMut.mutate(f.id)}
                disabled={retryMut.isPending && retryMut.variables === f.id}
              >
                {t('enrich_retry')}
              </Button>
            </div>
          ))}
        </div>
      )}
    </Card>
  )
}

function DirWatchBlock() {
  const { t } = useI18n()

  // Directory-mtime pre-check (see backend/app/scheduler.py) -- deliberately
  // creates no task row when nothing changed, so it needs its own status
  // source instead of showing up in the queue/history below.
  const { data } = useQuery<DirWatchStatus>({
    queryKey: ['dir-watch-status'],
    queryFn: () => api<DirWatchStatus>('/api/scan/dir-watch-status'),
    refetchInterval: 15000,
  })

  if (!data?.enabled) return null

  return (
    <Card className="px-4 py-3">
      <div className="text-sm font-medium text-ink-1">{t('settings_dir_watch_title')}</div>
      <div className="mt-1.5 space-y-0.5 text-[11px] text-ink-3">
        <div>
          {t('settings_dir_watch_last_check')}:{' '}
          {data.last_check_at ? new Date(data.last_check_at * 1000).toLocaleString() : t('settings_dir_watch_never')}
        </div>
        {data.last_check_at && (
          <div>
            {t('settings_dir_watch_changed_count')}: {data.dirs_changed_last_check ?? 0}
            {' · '}
            {t('settings_dir_watch_enqueued_count')}: {data.tasks_enqueued_last_check ?? 0}
          </div>
        )}
        {data.next_check_at && (
          <div>
            {t('settings_dir_watch_next_check')}: {new Date(data.next_check_at * 1000).toLocaleString()}
          </div>
        )}
      </div>
      {data.last_error && (
        <div className="mt-1.5 text-[11px] text-danger">
          {t('settings_dir_watch_error')}: {data.last_error}
        </div>
      )}
    </Card>
  )
}

function Detail({ label, value }: { label: string; value: unknown }) {
  return (
    <div>
      <div className="mb-1 font-medium text-ink-2">{label}</div>
      <pre className="overflow-auto rounded-lg border border-line bg-bg/60 p-3 font-mono text-[11px] text-ink-2">
        {JSON.stringify(value, null, 2)}
      </pre>
    </div>
  )
}

const PAGE_SIZE = 50

export default function Tasks() {
  const { t } = useI18n()
  // "Load more" grows the one polled window instead of fetching a separate
  // older page by timestamp: new tasks shift a fixed first page, which with
  // a second cursor-based list left gaps or duplicate rows between the two.
  const [pages, setPages] = useState(1)
  const limit = PAGE_SIZE * pages
  const { data, isFetching } = useQuery<Task[]>({
    queryKey: ['tasks', limit],
    queryFn: () => api<Task[]>(`/api/tasks?limit=${limit}`),
    placeholderData: (prev) => prev,
    // Poll briskly while anything is active, then idle back to a slow refresh.
    refetchInterval: (query) =>
      query.state.data?.some((x) => ACTIVE.has(x.status)) ? 1500 : 8000,
  })
  const loadingMore = isFetching && (data?.length ?? 0) < limit && pages > 1
  const hasMore = (data?.length ?? 0) >= limit

  const running = data?.filter((x) => x.status === 'running') ?? []
  const queued = (data?.filter((x) => x.status === 'queued') ?? []).sort(
    (a, b) => (a.created_at ?? 0) - (b.created_at ?? 0),
  )
  const queue = [...running, ...queued]
  // /api/tasks is already ordered newest-first, which is what history wants.
  const history = data?.filter((x) => !ACTIVE.has(x.status)) ?? []

  const loadMore = () => setPages((p) => p + 1)

  return (
    <div className="flex flex-col md:h-full">
      <PageHeader title={t('nav_tasks')} subtitle={t('tasks_subtitle')} />

      <div className="space-y-5 md:min-h-0 md:flex-1 md:overflow-auto md:pr-1">
        <EnrichmentBlock />
        <DirWatchBlock />

        {!data ? (
          <LoadingPane />
        ) : (
          <>
            <section>
              <SectionTitle title={t('tasks_section_queue')} />
              {queue.length === 0 ? (
                <EmptyState text={t('tasks_queue_empty')} />
              ) : (
                <div className="space-y-2.5">
                  {queue.map((task) => (
                    <TaskCard key={task.id} task={task} />
                  ))}
                </div>
              )}
            </section>

            <section>
              <SectionTitle title={t('tasks_section_history')} />
              {history.length === 0 ? (
                <EmptyState text={t('tasks_none')} />
              ) : (
                <div className="space-y-2.5">
                  {history.map((task) => (
                    <TaskCard key={task.id} task={task} />
                  ))}
                  {hasMore && (
                    <Button variant="subtle" size="sm" onClick={loadMore} disabled={loadingMore}>
                      {loadingMore ? t('tasks_loading_more') : t('tasks_load_more')}
                    </Button>
                  )}
                </div>
              )}
            </section>
          </>
        )}
      </div>
    </div>
  )
}
