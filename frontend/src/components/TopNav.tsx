/**
 * Top navigation bar — the app's primary chrome.
 *
 * Left: brand (links to the Overview, the central check page). Center: the
 * work pages (Library, Rename, Duplicates).
 * Right: running Tasks, system Settings, theme/language toggles and the user
 * menu. Replaces the former left Sidebar + StatusBar.
 *
 * Below `md` the bar keeps the same parts but wraps into two rows: brand and
 * the right-hand chips on top, the main navigation full-width underneath
 * (scrolling horizontally if it does not fit).
 */
import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { IconChevron, IconGear, IconLogout, IconSyncPending } from './icons'
import { Tooltip } from './ui'
import type { StashStatusData } from '../pages/StashStatus'

const ACTIVE_TASK = new Set(['queued', 'running'])

const MAIN = [
  { to: '/', key: 'nav_overview' },
  { to: '/library', key: 'nav_library' },
  { to: '/rename', key: 'nav_rename' },
  { to: '/duplicates', key: 'nav_duplicates' },
]

export default function TopNav({
  username,
  onLogout,
}: {
  username: string
  onLogout: () => void
}) {
  const { t, lang, setLang } = useI18n()
  const navigate = useNavigate()
  const [menuOpen, setMenuOpen] = useState(false)
  const { pathname } = useLocation()

  // Narrow screens: the nav may overflow horizontally. Keep the active entry
  // in view and fade the edge(s) that hide further entries.
  const navRef = useRef<HTMLElement>(null)
  const [navFade, setNavFade] = useState({ left: false, right: false })
  const updateNavFade = () => {
    const el = navRef.current
    if (!el) return
    setNavFade({
      left: el.scrollLeft > 1,
      right: el.scrollLeft + el.clientWidth < el.scrollWidth - 1,
    })
  }
  useEffect(() => {
    const el = navRef.current
    if (!el) return
    el.querySelector('[aria-current="page"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    updateNavFade()
    const ro = new ResizeObserver(updateNavFade)
    ro.observe(el)
    return () => ro.disconnect()
  }, [pathname])
  const navMask =
    navFade.left || navFade.right
      ? `linear-gradient(to right, ${navFade.left ? 'transparent, black 24px' : 'black'}, ${
          navFade.right ? 'black calc(100% - 24px), transparent' : 'black'
        })`
      : undefined

  // Surface whether a task is queued/running in the Tasks chip. Shares the
  // ['tasks'] cache with the Tasks page; polls slowly when nothing is active.
  const { data: tasks } = useQuery<{ status: string }[]>({
    queryKey: ['tasks'],
    queryFn: () => api<{ status: string }[]>('/api/tasks'),
    refetchInterval: (query) =>
      query.state.data?.some((x) => ACTIVE_TASK.has(x.status)) ? 2000 : 8000,
  })
  const taskActive = tasks?.some((x) => ACTIVE_TASK.has(x.status)) ?? false

  type EnrichSummary = { active: boolean; paused: boolean; deep_backfill?: { active: boolean } }
  const { data: enrichStatus } = useQuery<EnrichSummary>({
    queryKey: ['enrichment', 'status'],
    queryFn: () => api<EnrichSummary>('/api/enrichment/status'),
    refetchInterval: (query) =>
      query.state.data?.active || query.state.data?.deep_backfill?.active ? 5000 : 15000,
  })
  // The deep-hash backfill is idle work of the same worker; it counts as activity too.
  const enrichActive =
    ((enrichStatus?.active || enrichStatus?.deep_backfill?.active) && !enrichStatus?.paused) ?? false

  // Buffered Stash scan request: the chip only exists while one is pending.
  // Shares the ['stash', 'status'] cache with the Stash status page.
  const { data: stashStatus } = useQuery<StashStatusData>({
    queryKey: ['stash', 'status'],
    queryFn: () => api<StashStatusData>('/api/stash/status'),
    refetchInterval: (query) => (query.state.data?.pending ? 5000 : 15000),
  })
  const stashDueAt = stashStatus?.due_at
    ? new Date(stashStatus.due_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : ''
  const stashLabel = stashDueAt
    ? `${t('stash_pending_tooltip')}, ${t('stash_pending_sent_at')} ${stashDueAt}`
    : t('stash_pending_tooltip')

  const logout = async () => {
    await api('/api/logout', { method: 'POST' })
    onLogout()
  }

  return (
    <header className="z-20 mx-2 mt-2 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 rounded-2xl border border-line bg-surface-1/85 px-3 py-2 shadow-card backdrop-blur-xl md:mx-3 md:mt-3 md:h-[58px] md:flex-nowrap md:py-0">
      {/* Brand → Overview */}
      <button
        onClick={() => navigate('/')}
        className="flex items-center gap-2.5 rounded-xl px-1.5 py-1 transition hover:bg-white/5"
      >
        <span className="grid h-8 w-8 place-items-center rounded-[10px] bg-gradient-to-br from-accent to-accent-2 font-head text-xs font-bold tracking-tight text-bg shadow-glow">
          ML
        </span>
        <span className="hidden font-head text-[15px] font-semibold tracking-tight sm:block">
          MediaLibManager
        </span>
      </button>

      {/* Main functions */}
      {/* Main functions: own full-width row below md (order-3), inline from md on */}
      <nav
        ref={navRef}
        onScroll={updateNavFade}
        style={{ maskImage: navMask, WebkitMaskImage: navMask }}
        className="order-3 flex w-full min-w-0 gap-0.5 overflow-x-auto rounded-xl border border-line bg-bg/50 p-1 [scrollbar-width:none] md:order-none md:ml-1 md:w-auto [&::-webkit-scrollbar]:hidden"
      >
        {MAIN.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.to === '/'}
            className={({ isActive }) =>
              [
                'flex-1 shrink-0 whitespace-nowrap rounded-lg px-3 py-2 text-center text-[13px] font-medium transition md:flex-none md:px-3.5 md:py-1.5',
                isActive
                  ? 'bg-surface-3 text-accent shadow-sm'
                  : 'text-ink-2 hover:bg-white/5 hover:text-ink-1',
              ].join(' ')
            }
          >
            {t(item.key)}
          </NavLink>
        ))}
      </nav>

      <div className="ml-auto flex shrink-0 items-center gap-2">
        {/* Pending Stash scan request */}
        {stashStatus?.pending && (
          <Tooltip
            content={
              <>
                <div className="font-semibold text-ink-1">{t('stash_pending_tooltip')}</div>
                {stashDueAt && (
                  <div>
                    {t('stash_pending_sent_at')}{' '}
                    <span className="font-semibold tabular-nums text-warn">{stashDueAt}</span>
                  </div>
                )}
                <div className="text-ink-3">
                  {stashStatus.pending_count} {t('stash_directories')}
                </div>
              </>
            }
          >
            <NavLink
              to="/stash"
              aria-label={stashLabel}
              className={({ isActive }) =>
                [
                  'grid h-9 w-9 place-items-center rounded-xl border transition',
                  isActive
                    ? 'border-accent/50 bg-surface-3 text-warn'
                    : 'border-line bg-surface-2 text-warn hover:bg-surface-3',
                ].join(' ')
              }
            >
              <IconSyncPending />
            </NavLink>
          </Tooltip>
        )}

        {/* Running tasks */}
        <NavLink
          to="/tasks"
          className={({ isActive }) =>
            [
              'flex h-9 items-center gap-2 rounded-xl border px-3 text-[13px] font-medium transition',
              isActive
                ? 'border-accent/50 bg-surface-3 text-ink-1'
                : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3 hover:text-ink-1',
            ].join(' ')
          }
        >
          <span
            className={`h-2 w-2 rounded-full ${
              taskActive
                ? 'animate-pulse bg-accent shadow-glow'
                : enrichActive
                  ? 'animate-pulse bg-warn'
                  : 'bg-ink-3/40'
            }`}
          />
          {t('nav_tasks')}
        </NavLink>

        {/* System settings */}
        <NavLink
          to="/settings"
          aria-label={t('nav_settings')}
          title={t('nav_settings')}
          className={({ isActive }) =>
            [
              'grid h-9 w-9 place-items-center rounded-xl border transition',
              isActive
                ? 'border-accent/50 bg-surface-3 text-ink-1'
                : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3 hover:text-ink-1',
            ].join(' ')
          }
        >
          <IconGear />
        </NavLink>

        <span className="mx-0.5 h-6 w-px bg-line" />

        {/* Language */}
        <button
          onClick={() => setLang(lang === 'de' ? 'en' : 'de')}
          title={t('language_toggle')}
          aria-label={t('language_toggle')}
          className="h-9 rounded-xl border border-line bg-surface-2 px-3 text-xs font-semibold text-ink-2 transition hover:bg-surface-3 hover:text-ink-1"
        >
          {lang.toUpperCase()}
        </button>

        {/* User menu */}
        <div className="relative">
          <button
            onClick={() => setMenuOpen((v) => !v)}
            aria-expanded={menuOpen}
            aria-haspopup="menu"
            className="flex h-9 items-center gap-2 rounded-xl pl-1 pr-2 text-[13px] text-ink-2 transition hover:text-ink-1"
          >
            <span className="grid h-7 w-7 place-items-center rounded-[9px] bg-gradient-to-br from-surface-4 to-surface-3 font-head text-[13px] font-semibold text-accent">
              {username.slice(0, 1).toUpperCase() || 'U'}
            </span>
            <span className="hidden md:block">{username}</span>
            <IconChevron />
          </button>

          {menuOpen && (
            <>
              <div className="fixed inset-0 z-30" onClick={() => setMenuOpen(false)} />
              <div className="absolute right-0 z-40 mt-2 w-44 overflow-hidden rounded-xl border border-line bg-surface-2 p-1 shadow-card">
                <div className="truncate px-3 py-2 text-xs text-ink-3">
                  {username}
                </div>
                <button
                  onClick={logout}
                  className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm text-ink-2 transition hover:bg-surface-3 hover:text-danger"
                >
                  <IconLogout />
                  {t('logout')}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </header>
  )
}
