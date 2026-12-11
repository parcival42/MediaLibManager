# Overview, file history and page restructure — design

## Intent

The UI was built around manually triggered tools (pick a directory, preview,
apply). Since the auto chain (scan -> enrichment -> strip -> rename -> dedup)
exists, the app mostly runs on its own. The actual workflow is:

1. Drop files into the media volume.
2. Check in the app that everything ran correctly -- above all that metadata
   was stripped and which renames happened. The purpose of that check is to
   verify that the rename **rule set** fits; wrong results are fixed by
   adjusting rules and re-applying, not by correcting single files.
3. Later, sort out duplicates.

The overview page is nearly empty today (file count plus tiles repeating the
navigation), there is no record of what renames did, and the pages do not
reflect this workflow. This change makes the overview the central check page,
adds a per-file history and re-cuts pages and settings to the workflow.

## Goals

- Overview answers: what is running now, what is pending, what happened.
- "What happened" shows **counts only** for a selectable period (24 h / 7 d /
  30 d, default 24 h); thousands of files dropped at once must not flood it.
- Each count opens one shared, searchable, paginated history view with a
  matching filter.
- Rename history shows old and new name, rule and origin, filterable by rule,
  with a link to the rule editor.
- Files not renamed are visible with their reason.
- Rename rules move from Settings onto the Rename page.
- One Settings section "Automation" shows the chain in pipeline order.
- Statistics page is dropped; its lifetime totals move into the overview.

## Non-goals

- Duplicates page: unchanged (the dedup rework is planned separately; no
  optimisation here).
- Undo of renames, correcting single files from the history view.
- Visual restyling (colours, typography, components) beyond what the new
  layout needs.

## Anti-goals

- An overview that lists files. It shows numbers; lists live behind a click.
- History that disappears when files are deleted or renamed again.

## Approaches (storage of the history)

- **A -- one generic event table `file_events` (chosen).** Every step writes
  one row per file. Overview counts with one GROUP BY query, the history view
  is one endpoint with filter/search/pagination. Matches "one interaction
  pattern for every tile". Strip writes both `metadata_history` and
  `file_events` (accepted small duplication).
- B -- one table per area (`rename_history`, `scan_history`, next to
  `metadata_history`). Typed columns, no duplication, but overview and history
  view query a different table per tile, and each new step needs its own
  table and endpoint. Rejected.
- C -- attach file lists to task rows as JSON. Not searchable or pageable at
  thousands of rows, and the inventory scan is not only a task. Rejected.

## Data

### Table `file_events`

| column | meaning |
|---|---|
| `id` | INTEGER PK |
| `ts` | REAL, unix time |
| `file_id` | INTEGER, **no FK** (history survives deletion) |
| `path` | path at the time of the event (after a rename: the new path) |
| `event` | see below |
| `origin` | `auto`, `rules` (manual rule apply), `quick` (quick rename), `single` (rename from the file detail), NULL where not applicable |
| `rule_id`, `rule_name` | rule used (name snapshot, survives rule edits/deletion) |
| `old_path` | path before a rename |
| `reason` | for `rename_skipped` / `strip_failed` |
| `detail` | free text (e.g. error message, "suffix added") |

Indexes: `(event, ts)`, `(ts)`, `(rule_id)`.

### Events

| event | written by | notes |
|---|---|---|
| `new` | inventory scan, when a new `files` row is inserted | not for moved/reappeared files |
| `stripped` | strip, status ok | |
| `strip_failed` | strip, status failed/error | `reason` = status, `detail` = errormsg |
| `renamed` | `rename.engine.apply_batch` / `rename_one`, single rename endpoint | `detail` marks when a collision suffix was added (final name != rule target) |
| `rename_skipped` | same places | `reason`: `no_rule`, `unchanged` (name already matches rule), `error` |

Events are written in the same transaction as the change they describe where
one exists (scan insert, strip history row, DB path update).

### Retention

New setting `file_event_retention_days`, default 90, next to the task
history retention in the Library settings section. Pruned in the same place
task history is pruned (`tasks.runner._prune_history`). Lifetime totals are
unaffected: they come from `metadata_history` and `delete_history`, which are
not pruned.

## Backend API

- `GET /api/overview?period=24h|7d|30d` -- one call returning:
  - library totals (files, size, per type) and lifetime totals (stripped,
    strip failed, deleted files, freed bytes) -- what `/api/stats` returns
    today;
  - pending counts: enrichment backlog, enrichment errors (current state),
    `rename_pending`, strip candidates, `dedup_pending`;
  - event counts in the period: `new`, `stripped`, `strip_failed`, `renamed`,
    `rename_skipped` split by reason.
- `GET /api/events?event=&reason=&rule_id=&origin=&q=&period=&offset=&limit=`
  -- paginated, newest first, `q` searches `path` and `old_path`; returns
  `{items, total}`.
- `/api/stats` can be removed once the overview uses `/api/overview`.
- `GET /api/metadata/history` is no longer used by the UI (strip history is
  shown via `/api/events`); remove with the Metadata page's history section.

## Frontend

### Navigation

```
[ML] -> Overview  |  Library · Rename · Duplicates  |  Tasks-chip · Settings
```

- Metadata and Statistics leave the main navigation.
- `/statistics` redirects to `/`.
- `/metadata` stays as a route (candidate list + manual strip, needed when
  auto strip is off), reached from the overview's pending strip count. Its
  history section is removed.
- Tasks page unchanged, reached via the existing chip and from the overview.

### Overview

```
Overview                                     Period: [24 h | 7 d | 30 d]
  1.2 M files · 4.1 TB · video 40 k · image 1.1 M · other 3 k
  lifetime: 18 k stripped · 2.3 k deleted · 310 GB freed
+ Running ------------------------------------------------------------+
| Enrichment 312 / 1,200 · Task: Rename (auto) 40 %          -> Tasks |
+---------------------------------------------------------------------+
+ Pending -----------+  + Happened ---------------------------------+
| Enrichment   888   |  | New                1,243 ->                |
| Errors         4 ->|  | Metadata stripped    980 ->                |
| Rename       120   |  | Strip failed           2 ->                |
| Strip         35 ->|  | Renamed            1,180 ->                |
| Dup check    200   |  | Not renamed           63 -> (no rule 51)   |
+--------------------+  +--------------------------------------------+
```

- "Happened" tiles open `/history` with the matching filter and the period.
- Pending "Errors" opens the Library filtered to `enrich_status = error`
  (current state, not an event).
- Pending "Strip" opens `/metadata`.
- "Running" reuses the enrichment status and task queries already used by
  the top nav; one compact line, link to `/tasks`.

### History page (`/history`)

- Filters: event (and reason), rule, origin, period; search field.
- Server-side pagination.
- Columns for renames: time, old name -> new name, directory, rule, origin.
  Rule links to the Rename page's rules tab with that rule selected.
- Columns for other events: time, file, directory, reason/detail.
- Read-only: no actions on entries.

### Rename page

Three tabs: **Rules** (the `RenameRulesEditor`, moved out of Settings),
**Apply rules** (today's preview/apply), **Quick rename**. The Rules tab
accepts a rule id from the URL to open/highlight that rule.

### Settings

- New section **Automation**, first in the list, in pipeline order:
  1. Scan: schedule, directory watch (moved from Library)
  2. Enrichment: informational line, always on
  3. Metadata: auto strip switch
  4. Rename: auto rename switch (with today's backlog hint)
  5. Duplicates: auto detection switch
- Library section keeps media root, workers, task retention, settle time,
  scan excludes, plus the new event retention.
- Duplicates section keeps its thresholds.
- Rename and Metadata sections disappear (nothing left in them).
- Stash and Maintenance unchanged.

## Left to the builder

- Exact wiring of rule id/name into `apply_batch` (the compute callback
  currently only returns the target name).
- i18n keys (DE/EN) for all new texts.
- Layout details within the sketches.
- Whether `/api/overview` reuses `maintenance.cleanup.stats()` /
  `api.stats` internals.
