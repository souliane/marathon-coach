# Working on the code

The tests need no network and no keys. `./run.sh` creates the virtual environment the first time it runs:

```
. .venv/bin/activate && python -m pytest
```

## Code layout

- `app/main.py`: the FastAPI app, its endpoints, sign-in and the schedule.
- `app/coach.py`: the coach's rules, the data it is given, the Claude call, and the weekly plan and daily check.
- `app/jobs.py`: coach runs in the background.
- `app/watch.py`: previews, backups, export and import of the watch calendar.
- `app/intervals.py`, `app/gcal.py`: the intervals.icu and Google Calendar clients.
- `app/errors.py`: the plain words for every failure the athlete sees.
- `app/clock.py`: how times and dates are read and written.
- `app/db.py`: the SQLite storage in `data/coach.db`: settings, library facts (`documents`), cached activities and wellness, plans (`proposals`), feedback, answers, calendar events, questions to the coach (`chat`) and watch backups.
- `static/`: the single-page app, its service worker and the vendored ac-ui kit.
- `tests/test_app.py`: the tests. `.github/workflows/ci.yml` runs them on every pull request and on `main`.

## Page styles

The pages use the shared ac-ui kit, copied into `static/ac-ui/` (never edit those copies): refresh them with
`ac-ui/scripts/cli.py vendor static/ac-ui` from [souliane/skills](https://github.com/souliane/skills), check them with
`ac-ui/scripts/cli.py check static/ac-ui`.
The accent colour lives in `static/brand.css`.
