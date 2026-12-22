"""Coach runs take minutes, longer than a proxy keeps a request open: they run here and the page polls them."""
import json
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from . import db
from .clock import clock_time, day_label
from .errors import plain_error, without_retry_advice
from .intervals import IntegrationError

KEPT = 50

type Work = Callable[[], dict]


@dataclass
class Job:
    id: str
    kind: str
    key: str
    started: str
    status: str = "running"
    result: dict | None = None
    error: str | None = None

    def shown(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Words:
    failed: str
    busy: str
    automatic: str


WORDS = {"weekly": Words("The weekly plan could not be made", "A plan is being made. Try again when it's ready.",
                         "The automatic weekly plan could not run"),
         "daily": Words("The daily check could not be made", "The daily check is running. Try again when it's done.",
                        "The automatic daily check could not run"),
         "ask": Words("The answer to your question could not be made",
                      "The coach is still answering your last question. Ask again when it's done.",
                      "The answer to your question could not be made")}
OTHER = Words("A coach run could not be made", "The coach is busy. Try again when it's done.", "An automatic coach run could not run")


def words(kind: str) -> Words:
    return WORDS.get(kind, OTHER)


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def next_try(kind: str, failed_at: datetime, now: datetime) -> str | None:
    """When the schedule runs this kind again after a failure at `failed_at`, in words seen at `now`.

    None when there is nothing sure to say: a run with no schedule, a schedule this cannot read (the scheduler also
    takes days such as "mon-fri" or "*"), or a next run that is already past.
    """
    s = db.get_settings()
    try:
        tz, at = ZoneInfo(s["timezone"]), clock_time(s["daily_time" if kind == "daily" else "weekly_time"])
    except (KeyError, ValueError):
        return None
    if kind == "daily":
        weekday = None
    elif kind == "weekly" and str(s["weekly_day"]).strip().lower() in WEEKDAYS:
        weekday = WEEKDAYS.index(str(s["weekly_day"]).strip().lower())
    else:
        return None
    failed, seen = failed_at.astimezone(tz), now.astimezone(tz)
    runs = (datetime.combine(failed.date() + timedelta(days=n), at, tz) for n in range(8))
    nxt = next(run for run in runs if run > failed and weekday in (None, run.weekday()))
    if nxt <= seen:
        return None
    days = (nxt.date() - seen.date()).days
    return f"{'today' if days == 0 else 'tomorrow' if days == 1 else 'on ' + day_label(nxt.date().isoformat())} at {at:%H:%M}"


class FetchFailed(IntegrationError):
    """Fetching from one source (watch or calendar) failed; a later good fetch from that source makes the failure out of date."""

    def __init__(self, source: str, message: str):
        super().__init__(message)
        self.source = source


class Busy(Exception):
    """Another run of this kind, for a different action, plan or text, is going."""

    def __init__(self, kind: str):
        super().__init__(words(kind).busy)


_jobs: dict[str, Job] = {}
_lock = threading.Lock()


def _claim(kind: str, key: str) -> tuple[Job, bool]:
    """The running job for this key, a new one, or Busy when a run of this kind for another key is going."""
    with _lock:
        if running := next((j for j in _jobs.values() if j.kind == kind and j.status == "running"), None):
            if running.key != key:
                raise Busy(kind)
            return running, False
        ended = [k for k, j in _jobs.items() if j.status != "running"]
        for k in ended[:max(0, len(ended) - KEPT)]:
            del _jobs[k]
        job = Job(id=uuid.uuid4().hex, kind=kind, key=key, started=db.now_iso())
        _jobs[job.id] = job
        return job, True


def _notice(kind: str, automatic: bool, cause: str, fetch: str | None) -> None:
    """The one place a failed run is written down, so it shows on Today even when no page was open."""
    created = _now().isoformat(timespec="seconds")
    db.q("INSERT INTO proposals(kind, created, status, summary, rationale, payload, warnings) VALUES(?,?,?,?,?,?,?)",
         ("error", created, "error", notice_text(kind, automatic, cause, created), "",
          db.j({"run": kind, "automatic": automatic, "cause": cause, "fetch": fetch}), "[]"))


def notice_text(kind: str, automatic: bool, cause: str, failed_at: str) -> str:
    said = words(kind)
    if automatic and (waited := without_retry_advice(cause)) != cause and \
            (again := next_try(kind, datetime.fromisoformat(failed_at), _now())):
        return f"{said.automatic}: {waited} It will try again {again}."
    return f"{said.automatic if automatic else said.failed}: {cause}"


def shown_notice(row: dict) -> dict:
    """A notice's sentence is built when it is shown; notices stored before kept their sentence in the summary."""
    payload = json.loads(row.pop("payload", None) or "{}")
    if "run" in payload:
        row["summary"] = notice_text(payload["run"], payload["automatic"], payload["cause"], row["created"])
    row["retry"] = "fetch" if payload.get("fetch") else payload.get("run") if payload.get("run") in ("daily", "weekly") else None
    return row


def clear_notices(*, run: str | None = None, fetched: tuple[str, ...] = ()) -> None:
    """A later success makes the older failures of the same run, or of fetching from the same source, out of date."""
    db.q("UPDATE proposals SET status='dismissed' WHERE kind='error' AND status='error' AND (json_extract(payload, '$.run') = ? "
         f"OR json_extract(payload, '$.fetch') IN ({', '.join('?' * len(fetched)) or 'NULL'}))", (run, *fetched))


def _execute(job: Job, work: Work, automatic: bool) -> None:
    try:
        job.result = work()
    except Exception as e:
        job.error = str(e.detail) if isinstance(e, HTTPException) else plain_error(e)
        job.status = "error"
        _notice(job.kind, automatic, job.error, e.source if isinstance(e, FetchFailed) else None)
        raise
    job.status = "done"
    clear_notices(run=job.kind)


def _in_background(job: Job, work: Work) -> None:
    try:
        _execute(job, work, automatic=False)
    except HTTPException:
        pass
    except Exception:
        logging.exception("Coach run %s failed", job.kind)


def start(kind: str, key: str, work: Work) -> Job:
    """The running job for this key, or a new one started in a thread; Busy if another action of this kind runs."""
    job, new = _claim(kind, key)
    if new:
        threading.Thread(target=_in_background, args=(job, work), daemon=True).start()
    return job


def run(kind: str, work: Work) -> Job | None:
    """Run in the calling thread, raising what the work raises; skipped (None) while a run of this kind is going."""
    try:
        job, new = _claim(kind, kind)
    except Busy:
        return None
    if new:
        _execute(job, work, automatic=True)
    return job


def get(job_id: str) -> Job | None:
    with _lock:
        return _jobs.get(job_id)


def running() -> list[Job]:
    with _lock:
        return [j for j in _jobs.values() if j.status == "running"]
