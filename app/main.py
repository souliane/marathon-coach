"""FastAPI app: JSON API + static PWA. Single user, protected by HTTP Basic (COACH_PASSWORD)."""
import base64
import hmac
import io
import ipaddress
import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from fastapi import Request, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints

from . import coach, db, jobs, live, watch
from .clock import clock_time, day_label, span_label
from .errors import PlainError, plain_error
from .gcal import GCal, GCalError, token_from_service_account
from .intervals import IntegrationError, Intervals, external_id, render_workout, to_event

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")
MASK = "••••"

# Overridable in tests.
llm_factory = coach.make_llm
intervals_factory = lambda s: Intervals(s["intervals_athlete_id"], s["intervals_api_key"]) if intervals_connected(s) else None  # noqa: E731


def intervals_connected(s) -> bool:
    return bool(s["intervals_api_key"])


def gcal_connected(s) -> bool:
    return bool(s["gcal_calendar_id"] and s["gcal_service_account"])


def _gcal(s):
    if not gcal_connected(s):
        return None
    try:
        info = json.loads(s["gcal_service_account"])
    except ValueError:
        raise GCalError("Google service account key is not valid JSON (paste the whole key file).")
    return GCal(s["gcal_calendar_id"], token_from_service_account(info), s["timezone"])


gcal_factory = _gcal


# Static PWA files: browsers fetch the manifest, its icons, the home-screen icon and the service worker without credentials.
PUBLIC_PATHS = {"/manifest.json", "/sw.js", "/icon.svg", "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png", "/apple-touch-icon.png"}
FAILS = {}  # client -> {wrong password, as a digest: when it was first given}
MAX_FAILS, WINDOW = 8, 600  # 8 different wrong passwords per 10 minutes per client, then 429 until the window passes
FAILS_KEY = secrets.token_bytes(32)
MIN_PASSWORD, PLACEHOLDER = 16, "change-me"  # .env.example and the README use the placeholder
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _address(request: Request):
    """The visitor's address as uvicorn gives it, or None when it is not one."""
    try:
        ip = ipaddress.ip_address(request.client.host)
    except (AttributeError, ValueError):
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _client(request: Request) -> str:
    """Whom a wrong password counts against: the address uvicorn gives, which it reads from X-Forwarded-For only behind a
    proxy named in FORWARDED_ALLOW_IPS. One household has a whole /64 of IPv6 addresses, so those count as one."""
    if (ip := _address(request)) is None:
        return "?"
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


def _on_this_machine(request: Request) -> bool:
    ip = _address(request)
    return ip is not None and ip.is_loopback and request.url.hostname in LOCAL_HOSTS


def _basic_password(request: Request):
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        return base64.b64decode(value, validate=True).decode().partition(":")[2]
    except ValueError:
        return None


def _forget_old_failures(now):
    for ip in list(FAILS):
        if recent := {digest: t for digest, t in FAILS[ip].items() if now - t < WINDOW}:
            FAILS[ip] = recent
        else:
            del FAILS[ip]


def _refused(detail, status, headers=None):
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def _password_refusal(request: Request):
    pw = os.environ.get("COACH_PASSWORD")
    if not pw:
        if os.environ.get("COACH_DEV") != "1":
            return _refused("Set COACH_PASSWORD (or COACH_DEV=1 for local testing).", 503)
        return None if _on_this_machine(request) else _refused(
            "Without a password the app answers only at http://localhost on this machine. Set COACH_PASSWORD to open it elsewhere.", 403)
    if len(pw.strip()) < MIN_PASSWORD or PLACEHOLDER in pw:
        return _refused(f"Set COACH_PASSWORD to a passphrase of your own with at least {MIN_PASSWORD} characters.", 503)
    ip, now = _client(request), time.time()
    _forget_old_failures(now)
    challenge = _refused("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Marathon Coach"'})
    given = _basic_password(request)
    if given is None:
        return challenge
    if len(FAILS.get(ip, ())) >= MAX_FAILS:
        return _refused("Too many failed attempts. Try again later.", 429)
    if not secrets.compare_digest(given.encode(), pw.encode()):
        # The same one again is no new guess: open pages keep trying the old password after a change.
        FAILS.setdefault(ip, {}).setdefault(hmac.digest(FAILS_KEY, given.encode(), "sha256"), now)
        return challenge
    FAILS.pop(ip, None)
    return None


def _foreign_write_refusal(request: Request):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin")
    own = site in ("same-origin", "none") if site else not origin or urlsplit(origin).netloc == request.headers.get("host")
    return None if own else _refused("Only the app's own pages may change data.", 403)


# --- scheduler --------------------------------------------------------------
scheduler = None


def _run(fn, *a):
    try:
        fn(*a)
    except Exception:  # scheduled jobs must never crash the app; the job has already left a notice
        logging.exception("Scheduled %s failed", fn.__name__)


def _scheduled(action):
    def work():
        s = db.get_settings()
        do_sync(s)
        return {"proposal_id": action(_connected_llm(s))}
    return work


def job_daily():
    jobs.run("daily", _scheduled(coach.daily_check))


def job_weekly():
    jobs.run("weekly", _scheduled(coach.weekly_plan))


def schedule_triggers(s):
    """The one reading of the schedule settings; raises on a value no job could run with."""
    from apscheduler.triggers.cron import CronTrigger
    tz = ZoneInfo(s["timezone"])
    daily, weekly, _training = (clock_time(s[k]) for k in ("daily_time", "weekly_time", "training_time"))
    return {
        "daily": CronTrigger(hour=daily.hour, minute=daily.minute, timezone=tz),
        "weekly": CronTrigger(day_of_week=s["weekly_day"], hour=weekly.hour, minute=weekly.minute, timezone=tz),
    }


def schedule_jobs():
    if scheduler is None:
        return
    scheduled = {"daily": job_daily, "weekly": job_weekly}
    for jid, trigger in schedule_triggers(db.get_settings()).items():
        scheduler.add_job(_run, trigger, args=[scheduled[jid]], id=jid, replace_existing=True)


@asynccontextmanager
async def lifespan(app):
    global scheduler
    watch.purge()
    if os.environ.get("COACH_NO_SCHEDULER") != "1":
        from apscheduler.schedulers.background import BackgroundScheduler
        scheduler = BackgroundScheduler()
        scheduler.start()
        schedule_jobs()
    yield
    if scheduler:
        scheduler.shutdown(wait=False)
        scheduler = None


app = FastAPI(title="Marathon Coach", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
SECURITY_HEADERS = {"X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                    "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; "
                                               "base-uri 'none'; form-action 'self'"}


@app.middleware("http")
async def gate(request: Request, call_next):
    refusal = None if request.url.path in PUBLIC_PATHS else _password_refusal(request)
    try:
        response = refusal or _foreign_write_refusal(request) or await call_next(request)
    except Exception:  # answered here so the error response carries the headers below too
        logging.exception("Unhandled error on %s %s", request.method, request.url.path)
        response = _refused("Internal server error", 500)
    response.headers.update(SECURITY_HEADERS)
    # Answers with the athlete's data are never stored; page files are checked each time, so a stale app.js never pairs with a newer index.html.
    response.headers.setdefault("Cache-Control", "no-store" if request.url.path.startswith("/api/") else "no-cache")
    return response


# --- settings ---------------------------------------------------------------
@app.get("/api/settings")
def get_settings():
    s = db.get_settings()
    for k in db.SECRETS:
        s[k] = ("" if not s[k] else MASK + ("set" if len(s[k]) > 60 else s[k][-4:]))
    return s


@app.get("/api/timezones")
def timezones():
    """The zones this server's time zone data knows, so the page offers only names that can be saved."""
    return sorted(zone for zone in available_timezones() if "/" in zone or zone == "UTC")


@app.put("/api/settings")
def put_settings(values: dict):
    clean = {k: v for k, v in values.items() if not (k in db.SECRETS and str(v).startswith(MASK))}
    try:
        schedule_triggers(db.get_settings() | {k: str(v) for k, v in clean.items()})
    except (KeyError, ValueError) as e:
        raise HTTPException(400, f"Not saved, the schedule settings are invalid: {e}")
    db.save_settings(clean)
    schedule_jobs()
    return {"ok": True}


# --- knowledge base ---------------------------------------------------------
# What one upload may hold: about a dozen phone photos, or the text of a shorter book.
MAX_UPLOAD_MB, MAX_UPLOAD_CHARS, MAX_PDF_SECONDS = 60, 600_000, 60
MAX_MEGAPIXELS = {"JPEG": 60, "PNG": 60, "WEBP": 25}  # a WebP is unpacked whole, which takes far more memory


def _pdf_text(name, data, deadline):
    from pypdf import PdfReader
    texts = []
    try:
        for page in PdfReader(io.BytesIO(data)).pages:
            texts.append(page.extract_text() or "")
            if time.monotonic() > deadline:
                raise HTTPException(422, f"{name} takes too long to read. Upload only the pages you need.")
    except HTTPException:
        raise
    except Exception:  # pypdf raises many kinds for a damaged file
        logging.warning("Unreadable PDF", exc_info=True)
        raise HTTPException(422, f"Could not read {name}. Try exporting it as a new PDF, or paste the text.") from None
    return "\n".join(texts)


def _extract_text(name, data, deadline):
    if name.lower().endswith(".pdf"):
        text = _pdf_text(name, data, deadline)
        if not text.strip():
            raise HTTPException(422, "No text found in this PDF (scanned image?). Paste the text instead.")
        return text
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(422, "Unsupported file. Upload .txt, .md or a text-based .pdf.")


@app.get("/api/docs")
def list_docs():
    return db.rows("SELECT id, name, kind, created, length(text) AS chars FROM documents ORDER BY id DESC")


def _image_b64(data):
    """Downscale phone photos (API limit 5 MB/image) and return base64 JPEG."""
    from PIL import Image, ImageOps
    img = Image.open(io.BytesIO(data), formats=tuple(MAX_MEGAPIXELS))
    allowed = MAX_MEGAPIXELS.get(img.format, MAX_MEGAPIXELS["JPEG"])  # a phone's two-image JPEG calls itself MPO
    if img.width * img.height > allowed * 1_000_000:
        raise HTTPException(422, f"has more than {allowed} megapixels. Upload a smaller photo.")
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((2000, 2000))  # before turning it upright, so a big photo is never held twice
    img = ImageOps.exif_transpose(img).convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return base64.standard_b64encode(out.getvalue()).decode()


IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
UNREADABLE_IMAGE_EXT = (".heic", ".heif")


@app.get("/api/docs/{doc_id}")
def get_doc(doc_id: int):
    r = db.rows("SELECT id, name, kind, text FROM documents WHERE id=?", (doc_id,))
    if not r:
        raise HTTPException(404, "Unknown document")
    return r[0]


@app.post("/api/docs")
def add_doc(kind: str = Form("note"), name: str = Form(""), text: str = Form(""), files: list[UploadFile] = File(default=[])):
    files = [f for f in files if f.filename]
    if sum(f.size or 0 for f in files) > MAX_UPLOAD_MB * 1_000_000:
        raise HTTPException(413, f"An upload can hold {MAX_UPLOAD_MB} MB. Send the files in smaller groups.")
    images, parts = [], [text] if text.strip() else []
    deadline = time.monotonic() + MAX_PDF_SECONDS
    for f in files:
        if f.filename.lower().endswith(UNREADABLE_IMAGE_EXT):
            raise HTTPException(422, f"{f.filename} is a HEIC/HEIF photo, which cannot be read here. Please upload it as a JPEG or PNG photo.")
        data = f.file.read()
        if f.filename.lower().endswith(IMAGE_EXT):
            try:
                images.append(_image_b64(data))
            except HTTPException as e:
                raise HTTPException(e.status_code, f"{f.filename} {e.detail}")
            except Exception:
                raise HTTPException(422, f"Could not read image {f.filename}.")
        else:
            parts.append(_extract_text(f.filename, data, deadline))
    parts = [p for p in parts if p.strip()]
    if not (parts or images):
        raise HTTPException(422, "Nothing to read: give text or a file.")
    if sum(map(len, parts)) > MAX_UPLOAD_CHARS:
        raise HTTPException(422, "That is more text than the coach can read at once. Upload only the parts you need.")
    try:
        facts = _guard(lambda: coach.read_facts(_llm(), kind, name or "untitled", parts, images))
    except HTTPException as e:
        raise HTTPException(e.status_code, f"{e.detail} Nothing was kept.") from None
    if not facts:
        raise HTTPException(422, "No training facts found in this upload. Nothing was kept.")
    name = name or f"{kind.capitalize()}, added {db.now_iso()[:10]}"  # not the filename: it often carries a person's name
    cur = db.q("INSERT INTO documents(name, kind, text, created) VALUES(?,?,?,?)", (name, kind, facts, db.now_iso()))
    total = db.rows("SELECT sum(length(text)) AS n FROM documents")[0]["n"]
    return {"id": cur.lastrowid,
            "warning": "Knowledge base is very large; answers may get slower/costlier." if total > 600_000 else None}


@app.delete("/api/docs/{doc_id}")
def delete_doc(doc_id: int):
    db.q("DELETE FROM documents WHERE id=?", (doc_id,))
    return {"ok": True}


# --- garmin data (via intervals.icu) -----------------------------------------
def do_sync(s, days=42):
    out = {}
    today = coach.today_in(s)
    newest, oldest = today.isoformat(), (today - timedelta(days=days)).isoformat()
    iv, cal = intervals_factory(s), gcal_factory(s)
    if not (iv or cal):
        raise jobs.FetchFailed("watch", "Nothing to fetch yet: connect intervals.icu in Settings → Connections.")
    if iv:
        out.update(_fetched("watch", lambda: _fetch_watch(iv, oldest, newest)))
    if cal:
        out["calendar"] = _fetched("calendar", lambda: _fetch_calendar(cal, s))
    db.q("INSERT INTO settings(k, v) VALUES('last_sync', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (db.now_iso(),))
    jobs.clear_notices(fetched=tuple(source for source, used in (("watch", iv), ("calendar", cal)) if used))
    return out


def _fetched(source, fetch):
    try:
        return fetch()
    except IntegrationError as e:
        raise jobs.FetchFailed(source, str(e)) from e


def _fetch_watch(iv, oldest, newest):
    acts = iv.activities(oldest, newest) or []
    for a in acts:
        db.q("INSERT INTO activities(id, date, data) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
             (str(a["id"]), (a.get("start_date_local") or "")[:10], db.j(a)))
    well = iv.wellness(oldest, newest) or []
    for w in well:
        db.q("INSERT INTO wellness(date, data) VALUES(?,?) ON CONFLICT(date) DO UPDATE SET data=excluded.data", (w["id"], db.j(w)))
    return {"activities": len(acts), "wellness": len(well)}


def _fetch_calendar(cal, s):
    start = datetime.now(ZoneInfo(s["timezone"])).replace(hour=0, minute=0, second=0, microsecond=0)
    evs = cal.events(start, start + timedelta(days=21))
    db.q("DELETE FROM cal_events")
    for e in evs:
        db.q("INSERT OR REPLACE INTO cal_events(id, start, end, summary, all_day, coach) VALUES(?,?,?,?,?,?)",
             (e["id"], e["start"], e["end"], e["summary"], int(e["all_day"]), int(e["coach"])))
    return len(evs)


@app.post("/api/sync")
def sync():
    try:
        return do_sync(db.get_settings())
    except IntegrationError as e:
        raise HTTPException(502, plain_error(e))


@app.post("/api/calendar/races")
def calendar_races():
    """Put the race days into the training calendar as all-day events."""
    s = db.get_settings()
    cal = gcal_factory(s)
    if not cal:
        raise HTTPException(400, "Google Calendar is not connected (Settings).")
    made = 0
    try:
        for key in ("half", "marathon"):
            if s[f"{key}_date"]:
                cal.create_all_day(s[f"{key}_date"], s[f"{key}_name"] or key.capitalize() + " race")
                made += 1
    except IntegrationError as e:
        raise HTTPException(502, plain_error(e))
    return {"created": made}


# The get-started steps in the order they are shown. The optional ones are listed last and never become the next step.
SETUP_STEPS = ("watch", "ai", "runs", "plan", "races", "library")
OPTIONAL_STEPS = ("races", "library")


def setup_status(s):
    """The get-started steps in order, done or not, and the calendar connection; the page enables actions and shows connections from this alone."""
    done = {"watch": intervals_connected(s), "ai": _ai_ready(s), "runs": bool(db.rows("SELECT 1 FROM activities LIMIT 1")),
            "plan": bool(db.rows("SELECT 1 FROM proposals WHERE kind='weekly' LIMIT 1")),
            "races": bool(_races(s, coach.today_in(s))), "library": bool(db.rows("SELECT 1 FROM documents LIMIT 1"))}
    return {step: done[step] for step in SETUP_STEPS} | {"calendar": gcal_connected(s)}


def next_step(status: dict) -> dict | None:
    """The one thing to do next: approve the plan that is waiting, else the first required get-started step not done."""
    if waiting := db.rows("SELECT * FROM proposals WHERE kind='weekly' AND status='pending' ORDER BY id DESC LIMIT 1"):
        return {"step": "review", "covers": _proposal(waiting[0])["covers"]}
    return next(({"step": step} for step in SETUP_STEPS if step not in OPTIONAL_STEPS and not status[step]), None)


def _ai_ready(s):
    try:
        llm_factory(s)
    except Exception:
        return False
    return True


def _races(s, today):
    races = []
    for key, fallback in (("half", "Half marathon"), ("marathon", "Marathon")):
        try:
            day = date.fromisoformat(s[f"{key}_date"])
        except ValueError:
            continue
        races.append({"key": key, "name": s[f"{key}_name"] or fallback, "date": day.isoformat(), "goal": s[f"{key}_goal"],
                      "days": (day - today).days})
    return races


def _week(s, today):
    start = coach.week_start(today)
    days = [(start + timedelta(days=n)).isoformat() for n in range(7)]
    planned, covered = coach.planned(days[0], days[-1], s)
    acts = [a for a in coach.recent_activities(7) if a.get("start_date_local", "")[:10] >= days[0]]
    return [{"date": d, "workouts": [w for w in planned if w["date"] == d], "covered": d in covered,
             "done": [a.get("name") or a.get("type") for a in acts if a["start_date_local"][:10] == d],
             "km": round(sum((a.get("distance") or 0) for a in acts if coach.is_run(a) and a["start_date_local"][:10] == d) / 1000, 1)}
            for d in days]


def _todays_check(s, today):
    tz = ZoneInfo(s["timezone"])
    latest = db.rows("SELECT * FROM proposals WHERE kind='daily' ORDER BY id DESC LIMIT 1")
    if latest and datetime.fromisoformat(latest[0]["created"]).astimezone(tz).date() == today:
        return _proposal(latest[0])
    return None


@app.get("/api/setup")
def setup():
    revision = db.revision  # before anything is read: a change in between is then told, not missed
    s = db.get_settings()
    return _page_basics(s, coach.today_in(s)) | {"mark": live.mark(revision, s)}


def _page_basics(s, today):
    """What every page needs before it shows anything: the steps done, the athlete's zone and day, which sports are runs."""
    status = setup_status(s)
    bpm = coach.zone_ranges(s["zones"])
    return {"setup": status, "optional_steps": OPTIONAL_STEPS, "next_step": next_step(status), "timezone": s["timezone"],
            "date": today.isoformat(), "run_sports": coach.RUN_SPORTS, "zones": {n: {"word": word, "bpm": bpm.get(n)} for n, word in coach.ZONE_WORDS.items()}}


@app.get("/api/dashboard")
def dashboard():
    s = db.get_settings()
    today = coach.today_in(s)
    acts = coach.recent_activities(14)
    well = [json.loads(r["data"]) for r in db.rows("SELECT data FROM wellness ORDER BY date DESC LIMIT 14")][::-1]
    recent = coach.recent_activities()
    error = [jobs.shown_notice(row) for row in
             db.rows("SELECT id, created, summary, payload FROM proposals WHERE kind='error' AND status='error' ORDER BY id DESC LIMIT 1")]
    return _page_basics(s, today) | {"daily_time": s["daily_time"], "last_sync": s.get("last_sync"),
            "today": coach.planned_workouts(today.isoformat(), today.isoformat(), s), "week": _week(s, today),
            "races": _races(s, today), "body": coach.body_signals(well), "error": next(iter(error), None),
            "activities": [coach.activity_fields(a) for a in reversed(acts)],
            "calendar": coach.calendar_lines(s)[:12],
            "avg_weekly_km": round(coach.weekly_km_average(recent), 1) if any(map(coach.is_run, recent)) else None,
            "feedback": db.rows("SELECT date, rpe, note, created FROM feedback ORDER BY id DESC LIMIT 3"),
            "latest_daily": _todays_check(s, today)}


# --- coach ------------------------------------------------------------------
AI_MISSING = "The coach isn't connected to its AI yet. Add the key in Settings → Connections."


def _connected_llm(s):
    try:
        return llm_factory(s)
    except Exception as e:
        logging.warning("No usable Claude credential: %s", e)
        raise PlainError(AI_MISSING) from None


def _llm():
    try:
        return _connected_llm(db.get_settings())
    except RuntimeError as e:
        raise HTTPException(400, str(e))


def _guard(fn):
    try:
        return fn()
    except (IntegrationError, ValueError, RuntimeError) as e:
        raise HTTPException(502, plain_error(e)) from None


def _coach_job(kind: str, key: str, work: Callable[[], dict]) -> JSONResponse:
    """A second request for the same action and plan joins the run; another action of the same kind gets 409."""
    try:
        job = jobs.start(kind, key, lambda: _guard(work))
    except jobs.Busy as busy:
        raise HTTPException(409, str(busy)) from None
    return JSONResponse(job.shown(), status_code=202)


@app.get("/api/events")
async def events():
    return StreamingResponse(live.news(), media_type="text/event-stream")


@app.get("/api/jobs")
def running_jobs():
    return [job.shown() for job in jobs.running()]


@app.get("/api/jobs/{job_id}")
def job_state(job_id: str):
    if not (job := jobs.get(job_id)):
        raise HTTPException(404, "This coach run is no longer known (the app restarted). Try again.")
    return job.shown()


@app.post("/api/coach/weekly")
def run_weekly():
    llm = _llm()
    return _coach_job("weekly", "weekly", lambda: {"proposal_id": coach.weekly_plan(llm)})


@app.post("/api/coach/daily")
def run_daily():
    llm = _llm()
    return _coach_job("daily", "daily", lambda: {"proposal_id": coach.daily_check(llm)})


class Ask(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


@app.get("/api/coach/ask")
def asked():
    return db.rows("SELECT created, question, answer FROM chat ORDER BY id DESC LIMIT 5")


@app.post("/api/coach/ask")
def run_ask(body: Ask):
    llm = _llm()
    return _coach_job("ask", f"ask:{body.question}", lambda: {"answer": coach.ask(llm, body.question)})


def _proposal(row):
    row["payload"] = json.loads(row["payload"])
    if "questions" in row["payload"]:  # plans stored before the questions were cleaned may hold anything there
        row["payload"]["questions"] = coach.clean_questions(row["payload"]["questions"])
    row["warnings"] = json.loads(row["warnings"] or "[]")
    row["revisable"] = row["status"] == "pending" and _revisable(row)
    covered = coach.covered_days(row, ZoneInfo(db.get_settings()["timezone"]))
    row["covers"] = [d.isoformat() for d in covered] if covered else None
    pushed = json.loads(row.get("pushed") or "{}")
    # Approved before approvals recorded what reached the watch: a connected watch is the best guess.
    row["sent_to_watch"] = bool(pushed.get("watch_written", pushed.get("watch")))
    return _shown(row)


def _revisable(proposal) -> bool:
    return proposal["kind"] == "weekly"


def _shown(row):
    return row | coach.daily_parts(row["summary"]) if row["kind"] == "daily" else row


@app.get("/api/proposals")
def proposals(limit: int = 15, kind: str | None = None):
    rows = db.rows("SELECT * FROM proposals WHERE kind != 'error' AND kind = coalesce(?, kind) ORDER BY id DESC LIMIT ?", (kind, limit))
    return [_proposal(r) for r in rows]


def _pending_proposal(pid):
    rows = db.rows("SELECT * FROM proposals WHERE id=?", (pid,))
    if not rows:
        raise HTTPException(404, "Unknown proposal")
    p = _proposal(rows[0])
    if p["status"] != "pending":
        raise HTTPException(409, f"Proposal is already {p['status']}")
    return p


def _ticked(p, skip: set[int]) -> list[dict]:
    workouts = p["payload"].get("workouts", [])
    if not skip <= set(range(len(workouts))):
        raise HTTPException(422, "That workout is not in this plan.")
    return [w for n, w in enumerate(workouts) if n not in skip]


def _watch_sync(p, settings, skip: set[int], remove: set[int]):
    """The ticked workouts, the approved ones they replace, the watch plan that puts them on the watch, and the days it clears."""
    workouts = _ticked(p, skip)
    covered = coach.coverage(p, settings)
    replaced = coach.replaced_workouts(covered, workouts)
    wanted, retire = [to_event(w, p["id"]) for w in workouts], [external_id(w) for w in replaced]
    return workouts, replaced, watch.syncer(wanted, retire, remove), covered


def _on_watch(fn):
    try:
        return fn()
    except watch.CalendarChanged as e:
        raise HTTPException(409, str(e))
    except watch.ImportRefused as e:
        raise HTTPException(422, f"Import refused, nothing was written: {e}")
    except IntegrationError as e:
        raise HTTPException(502, plain_error(e))


@app.get("/api/proposals/{pid}/preview")
def preview(pid: int, skip: Annotated[list[int], Query()] = [], remove: Annotated[list[int], Query()] = []):
    """`remove` names workouts of the athlete's own that would share a day with a new one; only those are removed."""
    p = _pending_proposal(pid)
    settings = db.get_settings()
    make_plan = _watch_sync(p, settings, set(skip), set(remove))[2]
    iv = intervals_factory(settings)
    if not iv:
        return {"connected": False}
    return {"connected": True} | _on_watch(lambda: watch.preview(iv, make_plan))


class Decline(BaseModel):
    index: int
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=coach.MAX_REASON_CHARS)] = ""


def _questions_answered(p, answers: list[str]) -> list[str]:
    questions = p["payload"].get("questions", [])
    if len(answers) != len(questions):
        raise HTTPException(422, "Give one answer per question.")
    return questions


class Answers(BaseModel):
    answers: list[Annotated[str, StringConstraints(max_length=coach.MAX_REPLY_CHARS)]] = []


def _keep_answers(p, answers: list[str]) -> None:
    """Answers typed on a plan are kept whatever happens to it, so later coach runs see them."""
    if any(a.strip() for a in answers):
        coach.replace_answers(p["id"], _questions_answered(p, answers), answers)


class Approval(Answers):
    hash: str | None = None
    declined: list[Decline] = []
    remove: list[int] = []


def _approval_reason(p) -> str:
    """Why the watch calendar was backed up before an approval, in the words the Backups list shows."""
    if p["kind"] == "daily":
        return "Before you accepted the coach's change for today"
    return f"Before you approved the plan for {span_label(*p['covers'])}" if p["covers"] else "Before you approved a plan"


@app.post("/api/proposals/{pid}/approve")
def approve(pid: int, body: Approval | None = None):
    p = _pending_proposal(pid)
    settings = db.get_settings()
    body = body or Approval()
    if body.remove and not body.hash:
        raise HTTPException(422, "Look at the preview first: removing a workout of your own needs the preview's hash.")
    _keep_answers(p, body.answers)
    reasons = {d.index: d.reason for d in body.declined}
    workouts, replaced, make_plan, covered = _watch_sync(p, settings, set(reasons), set(body.remove))
    iv = cal = None
    written = {"created": 0, "replaced": 0, "skipped_past": 0}
    if workouts or replaced:
        try:
            iv, cal = intervals_factory(settings), gcal_factory(settings)
            if workouts and not (iv or cal):
                raise HTTPException(400, "Connect intervals.icu (watch) and/or Google Calendar in Settings first.")
            if iv:
                written = watch.apply(iv, make_plan, _approval_reason(p), body.hash)
            if cal:
                for w in workouts:
                    cal.upsert_workout(w, render_workout(w), settings["training_time"])
                for w in replaced:
                    cal.delete_workout(w)
        except watch.CalendarChanged as e:
            raise HTTPException(409, str(e))
        except IntegrationError as e:  # re-approving is safe: IDs are deterministic, so retries update instead of duplicating
            raise HTTPException(502, f"{plain_error(e)} Nothing is lost; you can approve again.")
    removed = written.get("removed", [])
    if iv and not written.get("unchecked"):
        retired = sum(not a["own"] for a in removed)
    else:
        retired = len(replaced) if (iv or cal) else 0
    on_watch = written["created"] + written["replaced"]
    every = p["payload"].get("workouts", [])
    payload = p["payload"] | {"workouts": workouts, "declined": [every[n] | {"reason": r} for n, r in sorted(reasons.items())],
                              "coverage": covered, "approved": db.now_iso("microseconds")}
    db.q("UPDATE proposals SET status='approved', pushed=?, payload=? WHERE id=?",
         (db.j({"watch": bool(iv), "calendar": bool(cal), "retired": retired, "watch_written": on_watch}), db.j(payload), pid))
    return {"ok": True, "pushed": len(workouts), "retired": retired, "watch": bool(iv), "calendar": bool(cal),
            "watch_written": on_watch, "skipped_past": written["skipped_past"],
            "removed_own": [a["name"] for a in removed if a["own"]],
            "not_removed": [a["name"] for a in written.get("not_removed", [])], "unchecked": written.get("unchecked", False)}


@app.post("/api/proposals/{pid}/dismiss")
def dismiss_error(pid: int):
    db.q("UPDATE proposals SET status='dismissed' WHERE id<=? AND kind='error' AND status='error'", (pid,))
    return {"ok": True}


@app.post("/api/proposals/{pid}/reject")
def reject(pid: int, body: Answers | None = None):
    waiting = db.rows("SELECT * FROM proposals WHERE id=? AND status='pending'", (pid,))
    if body and waiting:
        _keep_answers(_proposal(waiting[0]), body.answers)
    db.q("UPDATE proposals SET status='rejected' WHERE id=? AND status='pending'", (pid,))
    return {"ok": True}


class Revision(Answers):
    change: Annotated[str, StringConstraints(strip_whitespace=True, max_length=coach.MAX_REPLY_CHARS)] = ""


@app.post("/api/proposals/{pid}/revise")
def revise(pid: int, body: Revision):
    """Propose again with the athlete's answers and change request; the answers are stored inside the run, so a failed run keeps them."""
    p = _pending_proposal(pid)
    if not _revisable(p):
        raise HTTPException(422, "Only a weekly plan can be revised.")
    questions = _questions_answered(p, body.answers)
    if not (body.change or any(a.strip() for a in body.answers)):
        raise HTTPException(422, "Answer a question or write the change you want.")
    llm = _llm()

    def work():
        coach.replace_answers(pid, questions, body.answers)
        return {"proposal_id": coach.weekly_plan(llm, revising=p, change=body.change)}
    return _coach_job("weekly", f"revise:{pid}:{json.dumps([body.answers, body.change])}", work)


class Feedback(BaseModel):
    date: str | None = None
    rpe: int | None = None
    note: str = ""


@app.post("/api/feedback")
def feedback(f: Feedback):
    if f.rpe is not None and not 1 <= f.rpe <= 10:
        raise HTTPException(422, "Effort must be 1 to 10.")
    if f.rpe is None and not f.note.strip():
        raise HTTPException(422, "Add an effort or a note first.")
    db.q("INSERT INTO feedback(date, rpe, note, created) VALUES(?,?,?,?)", (f.date or coach.today_in(db.get_settings()).isoformat(), f.rpe, f.note, db.now_iso()))
    return {"ok": True}


# --- the watch (intervals.icu planned workouts) ---------------------------------
def _connected_watch():
    iv = intervals_factory(db.get_settings())
    if not iv:
        raise HTTPException(400, "Connect intervals.icu (watch) in Settings first.")
    return iv


def _download(doc, name):
    return JSONResponse(doc, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _preview_or_apply(iv, make_plan, apply, given_hash, reason):
    if not apply:
        return {"connected": True} | _on_watch(lambda: watch.preview(iv, make_plan))
    if not given_hash:
        raise HTTPException(400, "Look at the preview first: applying needs the preview's hash.")
    return _on_watch(lambda: watch.apply(iv, make_plan, reason, given_hash))


@app.get("/api/watch")
def watch_calendar():
    iv = intervals_factory(db.get_settings())
    if not iv:
        return {"connected": False}
    first, last = watch.window()
    events = _on_watch(lambda: watch.read_calendar(iv))
    return {"connected": True, "first_day": first, "last_day": last, "events": events, "backups": watch.backups()}


@app.get("/api/watch/export")
def watch_export():
    iv = _connected_watch()
    return _download(_on_watch(lambda: watch.export_json(iv)), f"watch-{coach.today_in(db.get_settings()).isoformat()}.json")


@app.get("/api/watch/backups/{bid}/export")
def watch_backup_export(bid: int):
    doc = watch.export_backup(bid)
    if doc is None:
        raise HTTPException(404, "Unknown backup")
    return _download(doc, f"watch-backup-{bid}.json")


@app.post("/api/watch/import")
def watch_import(file: UploadFile = File(...), apply: bool = Form(False), given_hash: str = Form("", alias="hash")):
    iv = _connected_watch()
    doc = _on_watch(lambda: watch.parse_import(file.file.read(watch.MAX_IMPORT_BYTES + 1)))
    answer = _preview_or_apply(iv, watch.restorer(doc["events"], doc["first_day"], doc["last_day"]), apply, given_hash, "Before you imported a file")
    if not apply:
        answer["summary"]["moved_ids_dropped"] = doc["moved_ids_dropped"]
    return answer


class Restore(BaseModel):
    apply: bool = False
    hash: str | None = None


@app.post("/api/watch/backups/{bid}/restore")
def watch_restore(bid: int, body: Restore):
    iv = _connected_watch()
    doc = watch.export_backup(bid)
    if doc is None:
        raise HTTPException(404, "Unknown backup")
    make_plan = watch.restorer(doc["events"], doc["first_day"], doc["last_day"])
    made = datetime.fromisoformat(doc["created"]).astimezone(ZoneInfo(db.get_settings()["timezone"]))
    reason = f"Before you restored the backup of {day_label(made.date().isoformat())}, {made:%H:%M}"
    return _preview_or_apply(iv, make_plan, body.apply, body.hash, reason)


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


app.mount("/", StaticFiles(directory=STATIC), name="static")
