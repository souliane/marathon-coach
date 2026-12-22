# The watch

How the coach reads and writes the workouts on your watch, the export format and the endpoints.

"On the watch" means the planned workouts (category `WORKOUT`) in your intervals.icu calendar, from today to 200 days
ahead; intervals.icu passes them on to Garmin Connect. From there some workouts
reach the watch by themselves with a sync; others have to be sent by hand: in the Garmin Connect app, *Training & Planning → Workouts*,
choose the workout, *Send to Device* (it may be just a symbol). Notes, races and past days are never read or written. Workouts the coach
made have an external id starting with `coach-`; everything else counts as yours.

Every write goes through a preview. The preview lists one action per workout: `create`, `replace` (with the changed
fields), `delete`, `same`, and `stays` (your own workout on a day the change touches, shown and never written). The
coach matches its workouts by external id only, so your own workout on the same day is never replaced. Approving,
importing or restoring with the preview's `hash` re-reads the calendar first and refuses (409, nothing written) if it
changed since the preview. Before the first write it keeps a backup of the whole window in the database; if the
backup fails, nothing is written. Backups are kept 7 days, and each one lists what changed since the one before
(`2 added · 1 removed · 1 changed`, then lines like `Changed Wed 16 Dec: Easy run (name, description)`; the first one says how many workouts it holds).
The reason of a backup is written for the athlete ("Before you approved the plan for 22–27 Dec", "Before you restored the backup of Sun 20 Dec, 07:15", "Before you imported a file").

Export and import use one JSON format (`{"format": "coach-watch-export", "version": 1, "created", "first_day",
"last_day", "events": [...]}`; `first_day` and `last_day` are required). An import is checked strictly (1 MB, 2000 workouts, typed and length-capped fields,
unknown fields dropped), never stored, and makes the watch equal to the file: matching by external id, then id, then
day, sport and name; missing workouts are created, changed ones replaced, extra ones deleted. A restore or import
only compares the days its source covers (its `first_day` to `last_day`, from today on), so days it never saw stay as
they are. Restored workouts keep date, time, sport, name and description; other details of a workout you made yourself
(such as a structured workout built in intervals.icu) are not kept. One write runs at a time; the newest backup is
kept even when it is older than 7 days. Past workouts of a pending plan are not sent to the watch (`skipped_past` in
the preview summary; approving answers `watch_written` and `skipped_past`). A coach workout you dragged to another day
in intervals.icu still carries the old day in its external id: an import drops that id, so it comes back as your own
workout (`moved_ids_dropped` in the import preview), and no write ever sends such an id.

| Endpoint | Answer |
|---|---|
| `GET /api/watch` | `{"connected", "first_day", "last_day", "events": [{id, external_id, date, sport, name, description, source, category, start_date_local, type}], "backups": [{id, created, reason, summary, lines}]}`; without intervals.icu `{"connected": false}` |
| `GET /api/proposals?kind=weekly` | the proposals of one kind (all kinds without `kind`), newest first |
| `GET /api/coach/ask` | the 5 newest questions to the coach with their answers |
| `GET /api/proposals/{id}/preview` | `{"connected", "actions", "summary", "hash"}`: what approving does now |
| `GET /api/proposals/{id}/preview?skip=1` | the same, leaving out the workouts at those positions |
| `POST /api/proposals/{id}/approve` | optional body `{"hash", "declined": [{"index", "reason"}], "remove": [id], "answers": [text]}`: with a hash, refused (409) if the plan changed; declined workouts are not sent, `remove` names workouts of your own to delete (needs the hash), `answers` are kept for the next plan |
| `GET /api/watch/export`, `GET /api/watch/backups/{id}/export` | the export file, as a download |
| `POST /api/watch/import` | multipart `file`, `apply` (false/true), `hash`: preview, or apply after a backup |
| `POST /api/watch/backups/{id}/restore` | `{"apply", "hash"}`: preview, or apply after a backup |

An action is `{op, date, sport, name, id, changed, before, after, payload}` (`before`/`after` show date, sport, name,
description, external_id and source; `payload` is what create or replace sends). `summary` counts each op (a plan preview also has `skipped_past`). Applying
answers `{"applied": true, "created", "replaced", "deleted", "backup_id"}`.
