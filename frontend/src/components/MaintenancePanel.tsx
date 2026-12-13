/**
 * Database maintenance. Self-contained actions, the first two serial tasks:
 *  - Cleanup: re-verify every `files` row against disk and remove rows whose
 *    file no longer exists.
 *  - Colour backfill: recompute the per-image `mean_saturation` from the stored
 *    thumbnail for images enriched before that column existed (so colour vs.
 *    black-and-white duplicates can be told apart). DB-only, no file access.
 *  - Deep-hash backfill: not a task but a setting; the enrichment worker
 *    computes missing deep-compare hashes while idle (see
 *    maintenance/deep_backfill.py).
 * Embedded on the Settings page, mirroring RenameRulesEditor's role as a
 * self-contained settings-section component.
 */
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { Button, Card, SectionTitle, Switch } from './ui'
import { useTaskPolling } from './TaskProgress'

function Stat({ value, label, warn = false }: { value: string; label: string; warn?: boolean }) {
  return (
    <div>
      <div className={`font-head text-2xl font-semibold tabular-nums ${warn ? 'text-warn' : 'text-ink-1'}`}>
        {value}
      </div>
      <div className="text-xs text-ink-3">{label}</div>
    </div>
  )
}

interface Stats {
  total: number
  marked_missing: number
  color_backfill_pending: number
}

interface DeepBackfillStats {
  enabled: boolean
  total: number
  done: number
  pending: number
  failed: number
}

interface DeepFailedFile {
  id: number
  path: string
  duration: number | null
  size: number | null
  error: string | null
  computed_at: number | null
}

interface CleanupResult {
  checked: number
  removed: number
}

interface BackfillResult {
  filled: number
  failed: number
}

interface IgnoreStats {
  pairs: number
  groups: number
}

export default function MaintenancePanel() {
  const { t } = useI18n()
  const settings = useQuery<Record<string, unknown>>({
    queryKey: ['settings'],
    queryFn: () => api('/api/settings'),
    refetchOnWindowFocus: false,
  })
  const deepBackfillEnabled = settings.data?.deep_backfill_enabled === true
  const stats = useQuery<Stats>({
    queryKey: ['maintenance-stats'],
    queryFn: () => api('/api/maintenance/stats'),
  })
  // Own endpoint, so a slow /stats count can never hide it.
  const deepStats = useQuery<DeepBackfillStats>({
    queryKey: ['maintenance-deep-backfill'],
    queryFn: () => api('/api/maintenance/deep-backfill'),
    // Keep the counter moving while the backfill runs.
    refetchInterval: (q) =>
      deepBackfillEnabled && (q.state.data?.pending ?? 1) > 0 ? 15000 : false,
  })

  // Cleanup task.
  const [cleanupTaskId, setCleanupTaskId] = useState<string | null>(null)
  const [cleanupResult, setCleanupResult] = useState<CleanupResult | null>(null)
  const cleanupMut = useMutation({
    mutationFn: () => api<{ task_id: string }>('/api/maintenance/cleanup', { method: 'POST' }),
    onSuccess: (d) => {
      setCleanupResult(null)
      setCleanupTaskId(d.task_id)
    },
  })
  const cleanupTask = useTaskPolling<CleanupResult>(cleanupTaskId, (finished) => {
    if (finished?.result) setCleanupResult(finished.result)
    stats.refetch()
    setCleanupTaskId(null)
  })
  const cleaning = cleanupMut.isPending || (cleanupTaskId !== null && !cleanupTask.isError)

  const onCleanup = () => {
    if (!window.confirm(t('maint_cleanup_confirm'))) return
    cleanupMut.mutate()
  }

  // Colour backfill task.
  const [backfillTaskId, setBackfillTaskId] = useState<string | null>(null)
  const [backfillResult, setBackfillResult] = useState<BackfillResult | null>(null)
  const backfillMut = useMutation({
    mutationFn: () => api<{ task_id: string }>('/api/maintenance/color-backfill', { method: 'POST' }),
    onSuccess: (d) => {
      setBackfillResult(null)
      setBackfillTaskId(d.task_id)
    },
  })
  const backfillTask = useTaskPolling<BackfillResult>(backfillTaskId, (finished) => {
    if (finished?.result) setBackfillResult(finished.result)
    stats.refetch()
    setBackfillTaskId(null)
  })
  const backfilling = backfillMut.isPending || (backfillTaskId !== null && !backfillTask.isError)
  const pending = stats.data?.color_backfill_pending ?? 0

  // Deep-hash backfill: idle work of the enrichment worker, switched by a
  // setting (no task -- it runs for hours and would block the queue).
  const qc = useQueryClient()
  const [deepSaved, setDeepSaved] = useState(false)
  const deepBackfillMut = useMutation({
    mutationFn: (enabled: boolean) =>
      api('/api/settings', { method: 'PUT', body: JSON.stringify({ deep_backfill_enabled: enabled }) }),
    onMutate: () => setDeepSaved(false),
    onSuccess: () => {
      setDeepSaved(true)
      settings.refetch()
      // The task page and the top bar show the backfill from this status.
      qc.invalidateQueries({ queryKey: ['enrichment', 'status'] })
      deepStats.refetch()
    },
  })
  // The "saved" confirmation fades after a few seconds.
  useEffect(() => {
    if (!deepSaved) return
    const timer = window.setTimeout(() => setDeepSaved(false), 3000)
    return () => window.clearTimeout(timer)
  }, [deepSaved])

  // Videos whose deep-hash extraction failed: loaded on demand, and can be
  // reset so the backfill tries them again.
  const [showFailed, setShowFailed] = useState(false)
  const failedList = useQuery<{ files: DeepFailedFile[] }>({
    queryKey: ['maintenance-deep-failed'],
    queryFn: () => api('/api/maintenance/deep-backfill/failed'),
    enabled: showFailed,
  })
  const retryMut = useMutation({
    mutationFn: (fileIds: number[] | null) =>
      api<{ reset: number }>('/api/maintenance/deep-backfill/retry', {
        method: 'POST',
        body: JSON.stringify({ file_ids: fileIds }),
      }),
    onSuccess: () => {
      deepStats.refetch()
      failedList.refetch()
      qc.invalidateQueries({ queryKey: ['enrichment', 'status'] })
    },
  })
  const failedCount = deepStats.data?.failed ?? 0
  useEffect(() => {
    if (failedCount === 0) setShowFailed(false)
  }, [failedCount])

  // Ignored duplicate groups ("Ignore group" action in the duplicates view).
  const ignores = useQuery<IgnoreStats>({
    queryKey: ['dedup-ignores'],
    queryFn: () => api('/api/duplicates/ignores'),
  })
  const resetIgnoresMut = useMutation({
    mutationFn: () => api('/api/duplicates/ignores/reset', { method: 'POST' }),
    onSuccess: () => ignores.refetch(),
  })
  const ignoredGroups = ignores.data?.groups ?? 0
  const onResetIgnores = () => {
    if (!window.confirm(t('maint_ignores_confirm'))) return
    resetIgnoresMut.mutate()
  }

  return (
    <Card className="max-w-2xl p-6">
      <SectionTitle title={t('settings_maintenance_title')} description={t('maint_subtitle')} className="!mb-5" />

      {stats.data && (
        <div className="mb-5 flex gap-8">
          <Stat value={stats.data.total.toLocaleString()} label={t('maint_total_files')} />
          <Stat value={stats.data.marked_missing.toLocaleString()} label={t('maint_marked_missing')} warn />
        </div>
      )}

      <Button onClick={onCleanup} disabled={cleaning} variant="danger">
        {cleaning
          ? `${t('maint_cleaning')} ${Math.round(cleanupTask.data?.progress ?? 0)}%`
          : t('maint_run_cleanup')}
      </Button>

      {cleanupResult && (
        <p className="mt-4 text-sm text-ink-2">
          {t('maint_result_checked')} {cleanupResult.checked.toLocaleString()} · {t('maint_result_removed')}{' '}
          {cleanupResult.removed.toLocaleString()}
        </p>
      )}

      <div className="mt-8 border-t border-line pt-6">
        <SectionTitle size="sm" title={t('maint_color_title')} description={t('maint_color_subtitle')} className="!mb-4" />

        <div className="flex items-center gap-4">
          <Button variant="subtle" onClick={() => backfillMut.mutate()} disabled={backfilling || pending === 0}>
            {backfilling
              ? `${t('maint_color_running')} ${Math.round(backfillTask.data?.progress ?? 0)}%`
              : t('maint_color_run')}
          </Button>
          {!backfilling && (
            <span className="text-sm text-ink-3">
              {pending > 0
                ? `${pending.toLocaleString()} ${t('maint_color_pending')}`
                : t('maint_color_none')}
            </span>
          )}
        </div>

        {backfillResult && (
          <p className="mt-4 text-sm text-ink-2">
            {t('maint_color_filled')} {backfillResult.filled.toLocaleString()}
            {backfillResult.failed > 0 ? ` · ${t('maint_color_failed')} ${backfillResult.failed.toLocaleString()}` : ''}
          </p>
        )}
      </div>

      <div className="mt-8 border-t border-line pt-6">
        <SectionTitle size="sm" title={t('maint_deep_title')} description={t('maint_deep_subtitle')} className="!mb-4" />

        <div className="flex items-center gap-4">
          <Switch
            checked={deepBackfillEnabled}
            disabled={deepBackfillMut.isPending || !settings.data}
            onChange={(v) => deepBackfillMut.mutate(v)}
            label={deepBackfillEnabled ? t('maint_deep_on') : t('maint_deep_off')}
          />
          {deepBackfillMut.isPending && <span className="text-sm text-ink-3">{t('maint_deep_saving')}</span>}
          {deepSaved && <span className="text-sm text-ok">{t('settings_saved')}</span>}
          {deepBackfillMut.isError && (
            <span className="text-sm text-danger">{(deepBackfillMut.error as Error).message}</span>
          )}
        </div>
        <p className="mt-3 text-sm text-ink-3">
          {deepStats.data ? (
            <>
              {deepStats.data.pending > 0
                ? `${deepStats.data.pending.toLocaleString()} ${t('maint_deep_pending')}`
                : t('maint_deep_none')}
              {deepStats.data.failed > 0 && (
                <span className="text-warn">
                  {' '}· {deepStats.data.failed.toLocaleString()} {t('maint_deep_failed')}
                </span>
              )}
            </>
          ) : deepStats.isError ? (
            <span className="text-danger">
              {t('maint_deep_count_error')}: {(deepStats.error as Error).message}
            </span>
          ) : (
            t('maint_deep_counting')
          )}
        </p>

        {failedCount > 0 && (
          <div className="mt-3">
            <div className="flex flex-wrap items-center gap-3">
              <Button size="sm" variant="ghost" onClick={() => setShowFailed((v) => !v)}>
                {showFailed ? t('maint_deep_failed_hide') : t('maint_deep_failed_show')}
              </Button>
              <Button
                size="sm"
                variant="subtle"
                onClick={() => retryMut.mutate(null)}
                disabled={retryMut.isPending}
              >
                {t('maint_deep_retry_all')}
              </Button>
              {retryMut.isError && (
                <span className="text-sm text-danger">{(retryMut.error as Error).message}</span>
              )}
            </div>
            {!deepBackfillEnabled && (
              <p className="mt-2 text-xs text-ink-3">{t('maint_deep_retry_needs_backfill')}</p>
            )}
            {showFailed && (
              <div className="mt-3 max-h-96 space-y-2 overflow-auto pr-1">
                {failedList.isLoading && <p className="text-sm text-ink-3">{t('maint_deep_counting')}</p>}
                {failedList.isError && (
                  <p className="text-sm text-danger">{(failedList.error as Error).message}</p>
                )}
                {failedList.data?.files.map((f) => (
                  <div key={f.id} className="rounded-lg border border-line bg-surface-2 p-2.5">
                    <div className="flex items-start gap-3">
                      <div className="min-w-0 flex-1 break-all font-mono text-[11px] text-ink-2">{f.path}</div>
                      <Button
                        size="sm"
                        variant="link"
                        onClick={() => retryMut.mutate([f.id])}
                        disabled={retryMut.isPending}
                      >
                        {t('maint_deep_retry_one')}
                      </Button>
                    </div>
                    <div className="mt-1 break-all text-xs text-danger">
                      {f.error ?? t('maint_deep_no_error')}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="mt-8 border-t border-line pt-6">
        <SectionTitle size="sm" title={t('maint_ignores_title')} description={t('maint_ignores_subtitle')} className="!mb-4" />

        <div className="mb-5">
          <Stat value={ignoredGroups.toLocaleString()} label={t('maint_ignores_count')} />
        </div>

        <Button
          onClick={onResetIgnores}
          disabled={resetIgnoresMut.isPending || ignoredGroups === 0}
          variant="danger"
        >
          {t('maint_ignores_reset')}
        </Button>
      </div>
    </Card>
  )
}
