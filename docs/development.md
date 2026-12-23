# Working on the code

The tests need no network and no keys. `./run.sh` creates the virtual environment the first time it runs:

```
. .venv/bin/activate && pip install -r requirements-dev.txt && python -m pytest
```

### Browser tests

`browser_tests/` opens real pages in a browser, against the real app with invented data (`browser_tests/server.py`):

```
playwright install chromium-headless-shell      # once
python -m pytest browser_tests
```

To look at that app yourself: `COACH_DB=data/trial.db uvicorn browser_tests.server:app`, then open http://localhost:8000.
It refuses a database that holds anything else. `.factory/setup` does all of this in one go, on the port in `FACTORY_PORT`, and
`.factory/teardown` stops it.

### Tests with the services outside

intervals.icu, Google and Claude are stood in for at the network (`tests/support.py`), so the app's own clients build every request.
Any other connection from the test process fails the test. The clock stands still on a Monday evening.

What the app sends, and what it makes of the answer, is written in the tests as whole
[inline snapshots](https://15r10nk.github.io/inline-snapshot/). For a new test, write `== snapshot()` and let it be filled in.
When a request changes on purpose, read the difference, then accept it:

```
python -m pytest --inline-snapshot=create       # fills in the empty ones
python -m pytest --inline-snapshot=fix          # accepts the changed ones
```

`tests/test_services.py` has every request to every service. The packages are pinned in `requirements.txt` for the app and in
`requirements-dev.txt` for the tests, both written by `uv pip compile` from the `.in` files beside them.

## Commit messages

They follow [Conventional Commits](https://www.conventionalcommits.org), such as `fix: keep the chosen run`, and so does the title of a
pull request, since a squash can make it the commit. Write a revert as `revert: …`. The pull request checks its title and all its
commits but merges (`.pre-commit-config.yaml` and `.github/workflows/ci.yml`). To check each message as you commit, once per clone:

```
uv tool install prek
prek install --allow-missing-config             # one hook for all worktrees, also those on a branch without the configuration
```

## Code layout

- `app/main.py`: the FastAPI app, its endpoints, sign-in and the schedule.
- `app/coach.py`: the coach's rules, the data it is given, the Claude call, and the weekly plan and daily check.
- `app/jobs.py`: coach runs in the background.
- `app/live.py`: the stream that tells open pages that something changed. Every write through `app/db.py` counts, so new code has nothing to announce. A tab that shows something new needs that address in `READS` in `static/app.js`, and a `GET` must not write each time: every look would be news.
- `app/watch.py`: previews, backups, export and import of the watch calendar.
- `app/intervals.py`, `app/gcal.py`: the intervals.icu and Google Calendar clients.
- `app/errors.py`: the plain words for every failure the athlete sees.
- `app/clock.py`: how times and dates are read and written.
- `app/db.py`: the SQLite storage in `data/coach.db`: settings, library facts (`documents`), cached activities and wellness, plans (`proposals`), feedback, answers, calendar events, questions to the coach (`chat`) and watch backups.
- `static/`: the single-page app, its service worker and the vendored ac-ui kit.
- `browser_tests/`: the tests in a real browser, and the app with invented data they use.
- `tests/`: the tests, `test_services.py` for what goes to the services and `test_app.py` for the rest. `.github/workflows/ci.yml` runs them on every pull request and on `main`.

## Page styles

The pages use the shared ac-ui kit, copied into `static/ac-ui/` (never edit those copies): refresh them with
`ac-ui/scripts/cli.py vendor static/ac-ui` from [souliane/skills](https://github.com/souliane/skills), check them with
`ac-ui/scripts/cli.py check static/ac-ui`.
The accent colour lives in `static/brand.css`.
