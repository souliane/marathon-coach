# Marathon Coach

A small web app that plans your running training with an AI coach (Claude). It reads your runs from Garmin and the training facts in your own documents, proposes a week of workouts, and sends the ones you approve to Garmin Connect, for your Garmin watch, and, if you want, to Google Calendar. It works on a phone and installs on its home screen like an app.

It is for one runner with a Garmin watch who can run a small web app: one athlete, one password, your own server or computer, your own Claude access. It plans toward one half marathon and one marathon. The coach proposes, and you decide.

You need a free [intervals.icu](https://intervals.icu) account linked to Garmin, and a paid Anthropic API key or a Claude subscription.

![Two phone screens. Left, a weekly plan waiting for approval, with a Keep box on each workout. Right, the preview of the four workouts that will go to the watch.](docs/plan-and-preview.png)

*Made-up data.*

**Before you rely on it:** this is a personal project. Fetching runs works on a live account. Sending workouts was tried once with real accounts, as far as Garmin Connect and Google Calendar; a run and a removal were not part of that ([more](#what-to-know-before-you-rely-on-it)). The coach is an AI and not a doctor: with pain, illness or an injury, ask a professional.

```
Garmin watch → Garmin Connect → intervals.icu ─┐
Google Calendar (read) ────────────────────────┼→ app + your Library → Claude coach → proposal → YOU approve
Library (plans, lab tests, books, photos) ─────┘                                         ├→ intervals.icu → Garmin Connect → Garmin watch
                                                                                          └→ Google Calendar
```

## How a week goes

1. **Library.** Add your training plan, lab results or book notes (text, PDF or a photo). The coach keeps only the training facts it reads from them, and you can check them with *Show facts*.
2. **Settings.** Enter your half marathon and marathon, your goals and your heart-rate zones.
3. **Today.** *Fetch latest runs* brings in your recent activities from Garmin, through intervals.icu.
4. **Plan.** *Get a new plan for the next 7 days*. The coach takes 1 to 3 minutes, and you can leave the page meanwhile. Read the plan and its warnings, answer the coach's questions or ask for a change in your own words, untick any workout you don't want, then *Approve & send to watch*.
5. **Send.** A preview shows what the watch will get. Check it, then *Send to watch*.

After that, a weekly plan and a daily check of today's workout run on their own, at the times set in Settings. If the daily check suggests a change or a rest day, Today offers *Use the coach's change* or *Keep my planned workout*.

[Using the coach](docs/using.md) describes each page in detail.

## Nothing reaches your watch without your OK

- The coach only proposes. A plan goes to the watch after you approve it, and only the workouts you kept.
- Before any write to your watch, the app shows a preview of what it will create, replace or delete, and what stays as it is. Google Calendar entries written when you approve get no preview.
- When you approve a plan, your own workouts (ones the coach did not make) are never replaced, and one is deleted only when you press *Remove* for it in the preview. An import or a restore can also delete workouts, after showing the same preview.
- Before every write that changes something, the app backs up the watch calendar. Backups are kept 7 days and can be restored from the Watch tab.

[The watch](docs/watch.md) has the exact rules, the export format and the endpoints.

## What is sent where and what is kept

Uploads (pasted text, .txt/.md, .pdf, photos) are read by Claude in one call that returns only training facts:
heart-rate zones and thresholds, lab values that matter for pacing, races, injuries, the planned sessions of a plan,
a book's principles in the model's own words. Only these facts are kept, in the coach language from Settings. The app never
keeps the files or their text: not in the database, not in its data folder, not in a log. Claude is told to leave out names, birth dates,
addresses, contacts, insurance and ID numbers; check the kept facts with Show facts. If the reading fails or finds no facts, nothing is kept.

When the coach runs, Claude gets:

- your activities and wellness data (HRV, resting heart rate, sleep, fitness and fatigue);
- the kept facts and your Settings profile (races, goals, max heart rate, zones, injuries and notes);
- your feedback, your answers, and the questions and change requests you type;
- your calendar's busy times, with event titles only if you allow them in Settings;
- the reasons you gave for declined workouts, today's planned workout or the plan you ask to change, and summaries of its
  earlier plans.

## What to know before you rely on it

- Fetching activities and wellness from intervals.icu works on a live account.
- Tried once with real accounts, in December 2026: a strength workout went through intervals.icu to Garmin Connect and into Google
  Calendar, a new plan moved it to another time in Google Calendar and left no duplicate in intervals.icu, and the coach planned
  around an appointment it had read in Google Calendar.
- In that trial the workout did not go from Garmin Connect to the watch by itself: it has to be sent by hand. Garmin's manual says
  how: in the Garmin Connect app, *Training & Planning → Workouts*, choose the workout, *Send to Device* (it may be just a symbol). For some people it goes by
  itself. Not confirmed yet: that a workout then shows on the watch.
- Not tried there yet: a run with its heart-rate zones, removing a workout, an import and a restore. These follow the public API
  documentation and are tested against a stand-in. Try one workout first, and check it on the watch.
- Everything is stored in `data/coach.db` (API keys and your answers to the coach included, plain text): protect the server.
- While an upload is read, files over 1 MB are spooled to `/tmp` and Claude Code runs with a temporary home under `/tmp`;
  both are deleted when the request ends. `/tmp` is in memory in the Docker setup.
- The subscription token stays in the server environment: it is never saved in the database or shown in the app. Check that your
  Claude plan's terms cover this use; an API key is the plain alternative.

## Run your own

You need Python 3.15. To look around without a password or any account, on this machine only:

```
git clone https://github.com/souliane/marathon-coach.git && cd marathon-coach
COACH_DEV=1 ./run.sh        # then open http://localhost:8000
```

Today opens with a *Get started* list: connect the watch (an intervals.icu key), connect the coach's AI, fetch your runs, get the first plan. [Setting up the connections](docs/setup.md) walks through intervals.icu, Claude and the optional Google Calendar.

With a password and the AI key in the environment:

```
COACH_PASSWORD=change-me-to-a-long-passphrase ANTHROPIC_API_KEY=sk-ant-... ./run.sh
```

The app refuses this example and anything shorter than 16 characters. The browser also asks for a user name: anything works.

`run.sh` listens on 127.0.0.1 only. For daily use, host it where it stays on, so the daily check and the weekly plan run, and behind HTTPS, because the password travels with every request. [Deploy on a server behind a Tailscale Funnel](docs/deploy.md) has one worked setup with Docker (x86-64 only): the `.env` file, the deploy script, the password lock-out and backups of `data/coach.db`. A Funnel address is public on purpose, so there the password is the only gate.

Then open it on your phone and install it: Chrome on Android offers *Install app* in its menu, Safari on iPhone *Add to Home Screen* in the share menu. It opens in its own window, like an app.

## Documents

| Document | What it covers |
| --- | --- |
| [docs/using.md](docs/using.md) | Each page and how the coach behaves |
| [docs/watch.md](docs/watch.md) | Watch previews, backups, export, import and endpoints |
| [docs/setup.md](docs/setup.md) | Connecting intervals.icu, Google Calendar and Claude |
| [docs/deploy.md](docs/deploy.md) | Running it on a server behind a Tailscale Funnel |
| [docs/development.md](docs/development.md) | Tests, the code layout and the page styles |

## Status

A personal project, changed often, with no releases. It is built for one athlete per instance and there is no plan to change that. Bug reports and small fixes are welcome; please open an issue before a larger change.

## Licence

MIT, see [LICENSE](LICENSE). The page styles include daisyUI and Tailwind CSS, see [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

Not affiliated with Garmin, intervals.icu, Google or Anthropic.
