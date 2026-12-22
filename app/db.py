"""SQLite storage: settings, knowledge-base documents, cached Garmin data, proposals, feedback, answers, watch backups."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = os.environ.get("COACH_DB", os.path.join(os.path.dirname(__file__), "..", "data", "coach.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS activities (id TEXT PRIMARY KEY, date TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wellness (date TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, created TEXT NOT NULL, status TEXT NOT NULL,
  summary TEXT, rationale TEXT, payload TEXT NOT NULL, warnings TEXT, pushed TEXT);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, rpe INTEGER, note TEXT, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answers (
  id INTEGER PRIMARY KEY, proposal_id INTEGER NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cal_events (id TEXT PRIMARY KEY, start TEXT, end TEXT, summary TEXT, all_day INTEGER, coach INTEGER);
CREATE TABLE IF NOT EXISTS chat (
  id INTEGER PRIMARY KEY, created TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch_backups (
  id INTEGER PRIMARY KEY, created TEXT NOT NULL, reason TEXT NOT NULL, first_day TEXT NOT NULL, last_day TEXT NOT NULL,
  events TEXT NOT NULL);
"""

_lock = threading.RLock()
_conn = None
revision = 0  # goes up with every write that changed something; open pages hear of it (live.py)


def now_iso(timespec="seconds"):
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def conn():
    global _conn
    with _lock:
        if _conn is None:
            # It holds API keys and health data: only the account the app runs as may read it.
            os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), mode=0o700, exist_ok=True)
            Path(DB_PATH).touch(mode=0o600)
            with suppress(PermissionError):  # a file someone else owns keeps its rights
                os.chmod(DB_PATH, 0o600)
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.executescript(SCHEMA)
        return _conn


def reset_for_tests(path):
    global _conn, DB_PATH
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None
        DB_PATH = path


def q(sql, args=()):
    global revision
    with _lock:
        cur = conn().execute(sql, args)
        conn().commit()
        revision += cur.rowcount > 0
        return cur


@contextmanager
def transaction():
    global revision
    with _lock:
        with conn() as c:
            yield c
        revision += 1


def rows(sql, args=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


# --- settings -------------------------------------------------------------
DEFAULTS = {
    "language": "English",
    "timezone": "Europe/Berlin",
    "model": "claude-opus-5-5",
    "daily_time": "06:30",
    "weekly_day": "mon",
    "weekly_time": "06:00",
    "half_name": "", "half_date": "", "half_goal": "",
    "marathon_name": "", "marathon_date": "", "marathon_goal": "",
    "weekly_km": "", "recent_results": "", "max_hr": "", "available_days": "",
    "zones": "", "injuries": "", "notes": "",
    "gcal_calendar_id": "", "gcal_service_account": "", "gcal_share_titles": "no", "training_time": "07:00",
    "intervals_athlete_id": "0", "intervals_api_key": "", "anthropic_api_key": "",
}
SECRETS = {"intervals_api_key", "anthropic_api_key", "gcal_service_account"}


def get_settings():
    s = dict(DEFAULTS)
    for r in rows("SELECT k, v FROM settings"):
        s[r["k"]] = r["v"]
    return s


def save_settings(values):
    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        q("INSERT INTO settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def j(obj):
    return json.dumps(obj, ensure_ascii=False)
