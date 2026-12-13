import { useEffect, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { Badge, Button, Card, Checkbox, Field, Input, PageHeader, SectionTitle, Segmented, Textarea, Toggle } from '../components/ui'
import MaintenancePanel from '../components/MaintenancePanel'
import { stashFlagLabel } from './StashStatus'

type Settings = Record<string, string | number | boolean | number[] | string[] | Record<string, boolean>>
type SectionKey = 'automation' | 'library' | 'duplicates' | 'stash' | 'maintenance'

const SECTIONS: { key: SectionKey; labelKey: string }[] = [
  { key: 'automation', labelKey: 'settings_automation_title' },
  { key: 'library', labelKey: 'nav_library' },
  { key: 'duplicates', labelKey: 'nav_duplicates' },
  { key: 'stash', labelKey: 'settings_stash_title' },
  { key: 'maintenance', labelKey: 'settings_maintenance_title' },
]

// Labels for the known settings keys (mirrors backend config.DEFAULTS), grouped
// by the main-function area they configure.
const LIBRARY_FIELDS: { key: string; labelKey: string }[] = [
  { key: 'media_root', labelKey: 'settings_field_media_root' },
  { key: 'worker_count', labelKey: 'settings_field_worker_count' },
  { key: 'task_history_retention_days', labelKey: 'settings_field_task_retention' },
  { key: 'file_event_retention_days', labelKey: 'settings_field_event_retention' },
  { key: 'enrich_settle_seconds', labelKey: 'settings_field_enrich_settle' },
]

const WEEKDAYS: { idx: number; key: string }[] = [
  { idx: 0, key: 'day_mon' },
  { idx: 1, key: 'day_tue' },
  { idx: 2, key: 'day_wed' },
  { idx: 3, key: 'day_thu' },
  { idx: 4, key: 'day_fri' },
  { idx: 5, key: 'day_sat' },
  { idx: 6, key: 'day_sun' },
]

// scan_schedule_time/days are stored on the backend in UTC (the container's
// local clock), since Docker containers commonly run UTC regardless of where
// the user is. The UI converts to/from the browser's timezone so the fields
// shown here match the user's wall clock. The anchor for the weekday/DST
// arithmetic is "today" rather than a fixed historical date — anchoring to a
// fixed date (e.g. a January date) would apply *that date's* DST offset
// year-round, which is wrong for roughly half the year whenever the current
// season's DST state differs from the anchor's. Anchoring to today means the
// conversion can still drift by the DST offset for occurrences on the other
// side of the next transition — an accepted rough edge for a personal scan
// schedule, not worth a full timezone-aware recurrence engine.
function utcToLocal(timeUtc: string, daysUtc: number[]): { time: string; days: number[] } {
  const [h, m] = timeUtc.split(':').map(Number)
  const today = new Date()
  const todayUtcIdx = (today.getUTCDay() + 6) % 7 // Mon=0..Sun=6
  const days = new Set<number>()
  let hours = 0
  let minutes = 0
  for (const dayUtc of daysUtc) {
    const delta = (dayUtc - todayUtcIdx + 7) % 7
    const d = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() + delta, h, m))
    days.add((d.getDay() + 6) % 7)
    hours = d.getHours()
    minutes = d.getMinutes()
  }
  return { time: `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}`, days: [...days].sort() }
}

function localToUtc(timeLocal: string, daysLocal: number[]): { time: string; days: number[] } {
  const [h, m] = timeLocal.split(':').map(Number)
  const today = new Date()
  const todayLocalIdx = (today.getDay() + 6) % 7 // Mon=0..Sun=6
  const days = new Set<number>()
  // With no day selected, still convert the time (anchored on today) instead
  // of falling back to 00:00 and losing the configured time.
  const d0 = new Date(today.getFullYear(), today.getMonth(), today.getDate(), h, m)
  let hours = d0.getUTCHours()
  let minutes = d0.getUTCMinutes()
  for (const dayLocal of daysLocal) {
    const delta = (dayLocal - todayLocalIdx + 7) % 7
    const d = new Date(today.getFullYear(), today.getMonth(), today.getDate() + delta, h, m)
    days.add((d.getUTCDay() + 6) % 7)
    hours = d.getUTCHours()
    minutes = d.getUTCMinutes()
  }
  return { time: `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}`, days: [...days].sort() }
}

function ScheduleFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const enabled = Boolean(form.scan_schedule_enabled)
  const daysUtc = Array.isArray(form.scan_schedule_days) ? (form.scan_schedule_days as number[]) : []
  const timeUtc = String(form.scan_schedule_time ?? '03:00')
  const local = utcToLocal(timeUtc, daysUtc.length ? daysUtc : [0])
  const localDays = daysUtc.length ? local.days : []

  const setLocal = (time: string, days: number[]) => {
    const utc = localToUtc(time, days)
    setForm({ ...form, scan_schedule_time: utc.time, scan_schedule_days: utc.days })
  }

  const toggleDay = (idx: number) => {
    const next = localDays.includes(idx) ? localDays.filter((d) => d !== idx) : [...localDays, idx].sort()
    setLocal(local.time, next)
  }

  return (
    <div className="flex flex-col gap-4">
      <SectionTitle title={t('settings_schedule_title')} size="sm" className="!mb-0" />
      <Checkbox
        checked={enabled}
        onChange={(v) => setForm({ ...form, scan_schedule_enabled: v })}
        label={t('settings_schedule_enabled')}
      />
      <Field label={t('settings_schedule_time')}>
        <Input type="time" className="w-32" value={local.time} onChange={(e) => setLocal(e.target.value, localDays)} />
      </Field>
      <Field as="div" label={t('settings_schedule_days')}>
        <div className="flex flex-wrap gap-1.5">
          {WEEKDAYS.map((d) => (
            <Toggle key={d.idx} pressed={localDays.includes(d.idx)} onChange={() => toggleDay(d.idx)} className="w-11 justify-center !px-0">
              {t(d.key)}
            </Toggle>
          ))}
        </div>
      </Field>
      <Checkbox
        checked={Boolean(form.scan_schedule_cleanup_enabled)}
        onChange={(v) => setForm({ ...form, scan_schedule_cleanup_enabled: v })}
        label={t('settings_schedule_cleanup_enabled')}
      />
      <p className="text-xs text-ink-3">{t('settings_schedule_local_hint')}</p>
    </div>
  )
}

function DirWatchFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const enabled = Boolean(form.dir_watch_enabled)

  return (
    <div className="flex flex-col gap-4 border-t border-line pt-5">
      <SectionTitle title={t('settings_dir_watch_title')} size="sm" className="!mb-0" />
      <Checkbox
        checked={enabled}
        onChange={(v) => setForm({ ...form, dir_watch_enabled: v })}
        label={t('settings_dir_watch_enabled')}
      />
      <Field label={t('settings_dir_watch_interval')} hint={t('settings_dir_watch_hint')}>
        <Input
          type="number"
          min={1}
          className="w-32"
          value={(form.dir_watch_interval_minutes as number) ?? 5}
          onChange={(e) => setForm({ ...form, dir_watch_interval_minutes: e.target.value })}
        />
      </Field>
    </div>
  )
}

function ExcludeFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const patterns = Array.isArray(form.scan_exclude_patterns) ? (form.scan_exclude_patterns as string[]) : []

  return (
    <div className="flex flex-col gap-4 border-t border-line pt-5">
      <SectionTitle title={t('settings_scan_exclude_title')} size="sm" className="!mb-0" />
      <Field label={t('settings_scan_exclude_patterns')} hint={t('settings_scan_exclude_hint')}>
        <Textarea
          rows={6}
          spellCheck={false}
          // Kept unfiltered while typing (blank lines included) so the cursor
          // doesn't jump; blanks are dropped on save.
          value={patterns.join('\n')}
          onChange={(e) => setForm({ ...form, scan_exclude_patterns: e.target.value.split('\n') })}
        />
      </Field>
    </div>
  )
}

interface ScanOptionsInfo {
  ok: boolean
  error?: string
  flags?: string[]
  stash_defaults?: Record<string, boolean>
}

function StashScanOptions({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const [info, setInfo] = useState<ScanOptionsInfo | null>(null)
  const [loading, setLoading] = useState(false)
  const mode = form.stash_scan_options_mode === 'custom' ? 'custom' : 'stash'
  const custom = (form.stash_scan_options && typeof form.stash_scan_options === 'object' && !Array.isArray(form.stash_scan_options)
    ? form.stash_scan_options
    : {}) as Record<string, boolean>

  const load = async () => {
    setLoading(true)
    try {
      setInfo(
        await api<ScanOptionsInfo>('/api/settings/stash/scan-options', {
          method: 'POST',
          body: JSON.stringify({ url: String(form.stash_url ?? ''), api_key: String(form.stash_api_key ?? '') }),
        }),
      )
    } catch (e) {
      setInfo({ ok: false, error: (e as Error).message })
    } finally {
      setLoading(false)
    }
  }

  // Load once when the section opens with a URL already configured.
  useEffect(() => {
    if (form.stash_url) void load()
  }, [])

  const defaults = info?.ok ? info.stash_defaults ?? {} : {}
  const flags = info?.ok ? info.flags ?? [] : []

  const setMode = (m: 'stash' | 'custom') => {
    // Switching to custom with nothing chosen yet starts from Stash's defaults.
    const next: Settings = { ...form, stash_scan_options_mode: m }
    if (m === 'custom' && Object.keys(custom).length === 0 && flags.length) {
      next.stash_scan_options = { ...defaults }
    }
    setForm(next)
  }

  const setFlag = (flag: string, value: boolean) =>
    setForm({ ...form, stash_scan_options: { ...custom, [flag]: value } })

  return (
    <div className="flex flex-col gap-4 border-t border-line pt-5">
      <SectionTitle title={t('settings_stash_options_title')} size="sm" className="!mb-0" />
      <p className="text-xs text-ink-3">{t('settings_stash_options_hint')}</p>
      <Segmented
        value={mode}
        onChange={setMode}
        options={[
          { value: 'stash', label: t('settings_stash_options_mode_stash') },
          { value: 'custom', label: t('settings_stash_options_mode_custom') },
        ]}
      />
      <p className="text-xs text-ink-3">
        {t(mode === 'custom' ? 'settings_stash_options_custom_hint' : 'settings_stash_options_stash_hint')}
      </p>

      {info && !info.ok && <p className="text-sm text-danger">{info.error}</p>}
      {!info && <p className="text-xs text-ink-3">{t('settings_stash_options_unloaded')}</p>}

      {flags.length > 0 && (
        <div className="flex flex-col gap-2">
          {flags.map((flag) => {
            const def = Boolean(defaults[flag])
            const overridden = mode === 'custom' && flag in custom
            const value = overridden ? Boolean(custom[flag]) : def
            return (
              <div key={flag} className="flex items-center gap-2">
                <Checkbox
                  checked={value}
                  disabled={mode !== 'custom'}
                  onChange={(v) => setFlag(flag, v)}
                  label={stashFlagLabel(t, flag)}
                />
                {mode === 'custom' && (
                  <Badge>
                    {t('settings_stash_options_default')}: {t(def ? 'settings_stash_options_on' : 'settings_stash_options_off')}
                  </Badge>
                )}
              </div>
            )
          })}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <Button type="button" size="sm" variant="subtle" onClick={load} disabled={loading || !form.stash_url}>
          {t('settings_stash_options_load')}
        </Button>
        {mode === 'custom' && flags.length > 0 && (
          <Button
            type="button"
            size="sm"
            variant="subtle"
            onClick={() => setForm({ ...form, stash_scan_options: { ...defaults } })}
          >
            {t('settings_stash_options_reset')}
          </Button>
        )}
      </div>
    </div>
  )
}

function AutoStripFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const enabled = Boolean(form.metadata_auto_strip_enabled)

  return (
    <div className="flex flex-col gap-2">
      <Checkbox
        checked={enabled}
        onChange={(v) => setForm({ ...form, metadata_auto_strip_enabled: v })}
        label={t('settings_auto_strip_enabled')}
      />
      <p className="text-xs text-ink-3">{t('settings_auto_strip_hint')}</p>
    </div>
  )
}

function AutoRenameFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  return (
    <div className="flex flex-col gap-2">
      <Checkbox
        checked={Boolean(form.rename_auto_enabled)}
        onChange={(v) => setForm({ ...form, rename_auto_enabled: v })}
        label={t('settings_auto_rename_enabled')}
      />
      <p className="text-xs text-ink-3">{t('settings_auto_rename_hint')}</p>
    </div>
  )
}

function AutoDedupFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  return (
    <div className="flex flex-col gap-2">
      <Checkbox
        checked={Boolean(form.dedup_auto_detect_enabled)}
        onChange={(v) => setForm({ ...form, dedup_auto_detect_enabled: v })}
        label={t('settings_auto_dedup_enabled')}
      />
      <p className="text-xs text-ink-3">{t('settings_auto_dedup_hint')}</p>
    </div>
  )
}

/** One step of the automation chain: number, title, then its settings. */
function AutomationStep({ n, title, children }: { n: number; title: string; children: ReactNode }) {
  return (
    <div className="flex gap-4 border-t border-line pt-5 first:border-t-0 first:pt-0">
      <span className="grid h-7 w-7 shrink-0 place-items-center rounded-full border border-line bg-bg/50 text-xs font-semibold tabular-nums text-accent">
        {n}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-3">
        <h3 className="pt-1 text-sm font-semibold text-ink-1">{title}</h3>
        {children}
      </div>
    </div>
  )
}

/** The whole pipeline (scan -> enrichment -> strip -> rename -> dedup) in
 * its processing order, with the switches of each step. */
function AutomationFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  return (
    <div className="flex flex-col gap-5">
      <p className="text-sm text-ink-3">{t('settings_automation_desc')}</p>
      <AutomationStep n={1} title={t('settings_automation_scan')}>
        <ScheduleFields form={form} setForm={setForm} />
        <DirWatchFields form={form} setForm={setForm} />
      </AutomationStep>
      <AutomationStep n={2} title={t('enrichment')}>
        <p className="text-xs text-ink-3">{t('settings_automation_enrich_hint')}</p>
      </AutomationStep>
      <AutomationStep n={3} title={t('nav_metadata')}>
        <AutoStripFields form={form} setForm={setForm} />
      </AutomationStep>
      <AutomationStep n={4} title={t('nav_rename')}>
        <AutoRenameFields form={form} setForm={setForm} />
      </AutomationStep>
      <AutomationStep n={5} title={t('nav_duplicates')}>
        <AutoDedupFields form={form} setForm={setForm} />
      </AutomationStep>
    </div>
  )
}

function StashFields({ form, setForm }: { form: Settings; setForm: (f: Settings) => void }) {
  const { t } = useI18n()
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null)

  const runTest = async () => {
    setTesting(true)
    setTestResult(null)
    try {
      const r = await api<{ ok: boolean; version?: string; error?: string }>('/api/settings/stash/test', {
        method: 'POST',
        body: JSON.stringify({ url: String(form.stash_url ?? ''), api_key: String(form.stash_api_key ?? '') }),
      })
      setTestResult(
        r.ok
          ? { ok: true, text: `${t('settings_stash_test_ok')} ${r.version ?? ''}`.trim() }
          : { ok: false, text: r.error ?? t('settings_stash_test_failed') },
      )
    } catch (e) {
      setTestResult({ ok: false, text: (e as Error).message })
    } finally {
      setTesting(false)
    }
  }

  const text = (key: string, labelKey: string, props: Record<string, string> = {}, hintKey?: string) => (
    <Field label={t(labelKey)} hint={hintKey ? t(hintKey) : undefined}>
      <Input
        {...props}
        value={String(form[key] ?? '')}
        onChange={(e) => setForm({ ...form, [key]: e.target.value })}
      />
    </Field>
  )

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-2">
        <Checkbox
          checked={Boolean(form.stash_enabled)}
          onChange={(v) => setForm({ ...form, stash_enabled: v })}
          label={t('settings_stash_enabled')}
        />
        <p className="text-xs text-ink-3">{t('settings_stash_hint')}</p>
      </div>
      {text('stash_url', 'settings_stash_url', { placeholder: 'http://<stash-host>:9999' })}
      {text('stash_api_key', 'settings_stash_api_key', { type: 'password', autoComplete: 'off' })}
      {text('stash_media_path', 'settings_stash_media_path', { placeholder: '/data' }, 'settings_stash_media_path_hint')}
      <Field label={t('settings_stash_delay')} hint={t('settings_stash_delay_hint')}>
        <Input
          type="number"
          min={0}
          className="w-32"
          value={(form.stash_scan_delay_minutes as number) ?? 5}
          onChange={(e) => setForm({ ...form, stash_scan_delay_minutes: e.target.value })}
        />
      </Field>
      <div className="flex items-center gap-3">
        <Button type="button" size="sm" variant="subtle" onClick={runTest} disabled={testing || !form.stash_url}>
          {t('settings_stash_test')}
        </Button>
        {testResult && (
          <span className={`text-sm ${testResult.ok ? 'text-ok' : 'text-danger'}`}>{testResult.text}</span>
        )}
      </div>
      <StashScanOptions form={form} setForm={setForm} />
    </div>
  )
}

const DUPLICATE_FIELDS: { key: string; labelKey: string }[] = [
  { key: 'phash_threshold', labelKey: 'settings_field_phash_threshold' },
  { key: 'color_threshold', labelKey: 'settings_field_color_threshold' },
  { key: 'video_frame_threshold', labelKey: 'settings_field_video_frame_threshold' },
  { key: 'video_min_matches', labelKey: 'settings_field_video_min_matches' },
  { key: 'duration_tolerance', labelKey: 'settings_field_duration_tolerance' },
  { key: 'deep_threshold', labelKey: 'settings_field_deep_threshold' },
  { key: 'deep_length_min', labelKey: 'settings_field_deep_length_min' },
  { key: 'deep_length_tolerance', labelKey: 'settings_field_deep_length_tolerance' },
  { key: 'deep_verify_positions', labelKey: 'settings_field_deep_verify_positions' },
  { key: 'deep_verify_threshold', labelKey: 'settings_field_deep_verify_threshold' },
  { key: 'deep_verify_window', labelKey: 'settings_field_deep_verify_window' },
  { key: 'deep_min_coverage', labelKey: 'settings_field_deep_min_coverage' },
]

const ALL_FIELDS = [...LIBRARY_FIELDS, ...DUPLICATE_FIELDS]

function FieldSection({
  fields,
  form,
  setForm,
  onSave,
  busy,
  saved,
  error,
  children,
}: {
  fields: { key: string; labelKey: string }[]
  form: Settings
  setForm: (f: Settings) => void
  onSave: (e: React.FormEvent) => void
  busy: boolean
  saved: boolean
  error?: string | null
  children?: ReactNode
}) {
  const { t } = useI18n()
  return (
    <Card className="max-w-2xl p-6">
      <form onSubmit={onSave} className="flex flex-col gap-4">
        {fields.map((f) => (
          <Field key={f.key} label={t(f.labelKey)}>
            <Input
              type={f.key === 'media_root' ? 'text' : 'number'}
              // Without step="any" the browser's form validation rejects
              // fractional values (0.05, 0.3, 3.0) and blocks submit entirely.
              step={f.key === 'media_root' ? undefined : 'any'}
              value={(form[f.key] as string | number) ?? ''}
              onChange={(e) => setForm({ ...form, [f.key]: e.target.value })}
            />
          </Field>
        ))}
        {children}
        <div className="mt-2 flex flex-wrap items-center gap-3 border-t border-line pt-5">
          <Button type="submit" disabled={busy}>
            {t('save')}
          </Button>
          {saved && <span className="text-sm text-ok">{t('settings_saved')}</span>}
          {error && <span className="text-sm text-danger">{error}</span>}
        </div>
      </form>
    </Card>
  )
}

export default function SettingsPage() {
  const { t } = useI18n()
  const { data } = useQuery({ queryKey: ['settings'], queryFn: () => api<Settings>('/api/settings') })
  const [section, setSection] = useState<SectionKey>('automation')
  const [form, setForm] = useState<Settings>({})
  const [saved, setSaved] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (data) setForm(data)
  }, [data])

  const [saveError, setSaveError] = useState<string | null>(null)

  const save = async (e: React.FormEvent) => {
    e.preventDefault()
    setSaved(false)
    setSaveError(null)
    // Coerce non-string fields back to numbers before sending. An emptied
    // number field must not silently become 0 (Number('') === 0) -- e.g. a
    // deep_min_coverage of 0 would make every candidate pair a duplicate.
    const invalid: string[] = []
    const num = (key: string, labelKey: string) => {
      const raw = form[key]
      const n = raw === '' || raw === null || raw === undefined ? NaN : Number(raw)
      if (Number.isNaN(n)) invalid.push(t(labelKey))
      return n
    }
    const payload: Settings = {}
    for (const f of ALL_FIELDS) {
      payload[f.key] = f.key === 'media_root' ? String(form[f.key] ?? '') : num(f.key, f.labelKey)
    }
    payload.scan_schedule_enabled = Boolean(form.scan_schedule_enabled)
    payload.scan_schedule_time = String(form.scan_schedule_time ?? '03:00')
    payload.scan_schedule_days = Array.isArray(form.scan_schedule_days) ? form.scan_schedule_days : []
    payload.dir_watch_enabled = Boolean(form.dir_watch_enabled)
    payload.dir_watch_interval_minutes = num('dir_watch_interval_minutes', 'settings_dir_watch_interval')
    payload.scan_schedule_cleanup_enabled = Boolean(form.scan_schedule_cleanup_enabled)
    payload.metadata_auto_strip_enabled = Boolean(form.metadata_auto_strip_enabled)
    payload.rename_auto_enabled = Boolean(form.rename_auto_enabled)
    payload.dedup_auto_detect_enabled = Boolean(form.dedup_auto_detect_enabled)
    payload.stash_enabled = Boolean(form.stash_enabled)
    payload.stash_url = String(form.stash_url ?? '').trim()
    payload.stash_api_key = String(form.stash_api_key ?? '').trim()
    payload.stash_media_path = String(form.stash_media_path ?? '').trim()
    payload.stash_scan_delay_minutes = num('stash_scan_delay_minutes', 'settings_stash_delay')
    payload.stash_scan_options_mode = form.stash_scan_options_mode === 'custom' ? 'custom' : 'stash'
    payload.stash_scan_options =
      form.stash_scan_options && typeof form.stash_scan_options === 'object' && !Array.isArray(form.stash_scan_options)
        ? (form.stash_scan_options as Record<string, boolean>)
        : {}
    payload.scan_exclude_patterns = (Array.isArray(form.scan_exclude_patterns) ? (form.scan_exclude_patterns as string[]) : [])
      .map((p) => p.trim())
      .filter(Boolean)
    if (invalid.length) {
      setSaveError(`${t('settings_invalid_fields')}: ${invalid.join(', ')}`)
      return
    }
    setBusy(true)
    try {
      const updated = await api<Settings>('/api/settings', { method: 'PUT', body: JSON.stringify(payload) })
      setForm(updated)
      setSaved(true)
    } catch (err) {
      setSaveError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const selectSection = (key: SectionKey) => {
    setSaved(false)
    setSaveError(null)
    setSection(key)
  }

  return (
    <div className="flex h-full flex-col">
      <PageHeader title={t('nav_settings')} />

      <div className="flex min-h-0 flex-1 flex-col gap-6 md:flex-row">
        <nav className="flex shrink-0 gap-1 overflow-x-auto md:w-48 md:flex-col">
          {SECTIONS.map((s) => (
            <button
              key={s.key}
              type="button"
              onClick={() => selectSection(s.key)}
              aria-current={section === s.key ? 'page' : undefined}
              className={`shrink-0 whitespace-nowrap rounded-xl px-3.5 py-2.5 text-left text-[13px] font-medium transition md:w-full ${
                section === s.key
                  ? 'bg-surface-3 text-accent shadow-sm'
                  : 'text-ink-2 hover:bg-white/5 hover:text-ink-1'
              }`}
            >
              {t(s.labelKey)}
            </button>
          ))}
        </nav>

        <div className="min-h-0 flex-1 overflow-auto">
          {section === 'automation' && (
            <FieldSection fields={[]} form={form} setForm={setForm} onSave={save} busy={busy} saved={saved} error={saveError}>
              <AutomationFields form={form} setForm={setForm} />
            </FieldSection>
          )}
          {section === 'library' && (
            <FieldSection
              fields={LIBRARY_FIELDS}
              form={form}
              setForm={setForm}
              onSave={save}
              busy={busy}
              saved={saved}
              error={saveError}
            >
              <ExcludeFields form={form} setForm={setForm} />
            </FieldSection>
          )}
          {section === 'duplicates' && (
            <FieldSection
              fields={DUPLICATE_FIELDS}
              form={form}
              setForm={setForm}
              onSave={save}
              busy={busy}
              saved={saved}
              error={saveError}
            />
          )}
          {section === 'stash' && (
            <FieldSection fields={[]} form={form} setForm={setForm} onSave={save} busy={busy} saved={saved} error={saveError}>
              <StashFields form={form} setForm={setForm} />
            </FieldSection>
          )}
          {section === 'maintenance' && <MaintenancePanel />}
        </div>
      </div>
    </div>
  )
}
