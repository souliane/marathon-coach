"""The watch calendar (planned workouts in intervals.icu, which syncs them to Garmin): read, plan, back up, write.

`apply` is the only code that writes to the watch.
"""
import hashlib
import json
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

from . import db
from .clock import day_label
from .coach import today_in
from .intervals import IntegrationError

WINDOW_DAYS = 200
BACKUP_DAYS = 7
MAX_IMPORT_BYTES = 1 << 20
MAX_IMPORT_EVENTS = 2000
EXPORT_FORMAT, EXPORT_VERSION = "coach-watch-export", 1
APPLY_WAIT_SECONDS = 60
APPLY_LOCK = threading.Lock()
COACH_ID_DAY = re.compile(r"coach-(\d{4}-\d{2}-\d{2})-")

WRITTEN_FIELDS = ("category", "start_date_local", "type", "name", "description", "external_id")
COMPARED_FIELDS = {"start_date_local": "date", "type": "sport", "name": "name", "description": "description"}
SHOWN_FIELDS = ("date", "sport", "name", "description", "external_id", "source")
OPS = ("create", "replace", "delete", "same", "stays")
TEXT_LIMITS = {"type": 40, "name": 200, "description": 20_000, "external_id": 200}


class CalendarChanged(Exception):
    pass


class WatchError(IntegrationError):
    pass


class ImportRefused(ValueError):
    pass


def window():
    today = today_in(db.get_settings())
    return today.isoformat(), (today + timedelta(days=WINDOW_DAYS)).isoformat()


def in_window(events, first_day=None, last_day=None):
    first, last = window()
    first, last = max(first, first_day or first), min(last, last_day or last)
    return [e for e in events if first <= e["date"] <= last]


def normalise(raw):
    start, ext = raw.get("start_date_local") or "", raw.get("external_id") or None
    return {"id": raw.get("id"), "external_id": ext, "date": start[:10], "sport": raw.get("type") or "",
            "name": raw.get("name") or "", "description": raw.get("description") or "",
            "source": "coach" if (ext or "").startswith("coach-") else "other",
            "category": raw.get("category") or "WORKOUT", "start_date_local": start, "type": raw.get("type") or ""}


def read_calendar(iv):
    first, last = window()
    raw = iv.events(first, last)
    if not (isinstance(raw, list) and all(isinstance(e, dict) for e in raw)):
        raise WatchError("Nothing was written: could not read the watch calendar (intervals.icu sent no list of events).")
    events = [normalise(e) for e in raw if e.get("category") == "WORKOUT"]
    return sorted(in_window(events), key=lambda e: (e["date"], str(e["id"])))


def _moved_coach_id(event):
    """A coach workout dragged to another day keeps the old day in its id; an upsert with it could overwrite that day."""
    coach_day = COACH_ID_DAY.match(event.get("external_id") or "")
    return bool(coach_day) and coach_day.group(1) != (event.get("start_date_local") or "")[:10]


def _payload(event):
    payload = {k: event[k] for k in WRITTEN_FIELDS if event.get(k) is not None}
    if _moved_coach_id(payload):
        del payload["external_id"]
    return payload


def _shown(event):
    return {k: event[k] for k in SHOWN_FIELDS}


def _changed(before, after):
    return [label for field, label in COMPARED_FIELDS.items() if (before[field] or "").strip() != (after[field] or "").strip()]


def _action(op, before=None, after=None):
    head = after or before
    action = {"op": op, "date": head["date"], "sport": head["sport"], "name": head["name"],
              "id": before["id"] if before else None, "changed": _changed(before, after) if before and after else [],
              "before": _shown(before) if before else None, "after": _shown(after) if after else None}
    if op in ("create", "replace"):
        action["payload"] = _payload(after)
    return action


def _paired(op_if_changed, before, after):
    return _action(op_if_changed if _changed(before, after) else "same", before, after)


def _plan(actions):
    actions.sort(key=lambda a: (a["date"], OPS.index(a["op"]), a["sport"], a["name"], str(a["id"])))
    digest = hashlib.sha256(json.dumps(actions, sort_keys=True).encode()).hexdigest()[:16]
    return {"actions": actions, "summary": {op: sum(a["op"] == op for a in actions) for op in OPS}, "hash": digest}


def plan_sync(current, wanted, retire, remove=frozenset()):
    """`remove` may only take the athlete's own workouts that would otherwise stay on a day this sync writes a workout to."""
    by_ext = {e["external_id"]: e for e in current if e["external_id"]}
    wanted = [normalise(w) for w in wanted]
    wanted_ids = {w["external_id"] for w in wanted}
    actions = [_paired("replace", by_ext[w["external_id"]], w) if w["external_id"] in by_ext else _action("create", after=w)
               for w in wanted]
    actions += [_action("delete", before=by_ext[x]) for x in dict.fromkeys(retire) if x in by_ext and x not in wanted_ids]
    touched = {a["date"] for a in actions if a["op"] != "same"}
    written = {a["date"] for a in actions if a["op"] in ("create", "replace")}
    acted = {a["id"] for a in actions if a["id"] is not None}
    for e in current:
        if e["date"] in touched and e["id"] not in acted:
            removed = e["id"] in remove and e["date"] in written and e["source"] != "coach"
            actions.append(_action("delete" if removed else "stays", before=e))
    return _plan(actions)


def match(old, new):
    """Pairs each new event with at most one old one: by external id, else id, else (date, sport, name)."""
    pairs, old_left, new_left = [], list(old), list(new)
    for key in (lambda e: e["external_id"], lambda e: e["id"], lambda e: (e["date"], e["sport"], e["name"])):
        free = {}
        for o in old_left:
            if key(o) is not None:
                free.setdefault(key(o), []).append(o)
        unmatched = []
        for n in new_left:
            if candidates := free.get(key(n)):
                pairs.append((candidates.pop(0), n))
            else:
                unmatched.append(n)
        taken = {id(o) for o, _ in pairs}
        old_left, new_left = [o for o in old_left if id(o) not in taken], unmatched
    return pairs, old_left, new_left


def plan_restore(current, target):
    pairs, extra, missing = match(current, target)
    actions = [_paired("replace", o, n) for o, n in pairs]
    actions += [_action("create", after=n) for n in missing] + [_action("delete", before=o) for o in extra]
    return _plan(actions)


def syncer(wanted, retire, remove=frozenset()):
    def make_plan(current):
        sent = in_window([normalise(w) for w in wanted])
        plan = plan_sync(current, sent, retire, remove)
        plan["summary"]["skipped_past"] = len(wanted) - len(sent)
        return plan
    return make_plan


def restorer(target, first_day, last_day):
    """Only the days the source covers are compared, so days it never saw are left alone."""
    return lambda current: plan_restore(in_window(current, first_day, last_day), in_window(target, first_day, last_day))


def preview(iv, make_plan):
    return make_plan(read_calendar(iv))


def apply(iv, make_plan, reason, expected_hash=None):
    if not APPLY_LOCK.acquire(timeout=APPLY_WAIT_SECONDS):
        raise WatchError("Another change to the watch is still running; nothing was written. Try again in a moment.")
    try:
        return _apply(iv, make_plan, reason, expected_hash)
    finally:
        APPLY_LOCK.release()


def _apply(iv, make_plan, reason, expected_hash):
    current = read_calendar(iv)
    plan = make_plan(current)
    if expected_hash is not None and plan["hash"] != expected_hash:
        raise CalendarChanged("The watch calendar changed since the preview. Nothing was written; look at the new preview.")
    todo = {op: [a for a in plan["actions"] if a["op"] == op] for op in ("create", "replace", "delete")}
    done = {"applied": True, "created": len(todo["create"]), "replaced": len(todo["replace"]), "deleted": len(todo["delete"]),
            "backup_id": None, "skipped_past": plan["summary"].get("skipped_past", 0)}
    if not any(todo.values()):
        return done
    try:
        done["backup_id"] = backup(current, reason)
    except Exception as e:
        raise WatchError(f"Could not back up the watch calendar, so nothing was written: {e}") from e
    if todo["create"]:
        iv.push_events([a["payload"] for a in todo["create"]])
    for a in todo["replace"]:
        iv.update_event(a["id"], a["payload"])
    if todo["delete"]:
        iv.delete_events(ids=[a["id"] for a in todo["delete"]])
        done |= _deleted(iv, todo["delete"])
    return done


def _deleted(iv, deletes):
    """intervals.icu answers a delete without saying which events it removed, so the calendar is read back to check."""
    try:
        left = {e["id"] for e in read_calendar(iv)}
    except IntegrationError:
        logging.warning("Could not read the watch calendar back after deleting", exc_info=True)
        return {"removed": [], "not_removed": [], "unchecked": True}
    gone = [a for a in deletes if a["id"] not in left]
    return {"deleted": len(gone), "removed": [_named(a) for a in gone],
            "not_removed": [_named(a) for a in deletes if a["id"] in left], "unchecked": False}


def _named(action):
    return {"name": action["name"], "own": action["before"]["source"] != "coach"}


# --- backups ----------------------------------------------------------------
def backup(events, reason):
    first, last = window()
    cur = db.q("INSERT INTO watch_backups(created, reason, first_day, last_day, events) VALUES(?,?,?,?,?)",
               (db.now_iso(), reason, first, last, db.j(events)))
    purge()
    return cur.lastrowid


def purge():
    cutoff = datetime.now(timezone.utc) - timedelta(days=BACKUP_DAYS)
    db.q("DELETE FROM watch_backups WHERE created < ? AND id <> (SELECT max(id) FROM watch_backups)", (cutoff.isoformat(timespec="seconds"),))


def _backup_row(backup_id):
    rows = db.rows("SELECT * FROM watch_backups WHERE id=?", (backup_id,))
    return rows[0] | {"events": json.loads(rows[0]["events"])} if rows else None


def backup_events(backup_id):
    row = _backup_row(backup_id)
    return row["events"] if row else None


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def backup_diff(older, newer):
    pairs, removed, added = match(older, newer)
    lines = [(e["date"], f"Added {day_label(e['date'])}: {e['name']}") for e in added]
    lines += [(e["date"], f"Removed {day_label(e['date'])}: {e['name']}") for e in removed]
    changed = [(n, _changed(o, n)) for o, n in pairs if _changed(o, n)]
    lines += [(n["date"], f"Changed {day_label(n['date'])}: {n['name']} ({', '.join(fields)})") for n, fields in changed]
    counts = [f"{len(group)} {word}" for group, word in ((added, "added"), (removed, "removed"), (changed, "changed")) if group]
    return {"summary": " · ".join(counts) or "No change", "lines": [text for _, text in sorted(lines, key=lambda line: line[0])]}


def backups():
    purge()
    rows = [r | {"events": json.loads(r["events"])} for r in db.rows("SELECT * FROM watch_backups ORDER BY id")]
    shown = []
    for previous, row in zip([None, *rows], rows):
        if previous is None:
            diff = {"summary": _count(len(row["events"]), "workout"), "lines": []}
        else:
            diff = backup_diff([e for e in previous["events"] if e["date"] >= row["first_day"]], row["events"])
        shown.append({"id": row["id"], "created": row["created"], "reason": row["reason"]} | diff)
    return shown[::-1]


# --- export and import --------------------------------------------------------
def _export(events, created, first_day, last_day):
    return {"format": EXPORT_FORMAT, "version": EXPORT_VERSION, "created": created, "first_day": first_day, "last_day": last_day,
            "events": events}


def export_json(iv):
    first, last = window()
    return _export(read_calendar(iv), db.now_iso(), first, last)


def export_backup(backup_id):
    row = _backup_row(backup_id)
    return _export(row["events"], row["created"], row["first_day"], row["last_day"]) if row else None


def _imported_event(n, raw):
    if not isinstance(raw, dict):
        raise ImportRefused(f"event {n} is not an object.")
    if raw.get("category", "WORKOUT") != "WORKOUT":
        raise ImportRefused(f"event {n} is not a workout.")
    try:
        start = datetime.fromisoformat(raw.get("start_date_local")).replace(tzinfo=None).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        raise ImportRefused(f"event {n} has no usable date (start_date_local like 2027-01-05T00:00:00).") from None
    for field, limit in TEXT_LIMITS.items():
        value = raw.get(field)
        if not (value is None or isinstance(value, str) and len(value) <= limit):
            raise ImportRefused(f"event {n}: {field} must be text of at most {limit} characters.")
    if not raw.get("name"):
        raise ImportRefused(f"event {n}: name is missing.")
    event_id = raw.get("id")
    if not (event_id is None or type(event_id) is int):
        raise ImportRefused(f"event {n}: id must be a number.")
    event = {k: raw.get(k) for k in (*WRITTEN_FIELDS, "id")} | {"category": "WORKOUT", "start_date_local": start}
    moved = _moved_coach_id(event)
    return normalise(event | ({"external_id": None} if moved else {})), moved


def parse_import(data):
    if len(data) > MAX_IMPORT_BYTES:
        raise ImportRefused("The file is larger than 1 MB.")
    try:
        doc = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        raise ImportRefused("The file is not a JSON file.") from None
    if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT:
        raise ImportRefused("The file is not a coach watch export.")
    if doc.get("version") != EXPORT_VERSION:
        raise ImportRefused(f"Unknown export version {doc.get('version')!r}; this app reads version {EXPORT_VERSION}.")
    events = doc.get("events")
    if not isinstance(events, list):
        raise ImportRefused("The file has no list of events.")
    if len(events) > MAX_IMPORT_EVENTS:
        raise ImportRefused(f"The file has too many events ({len(events)}, at most {MAX_IMPORT_EVENTS}).")
    days = {}
    for field in ("first_day", "last_day"):
        try:
            days[field] = date.fromisoformat(doc.get(field)).isoformat()
        except (TypeError, ValueError):
            raise ImportRefused(f"The file has no usable {field} (a day like 2027-01-05).") from None
    if days["first_day"] > days["last_day"]:
        raise ImportRefused("The file's first_day is after its last_day.")
    checked = [_imported_event(n, raw) for n, raw in enumerate(events, 1)]
    parsed = [event for event, _ in checked]
    for field in ("external_id", "id"):
        given = [e[field] for e in parsed if e[field] is not None]
        if len(given) != len(set(given)):
            raise ImportRefused(f"The file has the same {field} twice.")
    return days | {"events": parsed, "moved_ids_dropped": sum(moved for _, moved in checked)}
