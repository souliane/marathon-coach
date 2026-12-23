# Working on this repository

- **Everything here is public.** Use invented people, plans, dates and keys only, in code, tests, screenshots, commits and pull requests.
- `.factory/setup` installs everything (Python 3.15 in `.venv`, the packages, a browser) and starts the app with invented data at
  `$SITE_URL`; its log is `.factory/run/site.log`. It starts again by itself when you change a Python file; for `static/`, load the
  page again. Run `.factory/setup` again after a change of the packages. `.factory/teardown` stops everything.
- Tests: run what your change touches, `.venv/bin/python -m pytest tests/test_services.py` or `-k words`. The pull request runs all of `tests/`,
  but not the browser tests.
- Browser tests: `.venv/bin/python -m pytest browser_tests`. They start servers of their own. Run them when you
  change `static/`, `app/live.py` or an answer a page shows, and add one for what a person newly sees or does on a page.
- A request to intervals.icu, Google or Claude is written in the tests as a whole inline snapshot ([docs/development.md](docs/development.md)).
  Read the difference before you accept one. No test and no trial run talks to the real services.
- Nothing is written to a watch or a calendar without the preview and the athlete's OK.
- Every page works at a width of 390 pixels, in light and in dark. The styles come from `static/ac-ui/`: never edit those copies.
- A changed file in `static/` needs a new number in `static/sw.js` (`coach-shell-v…`).
- Commit messages and the title of a pull request follow [Conventional Commits](https://www.conventionalcommits.org): `fix: …`, `feat: …`,
  `docs: …`, `test: …`, `ci: …`. The pull request checks them; `prek install --allow-missing-config` checks them when you commit.
- Packages: change the `.in` file, then write the `.txt` with the command at its top.
- When something changes for the athlete, `docs/using.md` says so; the code's layout is in `docs/development.md`.
