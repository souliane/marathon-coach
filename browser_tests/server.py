"""The real app with invented data, for trying things out and for the browser tests: a watch calendar in memory instead of
intervals.icu, and a coach with ready answers instead of Claude. Nothing leaves the machine.

    COACH_DB=data/trial.db uvicorn browser_tests.server:app

It starts only on a database of its own: a new file, or one that it filled itself.
"""
import gc
import json
import os
import threading
import time
from datetime import date, timedelta

if not os.environ.get("COACH_DB"):
    raise SystemExit("Set COACH_DB to a new file: this server fills it with invented data.")
os.environ.update(COACH_DEV="1", COACH_NO_SCHEDULER="1")
for name in ("COACH_PASSWORD", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(name, None)

from app import coach, db, live, main  # noqa: E402  (they read the environment above)

MADE_UP = "made-up"
THINKING = float(os.environ.get("COACH_THINKS", "1.5"))  # seconds the ready answers take, so that a page can be seen waiting


def day(n):
    return (date.today() + timedelta(days=n)).isoformat()


class Watch:
    """A watch calendar held in memory, answering like the intervals.icu client (app/intervals.py)."""

    def __init__(self):
        self.calendar, self.next_id = {}, 100

    def activities(self, oldest, newest):
        return [{"id": f"a{ago}", "start_date_local": day(-ago) + "T07:00:00", "type": "Run", "distance": km * 1000,
                 "moving_time": km * 360, "average_heartrate": 140, "name": name}
                for ago, km, name in ((2, 14, "Long run"), (4, 8, "Easy run"), (6, 10, "Tempo run"))]

    def wellness(self, oldest, newest):
        return [{"id": day(0), "hrv": 62, "restingHR": 48, "sleepSecs": 27000}]

    def events(self, oldest, newest):
        return [dict(e) for e in self.calendar.values() if oldest <= e["start_date_local"][:10] <= newest]

    def push_events(self, events):
        for event in events:
            same = next((id for id, e in self.calendar.items() if event.get("external_id") and e["external_id"] == event["external_id"]), None)
            if same is None:
                same = self.next_id = self.next_id + 1
            self.calendar[same] = {"external_id": None} | self.calendar.get(same, {}) | event | {"id": same}
        return [{"id": id} for id in self.calendar]

    def update_event(self, event_id, event):
        self.calendar[event_id].update(event)

    def delete_events(self, external_ids=(), ids=()):
        for id, event in list(self.calendar.items()):
            if id in ids or event["external_id"] and event["external_id"] in external_ids:
                del self.calendar[id]


def step(minutes, zone=2, label="Easy"):
    return {"blocks": [{"repeat": 1, "steps": [{"label": label, "minutes": minutes, "zone": zone}]}]}


def answer(said):
    return f"```json\n{json.dumps(said)}\n```"


def week():
    runs = [(1, "Easy run", "Run", 6.5, 40), (3, "Tempo run", "Run", 9, 55), (5, "Long run", "Run", 20, 120), (6, "Strength", "WeightTraining", 0, 40)]
    workouts = [{"date": day(n), "name": name, "sport": sport, "est_km": km, "start": "07:30", "notes": "Keep it relaxed.", **step(minutes)} for n, name, sport, km, minutes in runs]
    return answer({"summary": "A steady build week.", "rationale": "Base phase.", "workouts": workouts,
                   "questions": ["How did the hill repeats feel?", "Can you run on Friday morning?"]})


def coach_with_ready_answers(settings):
    def reply(system, user):
        time.sleep(THINKING)
        asked = user if isinstance(user, str) else json.dumps(user)
        if system[0]["text"] == coach.FACT_READER:
            return f"{coach.FACTS_HEADER}\nEasy runs stay below 140 beats."
        if "Quick readiness check" in asked:
            easier = {"date": day(0), "name": "Easy shake-out", "sport": "Run", "est_km": 5, "notes": "Easy.", **step(30)}
            return answer({"verdict": "soften", "message": "Your legs need a day. Go easier today.", "rationale": "Sleep", "workouts": [easier]})
        return "Keep the long run easy and eat well." if "The athlete asks" in asked else week()

    return reply


watch = Watch()
main.intervals_factory = lambda settings: watch
main.gcal_factory = lambda settings: None
main.llm_factory = coach_with_ready_answers
app = main.app


@app.get("/test/streams")
def streams_open():
    return sum(getattr(o, "ag_code", None) is live.news.__code__ and o.ag_frame is not None for o in gc.get_objects())


@app.get("/test/monday-morning")
def the_schedule_makes_a_plan():
    threading.Thread(target=main.job_weekly, daemon=True).start()


@app.get("/test/empty-watch")
def nothing_on_the_watch():
    watch.calendar.clear()


# Before the app's own last route, which answers every other address with a page file.
app.router.routes[:0] = [app.router.routes.pop() for _ in range(3)]

if db.get_settings()["intervals_api_key"] != MADE_UP:
    tables = [row["name"] for row in db.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
    if any(db.rows(f"SELECT 1 FROM {table} LIMIT 1") for table in tables):
        raise SystemExit(f"{db.DB_PATH} holds data that is not from this server. Set COACH_DB to a new file.")
    db.save_settings({"intervals_api_key": MADE_UP, "anthropic_api_key": "made-up", "half_goal": "1:45", "weekly_km": "40"})
    main.do_sync(db.get_settings())
