import inspect
from contextlib import nullcontext
import json
import os
import re
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

os.environ["COACH_DEV"] = "1"
os.environ["COACH_NO_SCHEDULER"] = "1"

import httpx
import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app import clock, coach, db, errors, gcal, jobs, main, watch
from app.intervals import IntervalsError


class FakeIntervals:
    """A watch calendar held in memory, behaving like the intervals.icu event endpoints."""

    def __init__(self):
        self.pushed, self.deleted, self.fail_deletes, self.ignored_ids = [], [], 0, set()
        self.calendar, self.next_id, self.log = {}, 100, []

    def activities(self, o, n):
        d = (date.today() - timedelta(days=2)).isoformat()
        return [{"id": "a1", "start_date_local": d + "T07:00:00", "type": "Run", "distance": 40000,
                 "moving_time": 14400, "average_heartrate": 140, "name": "Long run"}]

    def wellness(self, o, n):
        return [{"id": date.today().isoformat(), "hrv": 62, "restingHR": 48, "sleepSecs": 27000}]

    def add(self, day_, name, sport="Run", external_id=None, category="WORKOUT", description=""):
        self.next_id += 1
        self.calendar[self.next_id] = {"id": self.next_id, "category": category, "start_date_local": f"{day_}T00:00:00",
                                       "type": sport, "name": name, "description": description, "external_id": external_id}
        return self.next_id

    def events(self, oldest, newest):
        return [dict(e) for e in self.calendar.values() if oldest <= e["start_date_local"][:10] <= newest]

    def push_events(self, ev):
        self.log.append("push")
        self.pushed += ev
        for e in ev:
            same = [k for k, x in self.calendar.items() if e.get("external_id") and x["external_id"] == e["external_id"]]
            if same:
                self.calendar[same[0]].update(e)
            else:
                self.add(e["start_date_local"][:10], e["name"], e["type"], e.get("external_id"), e["category"], e.get("description", ""))
        return [{"id": 1}]

    def update_event(self, event_id, event):
        self.log.append("update")
        self.calendar[event_id].update(event)

    def delete_events(self, external_ids=(), ids=()):
        self.log.append("delete")
        if self.fail_deletes:
            self.fail_deletes -= 1
            raise IntervalsError("intervals.icu 503: busy")
        doomed = [k for k, e in self.calendar.items() if (k in ids and k not in self.ignored_ids)
                  or (e["external_id"] and e["external_id"] in external_ids)]
        for k in doomed:
            self.deleted.append(self.calendar.pop(k)["external_id"])


PASSWORD = "a made-up passphrase"


@pytest.fixture
def client(tmp_path, monkeypatch):
    db.reset_for_tests(str(tmp_path / "t.db"))
    fake = FakeIntervals()
    monkeypatch.setattr(main, "intervals_factory", lambda s: fake)
    monkeypatch.setattr(main, "gcal_factory", lambda s: None)
    monkeypatch.setattr(main, "llm_factory", coach.make_llm)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    main.FAILS.clear()
    monkeypatch.setattr(main.jobs, "_jobs", {})
    c = TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    c.fake = fake
    return c


def plan_reply(days=(1, 3, 5), km=10):
    ws = [{"date": (date.today() + timedelta(days=d)).isoformat(), "name": f"Run {d}", "est_km": km, "notes": "easy",
           "blocks": [{"repeat": 1, "steps": [{"label": "Easy", "minutes": 50, "zone": 2}]}]} for d in days]
    return "```json\n" + json.dumps({"summary": "Good week", "rationale": "per Book A", "workouts": ws}) + "\n```"


def finished(client, job):
    deadline = time.monotonic() + 10
    while job["status"] == "running":
        assert time.monotonic() < deadline, job
        time.sleep(0.01)
        job = client.get(f"/api/jobs/{job['id']}").json()
    return job


def coach_job(client, path, **kw):
    r = client.post(f"/api/{path}", **kw)
    assert r.status_code == 202, r.text
    return finished(client, r.json())


def test_settings_mask_secrets(client):
    client.put("/api/settings", json={"intervals_api_key": "abcd1234", "half_goal": "1:45"})
    s = client.get("/api/settings").json()
    assert s["intervals_api_key"].startswith("••••") and "abcd" not in s["intervals_api_key"]
    client.put("/api/settings", json={"intervals_api_key": s["intervals_api_key"]})  # echoing the mask must not overwrite
    assert db.get_settings()["intervals_api_key"] == "abcd1234"


def facts_reply(facts):
    return f"TRAINING FACTS\n{facts}"


def upload(client, facts, files=None, **data):
    """Add a document whose model-read facts are `facts`."""
    before = main.llm_factory
    main.llm_factory = lambda s: (lambda system, user: facts_reply(facts))
    try:
        return client.post("/api/docs", data=data, files=files)
    finally:
        main.llm_factory = before


def noisy_png():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.frombytes("RGB", (64, 64), os.urandom(64 * 64 * 3)).save(buf, "PNG")
    return buf.getvalue()


def test_uploads_keep_only_the_facts(client, tmp_path):
    pasted, in_file = "PASTED-SOURCE Dr. Erika Muster, born 1980-02-03", "FILE-SOURCE Lab report page 1"
    png = noisy_png()
    calls = []

    def llm(system, user):
        calls.append((system, user))
        return facts_reply("Max HR: 188 bpm\nZone 2: 128-142 bpm")

    client.put("/api/settings", json={"language": "Deutsch"})
    main.llm_factory = lambda s: llm
    r = client.post("/api/docs", data={"kind": "analysis", "name": "Lab test", "text": pasted},
                    files=[("files", ("lab.txt", in_file.encode(), "text/plain")), ("files", ("p1.png", png, "image/png"))])

    assert r.status_code == 200
    (system, user), = calls
    assert system == [{"type": "text", "text": coach.FACT_READER}]
    assert [b["type"] for b in user] == ["image", "text", "text", "text"]
    sent = " ".join(b.get("text", "") for b in user)
    assert pasted in sent and in_file in sent and "Deutsch" in sent and "birth dates" in sent
    assert client.get(f"/api/docs/{r.json()['id']}").json()["text"] == "Max HR: 188 bpm\nZone 2: 128-142 bpm"
    assert "Max HR: 188 bpm" in coach.knowledge_block() and "DOCUMENT: Lab test" in coach.knowledge_block()

    stored = (tmp_path / "t.db").read_bytes()
    jpeg_b64 = user[0]["source"]["data"]
    for source in (pasted.encode(), in_file.encode(), b"PASTED-SOURCE", b"FILE-SOURCE", png[-64:], jpeg_b64[-64:].encode()):
        assert source not in stored
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.db"]


@pytest.mark.parametrize(("reply", "status"), [("", 422), ("NONE", 422), ("**NO TRAINING FACTS**", 422),
                                             ("This document contains no training facts.", 422), ("KEINE TRAININGSFAKTEN", 422),
                                             ("I can't help with that.", 422), ("TRAINING FACTS\n", 422),
                                             (RuntimeError("Claude Code error: busy"), 502)],
                         ids=["empty", "none", "bold-marker", "prose", "translated", "written-refusal", "header-only", "model-failed"])
def test_an_upload_without_facts_keeps_nothing(client, reply, status):
    def llm(system, user):
        if isinstance(reply, Exception):
            raise reply
        return reply

    main.llm_factory = lambda s: llm
    r = client.post("/api/docs", data={"kind": "plan", "text": "Week 1: rest"})
    assert r.status_code == status and "Nothing was kept" in r.json()["detail"]
    assert client.get("/api/docs").json() == []


def test_an_empty_upload_is_refused_before_the_model(client):
    main.llm_factory = lambda s: pytest.fail("no model call for an empty upload")
    assert client.post("/api/docs", data={"text": "  "}).status_code == 422


def test_sync_and_weekly_flow(client):
    assert client.post("/api/sync").json() == {"activities": 1, "wellness": 1}
    seen = {}

    def llm(system, user):
        seen["system"], seen["user"] = system, user
        return plan_reply(km=10)

    upload(client, "80/20 rule", name="Book notes", text="80/20: most runs easy")
    main.llm_factory = lambda s: llm
    pid = coach_job(client, "coach/weekly")["result"]["proposal_id"]
    assert "80/20 rule" in seen["system"][1]["text"] and seen["system"][1]["cache_control"]
    assert "Long run" in seen["user"]
    p = client.get("/api/proposals").json()[0]
    assert p["status"] == "pending" and len(p["payload"]["workouts"]) == 3
    # 30 km planned vs 10 km/week average (40km over 4 weeks): should warn
    assert any("above your recent" in w for w in p["warnings"])
    r = client.post(f"/api/proposals/{pid}/approve").json()
    assert r["pushed"] == 3 and len(client.fake.pushed) == 3
    assert "- Easy 50m Z2 HR" in client.fake.pushed[0]["description"]
    assert client.post(f"/api/proposals/{pid}/approve").status_code == 409


def test_bad_workouts_dropped(client):
    bad = {"date": "2020-01-01", "name": "old", "blocks": [{"steps": [{"minutes": 10, "zone": 2}]}]}
    clean, warn = coach.validate_workouts([bad, {"date": "nope"}], 30)
    assert clean == [] and len(warn) >= 2


def test_daily_and_ask_and_feedback(client):
    main.llm_factory = lambda s: (lambda sys, user: '```json\n{"verdict":"soften","message":"HRV low","rationale":"x"}\n```'
                                  if "readiness" in user else "Drink water.")
    coach_job(client, "coach/daily")
    latest = client.get("/api/dashboard").json()["latest_daily"]
    assert latest["summary"] == "[SOFTEN] HRV low" and (latest["verdict"], latest["message"]) == ("soften", "HRV low")
    shown = client.get("/api/proposals").json()[0]
    assert (shown["verdict"], shown["message"]) == ("soften", "HRV low")
    assert "daily [pending]: [SOFTEN] HRV low" in coach.data_block()
    assert coach_job(client, "coach/ask", json={"question": "hydration?"})["result"]["answer"] == "Drink water."
    assert client.post("/api/feedback", json={"rpe": 11}).status_code == 422
    assert client.post("/api/feedback", json={"rpe": 6, "note": "tired legs"}).status_code == 200


def test_auth_required_without_dev(client, monkeypatch):
    monkeypatch.delenv("COACH_DEV")
    assert client.get("/api/settings").status_code == 503
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    assert client.get("/api/settings").status_code == 401
    assert client.get("/api/settings", auth=("me", PASSWORD)).status_code == 200
    assert client.get("/api/timezones").status_code == 401


def test_an_upload_past_its_limits_is_refused_in_plain_words_and_nothing_is_read(client, monkeypatch):
    import io
    from PIL import Image
    monkeypatch.setattr(main, "llm_factory", lambda s: pytest.fail("the model was asked"))
    photo = io.BytesIO()
    Image.new("RGB", (300, 200)).save(photo, "PNG")
    tiff = io.BytesIO()
    Image.new("RGB", (30, 20)).save(tiff, "TIFF")

    def refusal(name, data):
        r = client.post("/api/docs", data={"kind": "plan"}, files={"files": (name, data)})
        return r.status_code, r.json()["detail"]

    monkeypatch.setitem(main.MAX_MEGAPIXELS, "PNG", 0.05)
    assert refusal("map.png", photo.getvalue()) == (422, "map.png has more than 0.05 megapixels. Upload a smaller photo.")
    assert main.MAX_MEGAPIXELS["WEBP"] < main.MAX_MEGAPIXELS["JPEG"]
    assert refusal("torn.pdf", b"%PDF-1.7 torn") == (422, "Could not read torn.pdf. Try exporting it as a new PDF, or paste the text.")
    assert refusal("scan.png", tiff.getvalue()) == (422, "Could not read image scan.png.")
    monkeypatch.setattr(main, "MAX_UPLOAD_CHARS", 10)
    assert refusal("plan.txt", b"more than ten letters")[1].startswith("That is more text than the coach can read at once.")
    monkeypatch.setattr(main, "MAX_UPLOAD_MB", 0)
    assert refusal("plan.txt", b"x")[0] == 413
    assert db.rows("SELECT * FROM documents") == []


def test_a_pdf_that_takes_too_long_is_refused(monkeypatch):
    import pypdf
    page = type("Page", (), {"extract_text": lambda self: "text"})()
    monkeypatch.setattr(pypdf, "PdfReader", lambda data: type("Reader", (), {"pages": [page] * 5})())
    assert main._extract_text("plan.pdf", b"", time.monotonic() + 60) == "\n".join(["text"] * 5)
    with pytest.raises(main.HTTPException) as refused:
        main._extract_text("plan.pdf", b"", time.monotonic() - 1)
    assert refused.value.detail == "plan.pdf takes too long to read. Upload only the pages you need."


def test_large_photos_are_downscaled_before_the_model_reads_them(client):
    import base64
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000), "white").save(buf, "PNG")
    seen = {}

    def llm(system, user):
        seen["user"] = user
        return facts_reply("Week 3 | Tue: Hills 6 x 2 min, Zone 4 [handwritten: windy]")

    main.llm_factory = lambda s: llm
    r = client.post("/api/docs", data={"kind": "plan", "name": "Marathon plan"},
                    files=[("files", ("p1.jpg", buf.getvalue(), "image/png")), ("files", ("p2.jpg", buf.getvalue(), "image/png"))])
    assert r.status_code == 200
    assert [b["type"] for b in seen["user"]] == ["image", "image", "text"]
    assert max(Image.open(io.BytesIO(base64.b64decode(seen["user"][0]["source"]["data"]))).size) == 2000
    assert "Week 3" in coach.knowledge_block()


def test_all_pdfs_of_one_upload_share_its_reading_time(client, monkeypatch):
    deadlines = []
    monkeypatch.setattr(main, "_pdf_text", lambda name, data, deadline: deadlines.append(deadline) or "text")
    client.post("/api/docs", data={"kind": "plan"}, files=[("files", (f"{n}.pdf", b"x")) for n in "abc"])
    assert len(deadlines) == 3 and len(set(deadlines)) == 1


def test_a_photo_taken_sideways_reaches_the_model_upright():
    import base64
    import io
    from PIL import Image
    photo, taken = Image.new("RGB", (3000, 2000), "white"), io.BytesIO()
    photo.paste("black", (0, 0, 3000, 200))  # the dark edge along the top of the stored picture
    exif = Image.Exif()
    exif[0x0112] = 6  # turn a quarter to the right to view
    photo.save(taken, "JPEG", exif=exif)
    seen = Image.open(io.BytesIO(base64.b64decode(main._image_b64(taken.getvalue()))))
    assert seen.size == (1333, 2000)
    assert seen.getpixel((1320, 1000))[0] < 60 and seen.getpixel((20, 1000))[0] > 200


def test_an_upload_without_a_title_does_not_keep_the_filename(client):
    prompts = []

    def llm(system, user):
        prompts.append(json.dumps(user))
        return facts_reply("VO2max 50")

    main.llm_factory = lambda s: llm
    r = client.post("/api/docs", data={"kind": "analysis"}, files={"files": ("Muster Erika lab.txt", b"VO2max 50", "text/plain")})
    assert r.status_code == 200
    name = client.get(f"/api/docs/{r.json()['id']}").json()["name"]
    assert name.startswith("Analysis, added ") and "Muster" not in name + prompts[0]
    assert db.now_iso()[:10] not in prompts[0]  # the reader must not take the upload day for a date in the document


@pytest.mark.parametrize("header", ["TRAINING FACTS", "**TRAINING FACTS**", "## Training facts:"])
def test_only_what_follows_the_header_is_kept(client, header):
    main.llm_factory = lambda s: (lambda system, user: f"{header}\n\nMax HR: 188 bpm")
    r = client.post("/api/docs", data={"kind": "analysis", "text": "Max HR 188"})
    assert client.get(f"/api/docs/{r.json()['id']}").json()["text"] == "Max HR: 188 bpm"


def test_a_cut_off_api_reply_is_not_kept(client, monkeypatch):
    import anthropic

    class CutOff:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            text = type("Block", (), {"type": "text", "text": facts_reply("Week 3 | Mon:")})()
            return type("Reply", (), {"stop_reason": "max_tokens", "content": [text]})()

    monkeypatch.setattr(anthropic, "Anthropic", CutOff)
    client.put("/api/settings", json={"anthropic_api_key": "sk-ant-api-saved"})
    r = client.post("/api/docs", data={"kind": "plan", "text": "Sixteen weeks"})
    assert r.status_code == 502 and "cut off" in r.json()["detail"] and client.get("/api/docs").json() == []


def test_recent_activities_are_fields_for_the_table_and_one_line_for_the_coach(client):
    client.post("/api/sync")
    shown, = client.get("/api/dashboard").json()["activities"]
    day_done = (date.today() - timedelta(days=2)).isoformat()
    assert shown == {"date": day_done, "kind": "Run", "km": "40.0 km", "time": "240 min", "hr": "140", "load": "", "name": "Long run"}
    strength = {"start_date_local": day_done + "T07:00:00", "type": "WeightTraining", "distance": 0, "moving_time": 2700}
    assert coach.activity_fields(strength)["km"] == ""
    assert coach.activity_line(client.fake.activities(None, None)[0]) == f'{day_done} | Run | 40.0 km | 240 min | avgHR 140 | "Long run"'


def test_sport_validation():
    w = {"date": (date.today() + timedelta(days=1)).isoformat(), "name": "Yoga", "sport": "Yoga", "notes": "x",
         "blocks": [{"steps": [{"minutes": 60, "zone": 1}]}]}
    clean, warn = coach.validate_workouts([w, dict(w, sport="Quidditch")], 0)
    assert len(clean) == 1 and clean[0]["sport"] == "Yoga" and len(warn) >= 1


class FakeCal:
    def __init__(self):
        self.upserts, self.days, self.deleted = [], [], []

    def delete_workout(self, w):
        self.deleted.append((w["date"], w["sport"]))

    def events(self, start, end):
        d = (date.today() + timedelta(days=1)).isoformat()
        return [{"id": "e1", "summary": "Flight to Berlin", "all_day": False, "start": d + "T06:30:00+01:00",
                 "end": d + "T09:00:00+01:00", "coach": False},
                {"id": "c1", "summary": "old workout", "all_day": False, "start": d + "T18:00:00+01:00",
                 "end": d + "T19:00:00+01:00", "coach": True}]

    def upsert_workout(self, w, desc, default_time):
        self.upserts.append((w["date"], w.get("start") or default_time, desc))
        return "id"

    def create_all_day(self, day, title):
        self.days.append((day, title))


def test_calendar_context_privacy_conflicts_and_writeback(client):
    cal = FakeCal()
    main.gcal_factory = lambda s: cal
    assert client.post("/api/sync").json()["calendar"] == 2
    s = db.get_settings()
    lines = coach.calendar_lines(s)
    assert len(lines) == 1 and "busy" in lines[0] and "Berlin" not in lines[0]   # titles hidden by default, own events excluded
    client.put("/api/settings", json={"gcal_share_titles": "yes"})
    assert "Flight to Berlin" in coach.calendar_lines(db.get_settings())[0]

    seen = {}
    main.llm_factory = lambda s: (lambda sys, user: (seen.setdefault("user", user), plan_reply(days=(1, 3)))[1])
    pid = coach_job(client, "coach/weekly")["result"]["proposal_id"]
    assert "CALENDAR" in seen["user"] and "Flight to Berlin" in seen["user"]
    p = client.get("/api/proposals").json()[0]
    assert any("overlaps a calendar event" in w for w in p["warnings"])  # default 07:00 slot collides with 06:30-09:00
    r = client.post(f"/api/proposals/{pid}/approve").json()
    assert r["calendar"] and len(cal.upserts) == 2 and cal.upserts[0][1] == "07:00"
    client.put("/api/settings", json={"half_date": "2027-05-02", "half_name": "City Half"})
    assert client.post("/api/calendar/races").json() == {"created": 1} and cal.days == [("2027-05-02", "City Half")]


def test_gcal_client_http_shapes():
    from app.gcal import GCal, event_id
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(409, json={})
        return httpx.Response(200, json={"id": "x"})

    g = GCal("cal@group.calendar.google.com", lambda: "tok", "Europe/Berlin", httpx.Client(transport=httpx.MockTransport(handler)))
    w = {"date": "2027-01-05", "sport": "Run", "name": "Easy", "blocks": [{"steps": [{"minutes": 45, "zone": 2}]}]}
    g.upsert_workout(w, "desc", "07:00")
    assert [c[0] for c in calls] == ["POST", "PUT"] and calls[1][1].endswith(event_id(w))  # 409 -> update in place
    assert event_id(w) == event_id(dict(w, name="renamed")) and set(event_id(w)) <= set("0123456789abcdefghijklmnopqrstuv")


def test_knowledge_order_personal_before_generic(client):
    upload(client, "Long runs build the base.", name="Generic book", kind="book", text="book text")
    upload(client, "LT2: 172 bpm", name="My lab test", kind="analysis", text="lab text")
    kb = coach.knowledge_block()
    assert kb.index("My lab test") < kb.index("Generic book")
    assert "outrank generic material" in coach.SYSTEM_RULES


def test_login_throttle_and_public_pwa_files(client, monkeypatch):
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", "correct-horse-battery")
    main.FAILS.clear()
    good = ("me", "correct-horse-battery")
    # Exactly the files a browser fetches without credentials to install the app; nothing else answers without the password.
    assert main.PUBLIC_PATHS == {"/manifest.json", "/sw.js", "/icon.svg", "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png",
                                 "/apple-touch-icon.png"}
    for path in main.PUBLIC_PATHS:
        assert client.get(path).status_code == 200, path
    for _ in range(main.MAX_FAILS + 3):
        assert client.get("/api/settings").status_code == 401  # a browser's first request has no credentials
    assert client.get("/api/settings", auth=good).status_code == 200
    visitor = visitors("172.24.0.1")
    for i in range(main.MAX_FAILS):  # the left part of the header is whatever the visitor typed
        visitor.get("/api/settings", auth=("me", "wrong"), headers={"x-forwarded-for": f"10.0.0.{i}, 5.5.5.5"})
    assert visitor.get("/api/settings", auth=good, headers={"x-forwarded-for": "1.2.3.4, 5.5.5.5"}).status_code == 429
    assert visitor.get("/api/settings", auth=good, headers={"x-forwarded-for": "9.9.9.9"}).status_code == 200


def visitors(peer):
    """The app behind uvicorn's own proxy handling with the Dockerfile's trust list, for connections arriving from `peer`."""
    trusted = re.search(r"^ENV FORWARDED_ALLOW_IPS=(\S+)$", (STATIC.parent / "Dockerfile").read_text(), re.M).group(1)
    return TestClient(ProxyHeadersMiddleware(main.app, trusted_hosts=trusted), client=(peer, 50000))


@pytest.mark.parametrize("typed", [lambda i: [("x-forwarded-for", f"203.0.113.{i}")],
                                   lambda i: [("x-forwarded-for", f"203.0.113.{i}"), ("x-forwarded-for", f"198.51.100.{i}")]])
def test_a_visitor_who_reaches_the_app_directly_cannot_choose_the_address_that_is_counted(client, monkeypatch, typed):
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    visitor = visitors("198.51.100.7")
    for i in range(main.MAX_FAILS):
        assert visitor.get("/api/settings", auth=("me", "wrong"), headers=typed(i)).status_code == 401
    assert visitor.get("/api/settings", auth=("me", PASSWORD), headers=typed(99)).status_code == 429
    assert set(main.FAILS) == {"198.51.100.7"}


def test_a_proxy_that_adds_its_own_header_line_is_read_last(client, monkeypatch):
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    visitors("172.24.0.1").get("/api/settings", auth=("me", "wrong"), headers=[("x-forwarded-for", "203.0.113.5"), ("x-forwarded-for", "5.5.5.5")])
    assert set(main.FAILS) == {"5.5.5.5"}


def test_wrong_passwords_from_one_ipv6_network_count_together_and_odd_addresses_stay_short(client, monkeypatch):
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    behind = visitors("172.24.0.1")
    for address in ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", "2001:db8:1:3::1", "::ffff:5.5.5.5", "5.5.5.5", "x" * 5000):
        behind.get("/api/settings", auth=("me", "wrong"), headers={"x-forwarded-for": address})
    assert {k: len(v) for k, v in main.FAILS.items()} == {"2001:db8:1:2::/64": 2, "2001:db8:1:3::/64": 1, "5.5.5.5": 2, "?": 1}


@pytest.mark.parametrize("password", ["pw", " " * 20, "fifteen letters", "change-me-to-a-long-random-passphrase"])
def test_a_short_or_example_password_opens_nothing(client, monkeypatch, password):
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", password)
    r = client.get("/api/settings", auth=("me", password))
    assert r.status_code == 503 and "at least 16 characters" in r.json()["detail"]
    for path in (".env.example", "README.md"):  # the examples people copy
        assert all(main.PLACEHOLDER in example for example in re.findall(r"^COACH_PASSWORD=(\S+)", (STATIC.parent / path).read_text(), re.M))


def test_without_a_password_only_this_machine_is_answered(client):
    for host, status in (("localhost:8000", 200), ("127.0.0.1:8000", 200), ("[::1]:8000", 200), ("192.168.1.20:8000", 403), ("site.example", 403)):
        assert client.get("/api/settings", headers={"host": host}).status_code == status, host
    neighbour = TestClient(main.app, base_url="http://localhost", client=("192.168.1.30", 50000))
    assert neighbour.get("/api/settings").status_code == 403


def test_nothing_that_starts_the_app_trusts_every_proxy():
    for name in ("Dockerfile", "run.sh", "docker-compose.yml", ".env.example"):
        text = (STATIC.parent / name).read_text()
        assert "--forwarded-allow-ips" not in text and not re.search(r"FORWARDED_ALLOW_IPS=.*\*", text), name
    assert "\nENV FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12\n" in (STATIC.parent / "Dockerfile").read_text()


def test_answers_with_data_are_not_stored_and_page_files_are_checked(client):
    assert client.get("/api/settings").headers["cache-control"] == "no-store"
    assert client.get("/app.js").headers["cache-control"] == "no-cache"


def test_the_database_is_readable_by_its_own_account_only(tmp_path):
    db.reset_for_tests(str(tmp_path / "new" / "coach.db"))
    db.get_settings()
    assert [oct(p.stat().st_mode & 0o777) for p in (tmp_path / "new", tmp_path / "new" / "coach.db")] == ["0o700", "0o600"]
    os.chmod(tmp_path / "new" / "coach.db", 0o644)
    db.reset_for_tests(str(tmp_path / "new" / "coach.db"))
    db.get_settings()
    assert (tmp_path / "new" / "coach.db").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_no_schema_pages(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"sec-fetch-site": "cross-site"}, 403),
        ({"sec-fetch-site": "same-site"}, 403),
        ({"origin": "https://elsewhere.example"}, 403),
        ({"sec-fetch-site": "same-origin", "origin": "http://localhost"}, 200),
        ({"origin": "http://localhost"}, 200),
        ({}, 200),
    ],
)
def test_writes_only_from_the_app_itself(client, headers, status):
    assert client.post("/api/feedback", json={"rpe": 5}, headers=headers).status_code == status


def test_reads_are_not_origin_checked(client):
    assert client.get("/", headers={"sec-fetch-site": "cross-site"}).status_code == 200  # following a link in


def test_every_offered_timezone_can_be_saved(client):
    zones = client.get("/api/timezones").json()
    assert "Europe/Vienna" in zones and zones == sorted(zones)
    assert not [z for z in zones if client.put("/api/settings", json={"timezone": z}).status_code != 200]


@pytest.mark.parametrize(
    "bad",
    [{"timezone": "Mars/Base"}, {"daily_time": "6.30"}, {"weekly_day": "someday"}, {"training_time": "soon"}],
)
def test_unusable_schedule_settings_are_not_saved(client, bad):
    before = db.get_settings()
    assert client.put("/api/settings", json=bad).status_code == 400
    assert db.get_settings() == before


NATIVE_CONTROLS = {"half_date": "2026-04-12", "marathon_date": "", "training_time": "07:00", "daily_time": "06:30:00",
                   "weekly_time": "18:45", "gcal_share_titles": "yes", "weekly_km": "42.5", "max_hr": "188",
                   "timezone": "Asia/Kolkata", "language": "Deutsch"}


@pytest.mark.parametrize("day_name", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
def test_what_the_settings_controls_send_is_saved_as_sent(client, day_name):
    sent = db.get_settings() | NATIVE_CONTROLS | {"weekly_day": day_name}
    assert client.put("/api/settings", json=sent).status_code == 200
    assert db.get_settings() == sent


def test_stored_daily_checks_show_their_verdict_apart_from_the_message(client):
    for kind, status, summary in [("daily", "approved", "[REST] Sleep in.\nWalk later."), ("daily", "pending", "[?] No verdict"),
                                  ("daily", "pending", "[REST DAY] Off"), ("error", "error", "Scheduled job failed: [x] boom")]:
        db.q("INSERT INTO proposals(kind, created, status, summary, payload) VALUES(?,?,?,?,'{}')", (kind, db.now_iso(), status, summary))
    got = [(p["kind"], p.get("verdict"), p.get("message"), p["summary"]) for p in client.get("/api/proposals").json()]
    assert got == [("daily", "rest day", "Off", "[REST DAY] Off"),
                   ("daily", "", "No verdict", "[?] No verdict"), ("daily", "rest", "Sleep in.\nWalk later.", "[REST] Sleep in.\nWalk later.")]
    assert client.get("/api/dashboard").json()["latest_daily"]["message"] == "Off"


VERDICT_TAG_SHAPES = re.compile(r"""\\\[|\.upper\(\)\}\]|(?:startsWith|startswith|split|partition|indexOf|find|index)\(\s*['"][\[\]] ?['"]""")


def test_one_function_pair_knows_the_daily_verdict_tag():
    home = inspect.getsource(coach.daily_summary) + inspect.getsource(coach.daily_parts)
    sources = [*Path(coach.__file__).parent.glob("*.py"), STATIC / "app.js", STATIC / "sw.js"]
    elsewhere = [f"{path.name}: {line.strip()}" for path in sources for line in path.read_text().splitlines()
                 if VERDICT_TAG_SHAPES.search(line) and line.strip() not in home]
    assert elsewhere == []
    assert coach.daily_parts(coach.daily_summary("swap", "Bike instead.")) == {"verdict": "swap", "message": "Bike instead."}


@pytest.fixture
def caplog_at_warning(caplog):
    def at_warning():
        caplog.set_level("WARNING")
        return nullcontext(caplog)
    return at_warning


def test_coach_without_a_key_says_what_to_do(client, monkeypatch, caplog_at_warning):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    main.llm_factory = coach.make_llm
    with caplog_at_warning() as logged:
        r = client.post("/api/coach/daily")
    detail = r.json()["detail"]
    assert r.status_code == 400 and detail == "The coach isn't connected to its AI yet. Add the key in Settings → Connections."
    assert "CLAUDE_CODE_OAUTH_TOKEN" in logged.text


def test_newer_plan_version_rule():
    assert "later validity date replaces" in coach.SYSTEM_RULES


def test_claude_api_errors_are_said_plainly(client, monkeypatch):
    import anthropic

    class Unreachable:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))

    monkeypatch.setattr(anthropic, "Anthropic", Unreachable)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    main.llm_factory = coach.make_llm
    job = coach_job(client, "coach/daily")
    assert job["status"] == "error" and job["error"] == errors.COACH_FAILED


# --- Claude subscription through Claude Code ----------------------------------
SUBSCRIPTION_TOKEN = "sk-ant-oat01-subscription-token"


def stream(result="", **fields):
    lines = [{"type": "system", "subtype": "init"},
             dict({"type": "result", "subtype": "success", "is_error": False, "result": result}, **fields)]
    return "\n".join(json.dumps(line) for line in lines) + "\n"


class FakeClaudeCode:
    def __init__(self, stdout="", returncode=0, stderr="", raises=None):
        self.stdout, self.returncode, self.stderr, self.raises = stdout, returncode, stderr, raises
        self.calls = []

    def __call__(self, argv, **kw):
        call = dict(kw, argv=argv)
        prompt_file = Path(argv[argv.index("--system-prompt-file") + 1]) if "--system-prompt-file" in argv else None
        call["system"] = prompt_file.read_text() if prompt_file else None
        self.calls.append(call)
        if self.raises:
            raise self.raises
        import subprocess
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


@pytest.fixture
def subscription(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", SUBSCRIPTION_TOKEN)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(coach.shutil, "which", lambda name: "/usr/local/bin/claude" if name == "claude" else None)

    def install(fake):
        monkeypatch.setattr(coach.subprocess, "run", fake)
        return fake
    return install


def test_weekly_plan_runs_on_the_claude_subscription(client, subscription):
    fake = subscription(FakeClaudeCode(stream(plan_reply())))
    upload(client, "Long runs build the base.", kind="book", name="Book A", text="Chapter 3: the long run")
    client.put("/api/settings", json={"model": "claude-sonnet-5"})

    assert coach_job(client, "coach/weekly")["status"] == "done"
    assert client.get("/api/proposals").json()[0]["summary"] == "Good week"
    call, = fake.calls
    argv = call["argv"]
    assert argv[:2] == ["/usr/local/bin/claude", "-p"]
    for flag, value in [("--input-format", "stream-json"), ("--output-format", "stream-json"), ("--model", "claude-sonnet-5"),
                        ("--effort", "high"), ("--tools", ""), ("--permission-mode", "dontAsk")]:
        assert argv[argv.index(flag) + 1] == value
    assert {"--verbose", "--no-session-persistence", "--strict-mcp-config", "--safe-mode"} <= set(argv)
    assert not any(SUBSCRIPTION_TOKEN in arg for arg in argv)
    assert coach.SYSTEM_RULES in call["system"] and "Long runs build the base." in call["system"]
    assert not any(coach.SYSTEM_RULES in arg for arg in argv)
    env = call["env"]
    assert set(env) == {"PATH", "HOME", "LANG", "CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SUBSCRIPTION_TOKEN and call["cwd"] == env["HOME"]
    assert not Path(env["HOME"]).exists()
    assert call["timeout"] == coach.CLI_TIMEOUT
    message = json.loads(call["input"])
    assert message["type"] == "user" and message["message"]["role"] == "user"
    assert "TASK: Review the past week" in message["message"]["content"][0]["text"]


def test_uploads_reach_claude_code_inside_the_message_not_the_prompt_file(client, subscription):
    fake = subscription(FakeClaudeCode(stream(facts_reply("Week 3 | Mon: easy run 25 min, Zone 2"))))

    r = client.post("/api/docs", data={"kind": "plan", "name": "Plan", "text": "PASTED-SOURCE week 5"},
                    files=[("files", ("p1.png", noisy_png(), "image/png"))])

    assert r.status_code == 200 and "Week 3" in client.get(f"/api/docs/{r.json()['id']}").json()["text"]
    content = json.loads(fake.calls[0]["input"])["message"]["content"]
    assert [b["type"] for b in content] == ["image", "text", "text"] and content[0]["source"]["type"] == "base64"
    assert "PASTED-SOURCE" in content[1]["text"]
    assert fake.calls[0]["system"] == coach.FACT_READER


def test_api_key_saved_in_settings_wins_over_the_subscription(client, subscription, monkeypatch):
    import anthropic
    fake = subscription(FakeClaudeCode(stream("unused")))
    seen = {}

    class Answering:
        def __init__(self, **kw):
            seen["key"] = kw.get("api_key")
            self.messages = self

        def create(self, **kw):
            text = type("Block", (), {"type": "text", "text": "Rest today."})()
            return type("Reply", (), {"stop_reason": "end_turn", "content": [text]})()

    monkeypatch.setattr(anthropic, "Anthropic", Answering)
    client.put("/api/settings", json={"anthropic_api_key": "sk-ant-api-saved"})
    assert coach_job(client, "coach/ask", json={"question": "today?"})["result"]["answer"] == "Rest today." and seen["key"] == "sk-ant-api-saved" and fake.calls == []


def test_subscription_token_wins_over_the_server_api_key(client, subscription, monkeypatch):
    import anthropic
    fake = subscription(FakeClaudeCode(stream("Easy 40 minutes.")))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-server")

    class Refusing:
        def __init__(self, **kw):
            raise AssertionError("the API path must not be built")

    monkeypatch.setattr(anthropic, "Anthropic", Refusing)
    assert coach_job(client, "coach/ask", json={"question": "today?"})["result"]["answer"] == "Easy 40 minutes." and len(fake.calls) == 1


@pytest.mark.parametrize(
    ("fake", "says", "logged"),
    [
        (FakeClaudeCode(stream("Failed to authenticate. API Error: 401", is_error=True), returncode=1), errors.COACH_FAILED, "401"),
        (FakeClaudeCode("", returncode=2, stderr=f"Error: bad token {SUBSCRIPTION_TOKEN}\n"), errors.COACH_FAILED, "status 2"),
        (FakeClaudeCode(raises=__import__("subprocess").TimeoutExpired(["claude"], 1)), "The coach took too long to answer.", ""),
        (FakeClaudeCode(stream("", stop_reason="refusal")), "The coach declined this request.", ""),
        (FakeClaudeCode("not json at all"), errors.COACH_FAILED, "gave no answer"),
        (FakeClaudeCode(stream("half an answ", stop_reason="max_tokens")), "too long and got cut off", ""),
    ],
    ids=["error-result", "non-zero-exit", "timeout", "refusal", "no-result-line", "cut-off"],
)
def test_claude_code_failures_are_said_plainly_and_logged_raw(client, subscription, caplog, fake, says, logged):
    subscription(fake)
    job = coach_job(client, "coach/ask", json={"question": "today?"})
    assert job["status"] == "error" and says in job["error"] and job["result"] is None
    assert logged in caplog.text and SUBSCRIPTION_TOKEN not in job["error"] + caplog.text


def test_message_text_reaches_claude_code_as_plain_text(client, subscription):
    fake = subscription(FakeClaudeCode(stream("ok")))
    coach_job(client, "coach/ask", json={"question": 'see @/some/file and @"/other file"'})
    coach.make_llm(db.get_settings())([{"type": "text", "text": "rules"}], [{"type": "text", "text": "@/from/a/block"}])
    asked, block = (json.loads(call["input"])["message"]["content"][0]["text"] for call in fake.calls)
    assert "@" not in asked + block and "\uff20/some/file" in asked and block == "\uff20/from/a/block"


def test_error_text_is_cut_only_after_the_token_is_removed(client, subscription):
    subscription(FakeClaudeCode(stream("x" * 280 + SUBSCRIPTION_TOKEN, is_error=True), returncode=1))
    assert "sk-ant" not in coach_job(client, "coach/ask", json={"question": "today?"})["error"]


def test_uploads_are_handled_off_the_event_loop():
    assert not inspect.iscoroutinefunction(main.add_doc)


def test_missing_claude_code_says_what_to_install(client, subscription, monkeypatch, caplog_at_warning):
    monkeypatch.setattr(coach.shutil, "which", lambda name: None)
    with caplog_at_warning() as logged:
        r = client.post("/api/coach/ask", json={"question": "today?"})
    assert r.status_code == 400 and r.json()["detail"] == main.AI_MISSING and "Claude Code CLI (claude) is not installed" in logged.text


# --- calendar and watch clients ---------------------------------------------
BASE32HEX = set("0123456789abcdefghijklmnopqrstuv")
EASY = [{"repeat": 1, "steps": [{"label": "Easy", "minutes": 45, "zone": 2}]}]


def day(offset):
    return (date.today() + timedelta(days=offset)).isoformat()


def gcal_with(handler):
    from app.gcal import GCal
    return GCal("cal@group.calendar.google.com", lambda: "tok", "Europe/Berlin", httpx.Client(transport=httpx.MockTransport(handler)))


def test_calendar_event_ids_are_base32hex():
    sent = []

    def handler(req):
        if req.method == "POST":
            sent.append(json.loads(req.content)["id"])
        return httpx.Response(200, json={"id": "x"})

    g = gcal_with(handler)
    g.create_all_day("2027-05-02", "City Half")
    g.upsert_workout({"date": "2027-01-05", "sport": "Run", "name": "Easy", "blocks": EASY}, "desc", "07:00")
    assert len(sent) == 2
    for eid in sent:
        assert 5 <= len(eid) <= 1024 and set(eid) <= BASE32HEX


@pytest.mark.parametrize(("status", "done"), [(204, True), (404, True), (410, True), (500, False)])
def test_calendar_delete_treats_an_already_gone_event_as_done(status, done):
    from app.gcal import GCalError, event_id
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(status)

    w = {"date": "2027-01-05", "sport": "Run"}
    g = gcal_with(handler)
    if done:
        g.delete_workout(w)
    else:
        with pytest.raises(GCalError):
            g.delete_workout(w)
    assert len(calls) == 1 and calls[0][0] == "DELETE" and calls[0][1].endswith(f"/events/{event_id(w)}")


def test_watch_push_and_delete_use_the_same_external_id():
    from app.intervals import BASE, Intervals, external_id, to_event
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, json.loads(req.content)))
        return httpx.Response(200, json=[])

    iv = Intervals("0", "key", httpx.Client(base_url=BASE, transport=httpx.MockTransport(handler)))
    w = {"date": "2027-01-05", "sport": "Ride", "name": "Spin", "blocks": EASY}
    iv.push_events([to_event(w, 1)])
    iv.delete_events([external_id(w)])
    assert calls[1][:2] == ("PUT", "/api/v1/athlete/0/events/bulk-delete")
    assert calls[1][2] == [{"external_id": calls[0][2][0]["external_id"]}]


# --- workout fields ----------------------------------------------------------
def coach_reply(workouts=(), **extra):
    ws = [{"date": day(d), "name": f"{sport} {d}", "sport": sport, "notes": "easy", "blocks": EASY, **(fields[0] if fields else {})}
          for d, sport, *fields in workouts]
    return "```json\n" + json.dumps({"summary": "s", "rationale": "r", "workouts": ws, **extra}) + "\n```"


def propose(client, monkeypatch, kind, reply):
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: reply))
    return coach_job(client, f"coach/{kind}")["result"]["proposal_id"]


def approve(client, pid):
    return client.post(f"/api/proposals/{pid}/approve")


def test_unusable_start_or_duration_falls_back_to_the_defaults(client, monkeypatch):
    cal = FakeCal()
    monkeypatch.setattr(main, "gcal_factory", lambda s: cal)
    client.post("/api/sync")
    pid = propose(client, monkeypatch, "weekly", coach_reply([
        (1, "Run", {"start": "7am", "est_minutes": "long"}),
        (2, "Run", {"start": "18:30:00", "est_minutes": -10}),
        (4, "Run", {"start": "25:00", "est_minutes": "inf"}),
        (5, "Run", {"start": "17:15", "est_minutes": 40}),
        (6, "Run", {"est_minutes": 10**400}),
    ]))
    p = client.get("/api/proposals").json()[0]
    assert p["id"] == pid
    got = {w["date"]: (w.get("start"), w.get("est_minutes")) for w in p["payload"]["workouts"]}
    assert got == {day(1): (None, None), day(2): ("18:30", None), day(4): (None, None), day(5): ("17:15", 40), day(6): (None, None)}
    assert sum("start time" in w for w in p["warnings"]) == 2 and sum("duration" in w for w in p["warnings"]) == 4
    assert approve(client, pid).status_code == 200
    assert [u[1] for u in cal.upserts] == ["07:00", "18:30", "07:00", "17:15", "07:00"]


# --- approving replaces earlier workouts ------------------------------------
def test_approving_a_plan_retires_the_workouts_it_replaces(client, monkeypatch):
    from app.intervals import external_id
    cal = FakeCal()
    monkeypatch.setattr(main, "gcal_factory", lambda s: cal)
    first = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (3, "Run"), (5, "Run"), (10, "Run")]))
    assert approve(client, first).json()["retired"] == 0
    second = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (3, "Ride")]))
    assert approve(client, second).json()["retired"] == 2
    gone = [(day(3), "Run"), (day(5), "Run")]
    assert sorted(cal.deleted) == gone
    assert sorted(client.fake.deleted) == sorted(external_id({"date": d, "sport": s}) for d, s in gone)

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    old = {"workouts": [{"date": day(-1), "sport": "Run"}, {"date": day(2), "sport": "Run"}]}
    db.q("INSERT INTO proposals(kind, created, status, payload) VALUES('weekly', ?, 'approved', ?)", (yesterday, json.dumps(old)))
    late = db.q("INSERT INTO proposals(kind, created, status, payload) VALUES('weekly', ?, 'pending', ?)",
                (yesterday, json.dumps({"workouts": [{"date": day(1), "sport": "Ride", "name": "r", "blocks": EASY}]}))).lastrowid
    cal.deleted.clear()
    assert approve(client, late).json()["retired"] >= 1
    assert (day(2), "Run") in cal.deleted and (day(-1), "Run") not in cal.deleted and (day(10), "Run") not in cal.deleted


@pytest.mark.parametrize(
    ("new_days", "replaced_days"),
    [((1, 3), range(1, 7)), ((0, 3), range(0, 7)), ((1, 7), range(1, 8)), ((), range(0))],
    ids=["start_day_unknown", "starts_today", "starts_tomorrow", "no_workouts"],
)
def test_a_weekly_plan_replaces_only_days_it_covers(client, monkeypatch, new_days, replaced_days):
    cal = FakeCal()
    monkeypatch.setattr(main, "gcal_factory", lambda s: cal)
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(d, "Run") for d in range(9)])))
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(d, "Ride") for d in new_days])))
    assert sorted(cal.deleted) == [(day(d), "Run") for d in replaced_days]


def test_daily_rest_retires_todays_session_and_go_keeps_it(client, monkeypatch):
    from app.intervals import external_id
    cal = FakeCal()
    monkeypatch.setattr(main, "gcal_factory", lambda s: cal)
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(0, "Run"), (2, "Run")])))
    go = propose(client, monkeypatch, "daily", coach_reply(verdict="go", message="fine"))
    assert approve(client, go).json()["retired"] == 0 and cal.deleted == [] and client.fake.deleted == []

    rest = propose(client, monkeypatch, "daily", coach_reply(verdict="rest", message="sleep in"))
    client.fake.fail_deletes = 1
    assert approve(client, rest).status_code == 502
    assert approve(client, rest).json()["retired"] == 1
    assert cal.deleted == [(day(0), "Run")] and client.fake.deleted == [external_id({"date": day(0), "sport": "Run"})]


# --- answering the coach's questions -------------------------------------------
QUESTIONS = ["How did the hill repeats feel?", "Can you run on Friday morning?"]


def statuses():
    return {p["id"]: p["status"] for p in db.rows("SELECT id, status FROM proposals WHERE kind != 'error'")}


def answer(client, pid, answers, change=""):
    return client.post(f"/api/proposals/{pid}/revise", json={"answers": answers, "change": change})


def stored_answers():
    return [(a["proposal_id"], a["question"], a["answer"]) for a in db.rows("SELECT * FROM answers ORDER BY id")]


def test_answers_reach_the_next_proposal_and_supersede_the_old_one(client, monkeypatch):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    prompts = []
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: prompts.append(user) or coach_reply([(2, "Run")])))
    new = finished(client, answer(client, old, ["Heavy legs on the last two", "  "]).json())["result"]["proposal_id"]
    assert statuses() == {old: "superseded", new: "pending"}
    assert stored_answers() == [(old, QUESTIONS[0], "Heavy legs on the last two")]
    data, task = prompts[0].split("\n\nTASK:")
    assert f"Q: {QUESTIONS[0]} A: Heavy legs on the last two" in data.split(coach.ANSWERS_HEADER)[1]
    assert QUESTIONS[1] not in data
    assert f"never one already answered under {coach.ANSWERS_HEADER}" in task
    assert "[superseded]" not in coach.data_block() and "weekly [pending]" in coach.data_block()


def test_questions_are_capped_in_number_and_length(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=["q" * 600] * 12 + [7, " "]))
    assert client.get("/api/proposals").json()[0]["payload"]["questions"] == ["q" * 500] * 10
    old = db.q("INSERT INTO proposals(kind, created, status, payload) VALUES('weekly', ?, 'pending', ?)",
               (db.now_iso(), json.dumps({"workouts": [], "questions": [QUESTIONS[0], {"odd": 1}]}))).lastrowid
    assert [p["payload"]["questions"] for p in client.get("/api/proposals").json()][:2] == [[QUESTIONS[0]], ["q" * 500] * 10]
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(2, "Run")])))
    assert finished(client, answer(client, old, ["Fine"]).json())["status"] == "done" and pid != old
    assert stored_answers() == [(old, QUESTIONS[0], "Fine")]


def test_a_failed_new_proposal_keeps_the_plan_pending_and_its_answers_once(client, monkeypatch):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "no plan today"))
    assert "garbled" in finished(client, answer(client, old, ["Fine", ""]).json())["error"]
    assert statuses() == {old: "pending"} and stored_answers() == [(old, QUESTIONS[0], "Fine")]
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(2, "Run")])))
    new = finished(client, answer(client, old, ["Fine after all", "Yes"]).json())["result"]["proposal_id"]
    assert statuses() == {old: "superseded", new: "pending"}
    assert stored_answers() == [(old, QUESTIONS[0], "Fine after all"), (old, QUESTIONS[1], "Yes")]


def test_replacing_answers_is_all_or_nothing(client, monkeypatch):
    coach.replace_answers(1, ["Q1?", "Q2?"], ["first", "second"])
    stamps = iter([db.now_iso()])
    monkeypatch.setattr(coach.db, "now_iso", lambda: next(stamps))
    with pytest.raises(StopIteration):
        coach.replace_answers(1, ["Q1?", "Q2?"], ["new first", "new second"])
    assert [r["answer"] for r in db.rows("SELECT answer FROM answers WHERE proposal_id=1 ORDER BY id")] == ["first", "second"]


@pytest.mark.parametrize("answers", [["", " "], ["only one"], ["one", "two", "three"], ["a" * 1001, ""]])
def test_answers_must_match_the_questions(client, monkeypatch, answers):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: pytest.fail("no model call")))
    assert answer(client, old, answers).status_code == 422
    assert statuses() == {old: "pending"} and stored_answers() == []


def test_only_a_pending_plan_takes_answers(client, monkeypatch):
    assert answer(client, 99, ["x", "y"]).status_code == 404
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    client.post(f"/api/proposals/{old}/reject")
    assert answer(client, old, ["x", "y"]).status_code == 409
    assert statuses() == {old: "rejected"} and stored_answers() == []


# --- reviewing a plan: only the current one, workout by workout, changes in words --------
def test_a_new_plan_supersedes_older_pending_plans_of_its_kind(client, monkeypatch):
    first = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))
    daily = propose(client, monkeypatch, "daily", coach_reply(verdict="go", message="fine"))
    second = propose(client, monkeypatch, "weekly", coach_reply([(2, "Run")]))
    assert statuses() == {first: "superseded", daily: "pending", second: "pending"}
    later = propose(client, monkeypatch, "daily", coach_reply(verdict="rest", message="sleep"))
    assert statuses() == {first: "superseded", daily: "superseded", second: "pending", later: "pending"}


def test_approving_sends_only_the_ticked_workouts_and_the_coach_sees_the_declines(client, monkeypatch):
    cal = FakeCal()
    monkeypatch.setattr(main, "gcal_factory", lambda s: cal)
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (2, "Ride"), (3, "Run")]))
    shown = client.get(f"/api/proposals/{pid}/preview", params={"skip": [1]}).json()
    assert [(a["op"], a["date"]) for a in shown["actions"]] == [("create", day(1)), ("create", day(3))]

    r = client.post(f"/api/proposals/{pid}/approve", json={"hash": shown["hash"], "declined": [{"index": 1, "reason": "not tomorrow"}]})
    assert r.status_code == 200 and r.json()["pushed"] == 2
    assert [e["start_date_local"][:10] for e in client.fake.pushed] == [day(1), day(3)]
    assert [u[0] for u in cal.upserts] == [day(1), day(3)]
    payload = client.get("/api/proposals").json()[0]["payload"]
    assert [w["date"] for w in payload["workouts"]] == [day(1), day(3)]
    assert [(w["date"], w["reason"]) for w in payload["declined"]] == [(day(2), "not tomorrow")]
    assert f"{day(2)} Ride 2 (Ride): not tomorrow" in coach.data_block().split(coach.DECLINED_HEADER)[1]


def test_unticking_a_day_also_clears_the_earlier_coach_workout_there(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run", {"name": "Old run"}), (2, "Run")])))
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run", {"name": "New run"}), (3, "Run")]))
    old_day_1 = [e["external_id"] for e in client.fake.calendar.values() if e["start_date_local"][:10] == day(1)]
    r = client.post(f"/api/proposals/{pid}/approve", json={"declined": [{"index": 0}]})
    assert r.status_code == 200 and r.json()["retired"] >= 1
    assert old_day_1 and set(old_day_1) <= set(client.fake.deleted)
    assert not [e for e in client.fake.calendar.values() if e["start_date_local"][:10] == day(1)]


def test_a_plan_says_whether_it_can_be_revised(client, monkeypatch):
    weekly = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))
    daily = propose(client, monkeypatch, "daily", coach_reply(verdict="go", message="ok"))
    assert {p["id"]: p["revisable"] for p in client.get("/api/proposals").json()} == {weekly: True, daily: False}
    assert answer(client, daily, [], "later").status_code == 422
    client.post(f"/api/proposals/{weekly}/reject")
    assert client.get("/api/proposals").json()[1]["revisable"] is False


def test_changes_name_what_changed_inside_a_workout_and_keep_same_day_ones_apart():
    easy, hard = [{"repeat": 1, "steps": [{"minutes": 40, "zone": 2}]}], [{"repeat": 1, "steps": [{"minutes": 40, "zone": 4}]}]
    w = lambda d, name, **kw: {"date": day(d), "sport": "Run", "name": name, "est_km": 8, "notes": "", "blocks": easy} | kw
    before = [w(1, "Easy"), w(2, "Tempo"), w(3, "Long run"), w(4, "Shakeout"), w(4, "Shakeout")]
    after = [w(1, "Easy", est_km=10, notes="flat"), w(2, "Intervals", blocks=hard), w(3, "Long run"), w(4, "Shakeout")]
    assert coach.plan_changes(before, after) == [
        f"Changed: Easy, {day(1)} (distance 8 → 10 km, notes)", f"Changed: Tempo → Intervals, {day(2)} (steps)",
        f"Removed: Shakeout, {day(4)}"]
    moved = [w(1, "Easy"), w(5, "Long run", est_km=20)]
    assert coach.plan_changes([w(1, "Long run", est_km=20)], moved) == [f"Moved: Long run, {day(1)} to {day(5)}", f"Added: Easy, {day(1)}"]


@pytest.mark.parametrize("declined", [[{"index": 3}], [{"index": 0, "reason": "x" * (coach.MAX_REASON_CHARS + 1)}]])
def test_a_decline_must_name_a_workout_of_the_plan(client, monkeypatch, declined):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (2, "Run")]))
    assert client.post(f"/api/proposals/{pid}/approve", json={"declined": declined}).status_code == 422
    assert statuses() == {pid: "pending"} and client.fake.pushed == []


def test_a_change_in_words_revises_the_plan_and_says_what_changed(client, monkeypatch):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run", {"name": "Long run"}), (3, "Run", {"name": "Easy"}),
                                                              (4, "Yoga", {"name": "Stretch"})]))
    prompts = []
    revised = coach_reply([(3, "Run", {"name": "Easy"}), (5, "Run", {"name": "Long run"}), (6, "Ride", {"name": "Spin"})])
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: prompts.append(user) or revised))
    job = finished(client, answer(client, old, [], "no long run tomorrow, move it to Sunday").json())
    new = job["result"]["proposal_id"]
    assert statuses() == {old: "superseded", new: "pending"}
    assert client.get("/api/proposals").json()[0]["payload"]["changes"] == [
        f"Moved: Long run, {day(1)} to {day(5)}", f"Added: Spin, {day(6)}", f"Removed: Stretch, {day(4)}"]
    task = prompts[0].split("\n\nTASK:")[1]
    assert "no long run tomorrow, move it to Sunday" in task and f'"date": "{day(4)}"' in task
    assert "Keep everything the athlete did not mention" in task


def test_a_revision_needs_an_answer_or_a_change(client, monkeypatch):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))
    assert answer(client, old, [], "  ").status_code == 422
    assert answer(client, old, [], "x" * 1001).status_code == 422
    daily = propose(client, monkeypatch, "daily", coach_reply(verdict="go", message="fine"))
    assert answer(client, daily, [], "later please").status_code == 422
    assert statuses() == {old: "pending", daily: "pending"}


# --- coach runs in the background ---------------------------------------------
@pytest.fixture
def held_coach(monkeypatch):
    """A coach whose reply waits until the test lets it go."""
    release, calls = threading.Event(), []

    def llm(system, user):
        calls.append(user)
        assert release.wait(10)
        return coach_reply([(1, "Run")])
    monkeypatch.setattr(main, "llm_factory", lambda s: llm)
    yield release, calls
    release.set()


def held_coach_llm(release, calls):
    def llm(system, user):
        calls.append(user)
        assert release.wait(10)
        return coach_reply([(1, "Run")])
    return llm


def test_a_coach_run_answers_at_once_and_is_polled_until_done(client, held_coach):
    release, calls = held_coach
    started = client.post("/api/coach/weekly")
    assert started.status_code == 202 and started.json()["status"] == "running"
    job = started.json()
    assert client.get("/api/jobs").json() == [job] and client.get(f"/api/jobs/{job['id']}").json() == job

    again = client.post("/api/coach/weekly")
    main.job_weekly()
    assert again.json()["id"] == job["id"] and len(calls) == 1

    release.set()
    done = finished(client, job)
    assert done["status"] == "done" and done["error"] is None
    assert client.get("/api/proposals").json()[0]["id"] == done["result"]["proposal_id"]
    assert client.get("/api/jobs").json() == [] and len(calls) == 1


def test_the_same_answers_join_the_run_and_different_ones_are_refused(client, monkeypatch):
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    release = threading.Event()

    def llm(system, user):
        assert release.wait(10)
        return coach_reply([(2, "Run")])
    monkeypatch.setattr(main, "llm_factory", lambda s: llm)
    try:
        first = answer(client, old, ["From the phone", ""]).json()
        assert answer(client, old, ["From the phone", ""]).json()["id"] == first["id"]
        assert answer(client, old, ["From the laptop", ""]).status_code == 409
        assert answer(client, old, ["From the phone", ""], "no hills").status_code == 409
    finally:
        release.set()
    new = finished(client, first)["result"]["proposal_id"]
    assert statuses() == {old: "superseded", new: "pending"} and stored_answers() == [(old, QUESTIONS[0], "From the phone")]


def test_answers_while_another_plan_is_being_made_are_refused_not_joined(client, monkeypatch, held_coach):
    release, calls = held_coach
    old = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    monkeypatch.setattr(main, "llm_factory", lambda s: held_coach_llm(release, calls))
    making = client.post("/api/coach/weekly").json()
    refused = answer(client, old, ["Fine", ""])
    assert refused.status_code == 409 and refused.json()["detail"] == "A plan is being made. Try again when it's ready."
    assert stored_answers() == []
    assert answer(client, old, ["", ""], change="No long run tomorrow").status_code == 409
    release.set()
    current = finished(client, making)["result"]["proposal_id"]

    release.clear()
    answering = answer(client, current, [], change="No long run tomorrow").json()
    assert client.post("/api/coach/weekly").status_code == 409
    release.set()
    assert finished(client, answering)["status"] == "done" and len(calls) == 2


def test_a_second_question_never_gets_the_first_ones_answer(client, monkeypatch):
    release = threading.Event()

    def llm(system, user):
        assert release.wait(10)
        return "About " + user.split("The athlete asks:\n")[1].split("\n", 1)[0]
    monkeypatch.setattr(main, "llm_factory", lambda s: llm)
    first = client.post("/api/coach/ask", json={"question": "Rest tomorrow?"}).json()
    second = client.post("/api/coach/ask", json={"question": "New shoes?"})
    assert second.status_code == 409 and "last question" in second.json()["detail"]
    release.set()
    assert "Rest tomorrow?" in finished(client, first)["result"]["answer"]


def test_a_coach_run_that_fails_with_no_page_open_leaves_a_notice(client, monkeypatch):
    def llm(system, user):
        raise errors.CoachUnavailable("made-up outage")
    monkeypatch.setattr(main, "llm_factory", lambda s: llm)
    assert coach_job(client, "coach/weekly")["status"] == "error"
    assert client.get("/api/dashboard").json()["error"]["summary"] == f"The weekly plan could not be made: {errors.COACH_FAILED}"


@pytest.mark.parametrize("read", [jobs.running, lambda: jobs.get("x")], ids=["running","get"])
def test_job_reads_wait_for_the_job_lock(read):
    with jobs._lock:
        reader = threading.Thread(target=read); reader.start(); reader.join(0.2)
        assert reader.is_alive()
    reader.join(1); assert not reader.is_alive()


def test_a_kind_without_its_own_words_falls_back_the_same_way_when_busy_and_when_failing(client):
    release = threading.Event()
    first = jobs.start("other", "a", lambda: release.wait(10) and {})
    with pytest.raises(jobs.Busy) as busy:
        jobs.start("other", "b", dict)
    release.set()
    while first.status == "running":
        time.sleep(0.01)
    assert str(busy.value) == jobs.words("other").busy == jobs.words("weekly-but-unknown").busy

    def fail():
        raise errors.CoachUnavailable("made-up")
    with pytest.raises(RuntimeError):
        jobs.run("other", fail)
    assert [r["summary"] for r in db.rows("SELECT summary FROM proposals WHERE kind='error'")] == [f"{jobs.words('other').automatic}: {errors.COACH_FAILED}"]


def test_a_lost_job_says_so(client):
    r = client.get("/api/jobs/unknown")
    assert r.status_code == 404 and "Try again" in r.json()["detail"]


def test_scheduled_runs_store_their_plan_or_a_dismissible_error(client, monkeypatch):
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(1, "Run")])))
    main._run(main.job_weekly)
    assert [(p["kind"], p["status"]) for p in client.get("/api/proposals").json()] == [("weekly", "pending")]

    monkeypatch.setattr(main, "intervals_factory", lambda s: None)
    main._run(main.job_daily)
    main._run(main.job_daily)
    error = client.get("/api/dashboard").json()["error"]
    assert error["summary"] == "The automatic daily check could not run: Nothing to fetch yet: connect intervals.icu in Settings → Connections."
    assert [p["kind"] for p in client.get("/api/proposals").json()] == ["weekly"]
    assert client.post(f"/api/proposals/{error['id']}/dismiss").status_code == 200
    assert client.get("/api/dashboard").json()["error"] is None


# --- Today: getting started, today's workout, the week, races, body, feedback, questions ------------
def ready(client, monkeypatch):
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(1, "Run")])))
    client.put("/api/settings", json={"half_date": day(90), "intervals_api_key": "made-up"})
    upload(client, "Zones: easy <143", name="Lab test", text="lab")
    client.post("/api/sync")
    propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))


def test_get_started_steps_come_from_one_setup_status(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    steps = ["watch", "ai", "runs", "plan", "races", "library", "calendar"]
    assert list(client.get("/api/dashboard").json()["setup"]) == steps
    assert client.get("/api/dashboard").json()["setup"] == dict.fromkeys(steps, False)
    client.put("/api/settings", json={"half_date": "soon", "gcal_calendar_id": "made-up@example.com"})
    assert client.get("/api/dashboard").json()["setup"] == dict.fromkeys(steps, False)
    ready(client, monkeypatch)
    client.put("/api/settings", json={"gcal_calendar_id": "made-up@group", "gcal_service_account": '{"type": "service_account"}'})
    assert client.get("/api/dashboard").json()["setup"] == dict.fromkeys(steps, True) == client.get("/api/setup").json()["setup"]


def test_a_failed_fetch_says_what_to_do_in_plain_words(client, monkeypatch):
    monkeypatch.setattr(main, "intervals_factory", lambda s: None)
    r = client.post("/api/sync")
    assert r.status_code == 502 and r.json()["detail"] == "Nothing to fetch yet: connect intervals.icu in Settings → Connections."


def approved_week(client, monkeypatch, workouts, kind="weekly", **extra):
    return approve(client, propose(client, monkeypatch, kind, coach_reply(workouts, **extra)))


def test_planned_workouts_are_what_the_approved_plans_leave_on_the_watch(client, monkeypatch):
    approved_week(client, monkeypatch, [(0, "Run", {"name": "Easy"}), (1, "Run", {"name": "Intervals"}), (2, "Ride")])
    approved_week(client, monkeypatch, [(1, "Run", {"name": "Tempo"}), (3, "Run", {"name": "Long run"})])
    approved_week(client, monkeypatch, [], kind="daily", verdict="rest", message="sleep in")
    planned = coach.planned_workouts(day(0), day(6), db.get_settings())
    assert [(w["date"], w["name"]) for w in planned] == [(day(1), "Tempo"), (day(3), "Long run")]

    approved_week(client, monkeypatch, [(0, "Run", {"name": "Shakeout"})], kind="daily", verdict="swap", message="swap")
    seen = []
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: seen.append(user) or coach_reply(verdict="go", message="ok")))
    coach_job(client, "coach/daily")
    assert "Shakeout" in seen[0].split("TODAY'S PLANNED WORKOUT:")[1].split("\n\n")[0]
    shown = client.get("/api/dashboard").json()
    assert [w["name"] for w in shown["today"]] == ["Shakeout"]
    assert [d["date"] for d in shown["week"]] == [coach.week_start(date.today()).isoformat()] + [
        (coach.week_start(date.today()) + timedelta(days=n)).isoformat() for n in range(1, 7)]


def watch_and_planned(client):
    on_watch = sorted((e["start_date_local"][:10], e["name"]) for e in client.fake.calendar.values() if e["start_date_local"][:10] >= day(0))
    planned = [(w["date"], w["name"]) for w in coach.planned_workouts(day(0), day(14), db.get_settings())]
    return on_watch, planned, [w["name"] for w in client.get("/api/dashboard").json()["today"]]


def test_an_unticked_day_clears_the_earlier_workout_on_today_as_on_the_watch(client, monkeypatch):
    approved_week(client, monkeypatch, [(0, "Ride"), (1, "Run")])
    pid = propose(client, monkeypatch, "weekly", coach_reply([(0, "Run"), (3, "Run")]))
    client.post(f"/api/proposals/{pid}/approve", json={"declined": [{"index": 0}]})
    assert watch_and_planned(client) == ([(day(3), "Run 3")], [(day(3), "Run 3")], [])


def test_a_plan_with_everything_unticked_leaves_nothing_planned(client, monkeypatch):
    approved_week(client, monkeypatch, [(0, "Run"), (2, "Ride")])
    pid = propose(client, monkeypatch, "weekly", coach_reply([(0, "Run"), (2, "Ride")]))
    client.post(f"/api/proposals/{pid}/approve", json={"declined": [{"index": 0}, {"index": 1}]})
    assert watch_and_planned(client) == ([], [], [])


def test_plans_are_replayed_in_the_order_they_were_approved(client, monkeypatch):
    weekly = propose(client, monkeypatch, "weekly", coach_reply([(0, "Run", {"name": "Tempo"})]))
    approved_week(client, monkeypatch, [(0, "Run", {"name": "Shakeout"})], kind="daily", verdict="swap", message="swap")
    approve(client, weekly)
    assert watch_and_planned(client) == ([(day(0), "Tempo")], [(day(0), "Tempo")], ["Tempo"])


def test_the_week_counts_done_and_planned_running(client, monkeypatch):
    client.post("/api/sync")
    approved_week(client, monkeypatch, [(0, "Run", {"est_km": 8})])
    week = client.get("/api/dashboard").json()["week"]
    done_day = (date.today() - timedelta(days=2)).isoformat()
    assert {d["date"]: d["done"] for d in week if d["done"]} == ({done_day: ["Long run"]} if done_day >= week[0]["date"] else {})
    assert {d["date"]: [w["name"] for w in d["workouts"]] for d in week if d["workouts"]} == {day(0): ["Run 0"]}


def test_races_carry_name_date_goal_and_days_to_go(client):
    client.put("/api/settings", json={"half_name": "River Half", "half_date": day(30), "half_goal": "2:00:00", "marathon_date": "soon"})
    assert client.get("/api/dashboard").json()["races"] == [
        {"key": "half", "name": "River Half", "date": day(30), "goal": "2:00:00", "days": 30}]


def test_body_signals_compare_today_with_the_usual(client):
    for n, (hrv, rhr) in enumerate([(60, 50)] * 13 + [(48, 55)]):
        db.q("INSERT INTO wellness(date, data) VALUES(?,?)", (day(n - 13), json.dumps({"id": day(n - 13), "hrv": hrv, "restingHR": rhr, "sleepSecs": 27000})))
    body = {b["key"]: b for b in client.get("/api/dashboard").json()["body"]}
    assert (body["hrv"]["value"], body["hrv"]["note"]) == ("48 ms", "↓12 below usual")
    assert (body["rhr"]["value"], body["rhr"]["note"]) == ("55 bpm", "↑5 above usual")
    assert (body["sleep"]["value"], body["sleep"]["note"]) == ("7.5 h", "normal for you")
    assert client.get("/api/dashboard").json()["avg_weekly_km"] is None


def test_feedback_needs_an_effort_or_a_note_and_the_last_ones_are_shown(client):
    assert client.post("/api/feedback", json={"note": "  "}).status_code == 422
    for rpe, note in [(3, "easy"), (None, "new shoes"), (8, ""), (5, "fine")]:
        assert client.post("/api/feedback", json={"date": day(-1), "rpe": rpe, "note": note}).status_code == 200
    assert [(f["rpe"], f["note"]) for f in client.get("/api/dashboard").json()["feedback"]] == [(5, "fine"), (8, ""), (None, "new shoes")]


def test_ask_refuses_an_empty_question_and_lists_the_last_answers(client, monkeypatch):
    assert client.post("/api/coach/ask", json={"question": " "}).status_code == 422
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "Answer " + user[-3:]))
    for n in range(6):
        coach_job(client, "coach/ask", json={"question": f"Q{n}?"})
    asked = client.get("/api/coach/ask").json()
    assert [a["question"] for a in asked] == ["Q5?", "Q4?", "Q3?", "Q2?", "Q1?"] and set(asked[0]) == {"created", "question", "answer"}


def test_a_fetch_is_remembered_and_saving_settings_keeps_it(client):
    assert client.get("/api/dashboard").json()["last_sync"] is None
    client.post("/api/sync")
    fetched = client.get("/api/dashboard").json()["last_sync"]
    assert fetched[:10] == db.now_iso()[:10]
    assert client.put("/api/settings", json=client.get("/api/settings").json()).status_code == 200
    assert client.get("/api/dashboard").json()["last_sync"] == fetched


def test_a_plan_says_which_days_it_covers_and_whether_it_reached_the_watch(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (6, "Run")]))
    shown, = client.get("/api/proposals").json()
    first, last = coach.covered_days(shown, coach.ZoneInfo(db.get_settings()["timezone"]))
    assert (shown["covers"], shown["sent_to_watch"]) == ([first.isoformat(), last.isoformat()], False)
    approve(client, pid)
    assert client.get("/api/proposals").json()[0]["sent_to_watch"] is True
    today = coach.today_in(db.get_settings()).isoformat()
    assert client.get("/api/setup").json()["date"] == today == client.get("/api/dashboard").json()["date"]
    assert client.get("/api/setup").json()["run_sports"] == ["Run", "TrailRun", "VirtualRun"] == client.get("/api/dashboard").json()["run_sports"]


def test_a_plan_that_wrote_nothing_to_the_watch_is_not_called_sent(client, monkeypatch):
    unticked = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (2, "Ride")]))
    client.post(f"/api/proposals/{unticked}/approve", json={"declined": [{"index": 0}, {"index": 1}]})
    assert client.get("/api/proposals").json()[0]["sent_to_watch"] is False
    late = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (2, "Ride")]))
    monkeypatch.setattr(watch, "today_in", lambda settings: date.today() + timedelta(days=30))
    assert approve(client, late).json()["skipped_past"] == 2
    assert [p["sent_to_watch"] for p in client.get("/api/proposals").json()] == [False, False]


def test_the_app_shell_is_always_checked_for_a_newer_copy(client):
    for path in ("/", "/index.html", "/app.js", "/brand.css", "/sw.js"):
        assert client.get(path).headers["cache-control"] == "no-cache", path


def test_the_plan_page_can_ask_for_one_kind(client, monkeypatch):
    propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))
    propose(client, monkeypatch, "daily", coach_reply(verdict="go", message="fine"))
    assert [p["kind"] for p in client.get("/api/proposals", params={"kind": "weekly"}).json()] == ["weekly"]
    assert [p["kind"] for p in client.get("/api/proposals").json()] == ["daily", "weekly"]


def test_every_today_is_the_athletes_today(client, monkeypatch):
    client.post("/api/sync")
    db.q("INSERT INTO cal_events(id, start, end, summary, all_day, coach) VALUES(?,?,?,?,?,?)",
         ("e1", "2031-03-04T09:00:00", "2031-03-04T10:00:00", "Dentist", 0, 0))
    monkeypatch.setattr(coach, "today_in", lambda settings: date(2031, 3, 3))
    block = coach.data_block()
    assert block.startswith("TODAY: 2031-03-03 (Monday)") and "(none synced)" in block
    assert [e["summary"] for e in coach.calendar_events()] == ["Dentist"]
    client.post("/api/feedback", json={"rpe": 4})
    assert db.rows("SELECT date FROM feedback")[0]["date"] == "2031-03-03"
    sources = "".join(path.read_text() for path in Path(main.__file__).parent.glob("*.py"))
    assert "date.today()" not in sources and "datetime.now()" not in sources and "datetime.now(tz).date()" not in sources


def test_the_coach_is_told_to_avoid_abbreviations(client):
    assert "never use abbreviations like CTL, ATL, TSB or RPE" in coach.SYSTEM_RULES
    db.q("INSERT INTO wellness(date, data) VALUES(?,?)", (day(0), json.dumps({"id": day(0), "ctl": 40, "atl": 44})))
    assert "fitness 40, fatigue 44" in coach.data_block() and "CTL" not in coach.data_block()


# --- uploads -----------------------------------------------------------------
@pytest.mark.parametrize("name", ["IMG_0001.HEIC", "scan.heif"])
def test_heic_photos_ask_for_a_jpeg_or_png(client, name):
    r = client.post("/api/docs", data={"kind": "plan"}, files={"files": (name, b"\x00\x00\x00\x18ftypheic", "image/heic")})
    assert r.status_code == 422 and "JPEG or PNG" in r.json()["detail"]


# --- request gate ------------------------------------------------------------
def test_password_covers_the_app_files_and_no_page_can_be_framed(client, monkeypatch):
    monkeypatch.delenv("COACH_DEV")
    unset = client.get("/app.js")
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    good = ("me", PASSWORD)
    for path in ("/", "/index.html", "/app.js", "/api/settings"):
        assert client.get(path).status_code == 401
        assert client.get(path, auth=good).status_code == 200
    responses = [unset, client.get("/app.js"), client.get("/manifest.json"), client.get("/app.js", auth=good),
                 client.get("/nothing-here", auth=good),
                 client.post("/api/feedback", json={}, auth=good, headers={"origin": "https://elsewhere.example"})]
    monkeypatch.setattr(db, "get_settings", lambda: 1 / 0)
    responses.append(client.get("/api/settings", auth=good))
    assert [r.status_code for r in responses] == [503, 401, 200, 200, 404, 403, 500]
    for r in responses:
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["content-security-policy"] == ("default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; "
                                                       "base-uri 'none'; form-action 'self'")
        assert (r.headers["x-content-type-options"], r.headers["referrer-policy"]) == ("nosniff", "same-origin")


def test_throttle_keeps_only_addresses_with_recent_failures(client, monkeypatch):
    import time
    monkeypatch.delenv("COACH_DEV")
    monkeypatch.setenv("COACH_PASSWORD", PASSWORD)
    main.FAILS["7.7.7.7"] = [time.time() - main.WINDOW - 1]
    client = visitors("172.24.0.1")
    client.get("/api/settings", auth=("me", "wrong"), headers={"x-forwarded-for": "8.8.8.8"})
    assert set(main.FAILS) == {"8.8.8.8"}
    assert client.get("/api/settings", auth=("me", PASSWORD), headers={"x-forwarded-for": "8.8.8.8"}).status_code == 200
    client.get("/api/settings", headers={"x-forwarded-for": "9.9.9.9"})
    client.get("/manifest.json")
    assert main.FAILS == {}


# --- deploy script -----------------------------------------------------------
def _fake_command(path, body):
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("serve", "ok"),
    [
        ({}, True),
        ({"Web": {"box.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8000"}}}}}, True),
        ({"Web": {"box.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}, False),
        ({"Web": {"box.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8000"},
                                                  "/grafana": {"Proxy": "http://127.0.0.1:3000"}}}}}, False),
        ({"Web": {"box.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}, True),
        ({"Services": {"svc:other": {"Web": {"other.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}}}, True),
    ],
)
def test_deploy_stops_when_port_443_already_serves_something_else(tmp_path, serve, ok):
    import shutil
    (tmp_path / "deploy").mkdir()
    shutil.copy(Path(__file__).parent.parent / "deploy" / "deploy.sh", tmp_path / "deploy" / "deploy.sh")
    (tmp_path / ".env").write_text("COACH_PASSWORD=a-long-passphrase\n")
    (tmp_path / "serve.json").write_text(json.dumps(serve))
    log, bin_ = tmp_path / "calls.log", tmp_path / "bin"
    bin_.mkdir()
    _fake_command(bin_ / "sudo", f'echo "sudo $*" >> "{log}"\n'
                                 f'if [ "$*" = "tailscale serve status --json" ]; then cat "{tmp_path / "serve.json"}"; fi\n')
    _fake_command(bin_ / "docker", f'echo "docker $*" >> "{log}"\n')
    _fake_command(bin_ / "curl", "printf 401\n")
    r = subprocess.run(["bash", str(tmp_path / "deploy" / "deploy.sh")], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
    built = "docker compose" in (log.read_text() if log.exists() else "")
    assert (r.returncode == 0, built) == (ok, ok), r.stdout + r.stderr
    if not ok:
        assert "http://127.0.0.1:3000" in r.stdout + r.stderr


def test_deploy_says_why_the_app_refuses_to_open(tmp_path):
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "deploy.sh").write_bytes((STATIC.parent / "deploy" / "deploy.sh").read_bytes())
    (tmp_path / ".env").write_text("COACH_PASSWORD=short\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in {"sudo": "echo '{}'\n", "docker": "", "sleep": "", "curl": 'case "$*" in *http_code*) printf 503;; *) printf "Set COACH_PASSWORD";; esac\n'}.items():
        _fake_command(bin_ / name, body)
    r = subprocess.run(["bash", str(tmp_path / "deploy" / "deploy.sh")], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
    assert r.returncode == 1 and "(HTTP 503): Set COACH_PASSWORD" in r.stdout


# --- app shell -----------------------------------------------------------------
STATIC = Path(__file__).parent.parent / "static"
BRAND = STATIC / "brand.css"
VENDORED = STATIC / "ac-ui"


def page_assets(html):
    return re.findall(r'<(?:link rel="stylesheet"|script type="module") (?:href|src)="(/[^"]+)"', html)


def test_the_manifest_makes_the_app_installable_and_every_file_it_names_is_public(client):
    manifest = json.loads((STATIC / "manifest.json").read_text())
    assert {"name", "short_name", "start_url", "display", "icons"} <= set(manifest) and manifest["display"] == "standalone"
    pngs = {(i["sizes"], i["purpose"]) for i in manifest["icons"] if i["type"] == "image/png"}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= pngs  # Google's recommended install icons
    for icon in manifest["icons"]:
        assert icon["src"] in main.PUBLIC_PATHS and (STATIC / icon["src"].lstrip("/")).exists(), icon["src"]
        if icon["type"] == "image/png":  # the size it says is the size it is
            assert png_size(STATIC / icon["src"].lstrip("/")) == tuple(map(int, icon["sizes"].split("x"))), icon["src"]
    html = (STATIC / "index.html").read_text()
    assert '<link rel="manifest" href="/manifest.json">' in html and '<link rel="apple-touch-icon" href="/apple-touch-icon.png">' in html
    # The home-screen icon of an iPhone: a full square with no transparent pixel, which iOS would show as black corners.
    assert png_size(STATIC / "apple-touch-icon.png") == (180, 180) and png_is_opaque(STATIC / "apple-touch-icon.png")


def png_size(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR", path
    return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])


def png_is_opaque(path):
    """RGB (colour type 2) with no tRNS chunk, which would make one colour transparent."""
    data = path.read_bytes()
    return data[25] == 2 and b"tRNS" not in data


def test_the_service_worker_caches_every_file_the_page_loads(client):
    html = (STATIC / "index.html").read_text()
    fetched = re.findall(r"'(/ac-ui/[^']+\.html)'", (STATIC / "app.js").read_text())
    shell = re.findall(r"'(/[^']*)'", re.search(r"SHELL=\[(.*?)\]", (STATIC / "sw.js").read_text()).group(1))
    assert {"/ac-ui/ac-ui.css", "/ac-ui/ac-ui.js", "/brand.css", "/app.js"} <= set(page_assets(html))
    assert fetched == ["/ac-ui/ac-ui-templates.html"]
    icons = {i["src"] for i in json.loads((STATIC / "manifest.json").read_text())["icons"] if i["type"] == "image/png"}
    linked = set(re.findall(r'<link rel="(?:icon|apple-touch-icon)" href="(/[^"]+)"', html))
    assert linked == {"/icon.svg", "/apple-touch-icon.png"}
    assert set(page_assets(html)) | set(fetched) | {"/", "/manifest.json"} | icons | linked <= set(shell)
    for path in shell:
        assert client.get(path).status_code == 200, path


def test_the_page_keeps_script_and_style_in_files(client):
    html = (STATIC / "index.html").read_text()
    js = (STATIC / "app.js").read_text()
    assert "<template data-ui-template=" in html and "acUi.fill(" in js
    assert "<style" not in html and not re.search(r"\sstyle=|\son[a-z]+=", html)
    assert all("src=" in tag for tag in re.findall(r"<script[^>]*>", html))
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|style=|\.style\b", js)


def test_every_setting_has_one_field_and_the_advanced_ones_are_folded():
    html = (STATIC / "index.html").read_text()
    names = re.findall(r'id="s-\w+" name="(\w+)"', html)
    assert sorted(names) == sorted(db.DEFAULTS)
    advanced = html.split('id="s-advanced"')[1].split("</details>")[0]
    assert set(re.findall(r'name="(\w+)"', advanced)) == {"intervals_athlete_id", "model", "timezone", "daily_time", "weekly_day", "weekly_time"}
    calendar = html.split('id="s-google-calendar"')[1].split("</details>")[0]
    assert set(re.findall(r'name="(\w+)"', calendar)) == {"gcal_calendar_id", "gcal_service_account", "training_time", "gcal_share_titles"}
    assert "every field can stay empty except the time zone, the times under Advanced and the default workout start time under Google Calendar" in html
    assert f'value="{db.DEFAULTS["model"]}"' in html.split('id="s-model"')[1].split("</select>")[0]


def test_rows_use_the_kit_templates_and_keep_no_copy_of_them():
    kit = set(re.findall(r'data-ui-template="(ac_\w+)"', (VENDORED / "ac-ui-templates.html").read_text()))
    own = set(re.findall(r'data-ui-template="(\w+)"', (STATIC / "index.html").read_text()))
    used = set(re.findall(r"acUi\.fill\('(\w+)'", (STATIC / "app.js").read_text()))
    assert {"ac_empty_state", "ac_badge", "ac_notice", "ac_object_card", "ac_card_actions", "ac_button", "ac_text"} <= used
    assert used <= kit | own
    assert not own & kit and not any(name.startswith("ac_") for name in own)
    assert not {"empty", "badge", "question", "document"} & own


COLOUR = re.compile(r"(?<![\w&])#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})\b|\b(?:rgba?|hsla?|hwb|oklch|oklab|lab|lch)\(")


def test_colours_come_from_the_ui_tokens_and_the_brand_file():
    brand = BRAND.read_text()
    assert set(re.findall(r"(--[\w-]+)\s*:", brand)) == {"--ui-accent", "--ui-on-accent"}
    found = []
    for path in sorted(STATIC.rglob("*")):
        if path.suffix not in (".html", ".css", ".js") or path == BRAND or VENDORED in path.parents:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if '<meta name="theme-color"' not in line and COLOUR.search(line):
                found.append(f"{path.name}:{n}: {line.strip()}")
    assert found == []


# --- the watch: preview, backups, restore, import and export -----------------


def watch_view(client):
    return {(e["date"], e["sport"], e["name"], e["description"], e["external_id"]) for e in client.get("/api/watch").json()["events"]}


def preview(client, pid):
    return client.get(f"/api/proposals/{pid}/preview").json()


def ops(plan):
    return sorted((a["op"], a["date"], a["name"]) for a in plan["actions"])


def two_plans(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (3, "Run"), (4, "Run")])))
    client.fake.add(day(1), "Gym", sport="WeightTraining")
    client.fake.add(day(2), "Dentist", category="NOTE")
    client.fake.add(day(6), "Club ride", sport="Ride")
    return propose(client, monkeypatch, "weekly", coach_reply([(1, "Run", {"name": "Tempo"}), (2, "Ride"), (4, "Run")]))


def test_the_preview_is_exactly_what_approving_writes(client, monkeypatch):
    pid = two_plans(client, monkeypatch)
    before = client.get("/api/watch").json()["events"]
    plan = preview(client, pid)

    assert plan["connected"] and ops(plan) == sorted([("replace", day(1), "Tempo"), ("stays", day(1), "Gym"), ("create", day(2), "Ride 2"),
                                                      ("delete", day(3), "Run 3"), ("same", day(4), "Run 4")])
    assert plan["summary"] == {"create": 1, "replace": 1, "delete": 1, "same": 1, "stays": 1, "skipped_past": 0}
    replaced, = [a for a in plan["actions"] if a["op"] == "replace"]
    assert replaced["changed"] == ["name"] and (replaced["before"]["name"], replaced["after"]["name"]) == ("Run 1", "Tempo")
    assert "Dentist" not in json.dumps(plan) and "Club ride" not in json.dumps(plan)

    client.fake.log.clear()
    assert approve(client, pid).status_code == 200
    assert client.fake.log == ["push", "update", "delete"]
    after = watch_view(client)
    for a in plan["actions"]:
        shown = a["after"] or a["before"]
        row = (a["date"], a["sport"], a["name"], shown["description"], shown["external_id"])
        assert (row in after) == (a["op"] != "delete"), a
    assert any(e["category"] == "NOTE" for e in client.fake.calendar.values())

    newest = client.get("/api/watch").json()["backups"][0]
    assert newest["reason"] == f"Before you approved the plan for {clock.span_label(day(1), day(6))}"
    assert watch.backup_events(newest["id"]) == before


def test_approving_with_a_stale_preview_writes_nothing(client, monkeypatch):
    pid = two_plans(client, monkeypatch)
    seen = preview(client, pid)["hash"]
    client.fake.add(day(1), "Swim", sport="Swim")
    client.fake.log.clear()
    backups = len(client.get("/api/watch").json()["backups"])

    r = client.post(f"/api/proposals/{pid}/approve", json={"hash": seen})

    assert r.status_code == 409 and "changed since the preview" in r.json()["detail"]
    assert client.fake.log == [] and len(client.get("/api/watch").json()["backups"]) == backups
    assert client.post(f"/api/proposals/{pid}/approve", json={"hash": preview(client, pid)["hash"]}).status_code == 200


def test_the_backup_comes_before_the_first_write_and_a_failed_backup_stops_it(client, monkeypatch):
    import sqlite3
    real = watch.backup
    monkeypatch.setattr(watch, "backup", lambda events, reason: (client.fake.log.append("backup"), real(events, reason))[1])
    pid = two_plans(client, monkeypatch)
    client.fake.log.clear()
    assert approve(client, pid).status_code == 200
    assert client.fake.log[0] == "backup" and len(client.fake.log) > 1

    def broken(events, reason):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(watch, "backup", broken)
    pid = propose(client, monkeypatch, "weekly", coach_reply([(2, "Run")]))
    client.fake.log.clear()
    r = approve(client, pid)
    assert r.status_code == 502 and "nothing was written" in r.json()["detail"]
    assert client.fake.log == [] and client.get("/api/proposals").json()[0]["status"] == "pending"


def test_a_read_failure_stops_the_write(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(2, "Run")]))
    monkeypatch.setattr(client.fake, "events", lambda o, n: (_ for _ in ()).throw(IntervalsError("intervals.icu 503: busy")))
    assert approve(client, pid).status_code == 502 and client.fake.log == []


def test_restoring_a_backup_returns_the_watch_to_it(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (3, "Run")])))
    client.fake.add(day(5), "Gym", sport="WeightTraining")
    kept = watch_view(client)
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run", {"name": "Tempo"}), (2, "Ride")]))
    approve(client, pid)
    client.fake.add(day(4), "Extra", sport="Swim")
    client.fake.calendar.pop(next(k for k, e in client.fake.calendar.items() if e["name"] == "Gym"))
    backup_id = next(b["id"] for b in client.get("/api/watch").json()["backups"] if b["reason"].startswith("Before you approved the plan for"))

    shown = client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": False}).json()
    assert ops(shown) == sorted([("replace", day(1), "Run 1"), ("delete", day(2), "Ride 2"), ("create", day(3), "Run 3"),
                                 ("delete", day(4), "Extra"), ("create", day(5), "Gym")])
    assert client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": True}).status_code == 400
    assert client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": True, "hash": "stale"}).status_code == 409
    done = client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": True, "hash": shown["hash"]}).json()

    assert done["applied"] and (done["created"], done["replaced"], done["deleted"]) == (2, 1, 2)
    assert watch_view(client) == kept
    restored = datetime.fromisoformat(db.rows("SELECT created FROM watch_backups WHERE id=?", (backup_id,))[0]["created"]).astimezone(
        ZoneInfo(db.get_settings()["timezone"]))
    assert client.get("/api/watch").json()["backups"][0]["reason"] == \
        f"Before you restored the backup of {clock.day_label(restored.date().isoformat())}, {restored:%H:%M}"
    assert client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": False}).json()["summary"]["same"] == 3
    assert client.post("/api/watch/backups/999/restore", json={"apply": False}).status_code == 404


def test_importing_an_export_returns_the_watch_to_it_and_never_touches_history(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (3, "Run")])))
    client.fake.add(day(2), "Gym", sport="WeightTraining")
    client.fake.add(day(-3), "Done long ago")
    r = client.get("/api/watch/export")
    assert r.headers["content-disposition"].startswith("attachment;") and r.headers["content-type"] == "application/json"
    exported = r.json()
    assert (exported["format"], exported["version"], len(exported["events"])) == ("coach-watch-export", 1, 3)
    kept = watch_view(client)
    exported["events"].append(dict(exported["events"][0], id=None, external_id=None, start_date_local=f"{day(-1)}T00:00:00", name="Past"))
    for e in list(client.fake.calendar.values()):
        if e["name"] == "Gym":
            e["name"] = "Yoga"
        elif e["name"] == "Run 3":
            del client.fake.calendar[e["id"]]
    client.fake.add(day(4), "Extra", sport="Swim")

    def post(**form):
        return client.post("/api/watch/import", data=form, files={"file": ("w.json", json.dumps(exported).encode(), "application/json")})

    shown = post(apply="false").json()
    assert ops(shown) == sorted([("same", day(1), "Run 1"), ("replace", day(2), "Gym"), ("create", day(3), "Run 3"), ("delete", day(4), "Extra")])
    assert post(apply="true", hash="stale").status_code == 409 and client.fake.calendar
    assert post(apply="true", hash=shown["hash"]).json()["applied"]
    assert watch_view(client) == kept
    assert {e["name"] for e in client.fake.calendar.values() if e["start_date_local"] < day(0)} == {"Done long ago"}
    assert client.get("/api/watch").json()["backups"][0]["reason"] == "Before you imported a file"


def export_with(events=None, **envelope):
    event = {"category": "WORKOUT", "start_date_local": f"{day(1)}T00:00:00", "type": "Run", "name": "Easy", "description": "- 45m Z2 HR\n"}
    doc = {"format": "coach-watch-export", "version": 1, "first_day": day(0), "last_day": day(watch.WINDOW_DAYS),
           "events": [event] if events is None else events} | envelope
    return json.dumps({k: v for k, v in doc.items() if v is not None}).encode()


EASY_EVENT = {"category": "WORKOUT", "start_date_local": "2027-01-05T00:00:00", "type": "Run", "name": "Easy", "description": ""}


@pytest.mark.parametrize(
    ("data", "says"),
    [
        (b"x" * (watch.MAX_IMPORT_BYTES + 1), "1 MB"),
        (b"not json", "not a JSON"),
        (export_with(format="something-else"), "not a coach watch export"),
        (export_with(version=2), "version"),
        (export_with([EASY_EVENT] * (watch.MAX_IMPORT_EVENTS + 1)), "too many"),
        (export_with([dict(EASY_EVENT, start_date_local="2027-02-30T00:00:00")]), "date"),
        (export_with([dict(EASY_EVENT, start_date_local=20270105)]), "date"),
        (export_with([dict(EASY_EVENT, category="NOTE")]), "workout"),
        (export_with([dict(EASY_EVENT, name=["Easy"])]), "name"),
        (export_with([dict(EASY_EVENT, name="x" * 10_000)]), "name"),
        (export_with([dict(EASY_EVENT, id="12")]), "id"),
        (export_with(["Easy"]), "event 1"),
        (export_with([dict(EASY_EVENT, external_id="coach-a")] * 2), "same external_id twice"),
        (export_with([dict(EASY_EVENT, id=5), dict(EASY_EVENT, id=5, name="Other")]), "same id twice"),
        (export_with(first_day=None), "first_day"),
        (export_with(last_day="soon"), "last_day"),
        (export_with(first_day=day(9), last_day=day(2)), "first_day"),
    ],
    ids=["oversize", "not-json", "wrong-format", "wrong-version", "too-many", "impossible-date", "date-not-text",
         "not-a-workout", "name-not-text", "name-too-long", "id-not-a-number", "event-not-an-object", "same-external-id", "same-id",
         "no-first-day", "bad-last-day", "days-reversed"],
)
def test_an_unusable_import_is_refused(client, data, says):
    r = client.post("/api/watch/import", data={"apply": "true", "hash": "x"}, files={"file": ("w.json", data, "application/json")})
    assert r.status_code == 422 and says in r.json()["detail"], r.json()
    assert client.fake.log == [] and client.get("/api/watch").json()["backups"] == []


def test_an_import_keeps_only_known_fields():
    parsed = watch.parse_import(export_with([dict(EASY_EVENT, secret="x", workout_doc={"steps": []}, external_id="coach-2027-01-05-Run")]))
    event, = parsed["events"]
    assert (parsed["first_day"], parsed["last_day"]) == (day(0), day(watch.WINDOW_DAYS))
    assert "secret" not in event and "workout_doc" not in event
    assert (event["date"], event["sport"], event["source"], event["external_id"]) == ("2027-01-05", "Run", "coach", "coach-2027-01-05-Run")


def old(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def test_backups_are_kept_seven_days(client):
    for age in (9, 8, 6):
        watch.backup([], "before something")
        db.q("UPDATE watch_backups SET created=? WHERE id=(SELECT max(id) FROM watch_backups)", (old(age),))
    watch.backup([], "before today")
    assert [b["reason"] for b in client.get("/api/watch").json()["backups"]] == ["before today", "before something"]
    db.q("UPDATE watch_backups SET created=?", (old(8),))
    with TestClient(main.app):
        pass
    assert [r["reason"] for r in db.rows("SELECT * FROM watch_backups")] == ["before today"]


def test_the_newest_backup_is_kept_however_old(client):
    watch.backup([], "before the only change")
    db.q("UPDATE watch_backups SET created=?", (old(30),))
    watch.purge()
    assert [b["reason"] for b in client.get("/api/watch").json()["backups"]] == ["before the only change"]


def test_each_backup_lists_its_changes_against_the_one_before(client):
    def ev(offset, name, ext=None, description=""):
        return watch.normalise({"id": hash((offset, name)) % 10_000, "category": "WORKOUT", "start_date_local": f"{day(offset)}T00:00:00",
                                "type": "Run", "name": name, "description": description, "external_id": ext})

    easy, long_run = ev(1, "Easy run", "coach-1"), ev(5, "Long run", "coach-5")
    watch.backup([easy, long_run], "Before you approved the plan for 1–7 Dec")
    watch.backup([dict(easy, name="Easy jog", description="- 30m Z1 HR\n"), ev(3, "Tempo intervals", "coach-3"),
                  ev(4, "Hills", "coach-4")], "before approving plan #2")
    watch.backup([dict(easy, name="Easy jog", description="- 30m Z1 HR\n"), ev(3, "Tempo intervals", "coach-3"),
                  ev(4, "Hills", "coach-4")], "before import")

    newest, middle, first = client.get("/api/watch").json()["backups"]
    shown = {n: clock.day_label(day(n)) for n in range(6)}
    assert (newest["summary"], newest["lines"]) == ("No change", [])
    assert middle["summary"] == "2 added · 1 removed · 1 changed"
    assert middle["lines"] == [f"Changed {shown[1]}: Easy jog (name, description)", f"Added {shown[3]}: Tempo intervals",
                               f"Added {shown[4]}: Hills", f"Removed {shown[5]}: Long run"]
    assert (first["summary"], first["lines"]) == ("2 workouts", [])
    assert set(first) == {"id", "created", "reason", "summary", "lines"}


def test_without_the_watch_the_endpoints_say_so(client, monkeypatch):
    monkeypatch.setattr(main, "intervals_factory", lambda s: None)
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")]))
    assert client.get("/api/watch").json() == {"connected": False}
    assert preview(client, pid) == {"connected": False}
    assert client.get("/api/watch/export").status_code == 400
    assert client.post("/api/watch/import", data={"apply": "false"}, files={"file": ("w.json", export_with(), "application/json")}).status_code == 400
    backup_id = watch.backup([], "before something")
    assert client.post(f"/api/watch/backups/{backup_id}/restore", json={"apply": False}).status_code == 400
    assert client.get(f"/api/watch/backups/{backup_id}/export").json()["events"] == []


def test_a_backup_can_be_downloaded(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")])))
    approve(client, propose(client, monkeypatch, "weekly", coach_reply([(1, "Run"), (2, "Run")])))
    newest = client.get("/api/watch").json()["backups"][0]
    r = client.get(f"/api/watch/backups/{newest['id']}/export")
    assert r.headers["content-disposition"].startswith("attachment;")
    assert [e["name"] for e in r.json()["events"]] == ["Run 1"] and r.json()["format"] == "coach-watch-export"
    assert watch.parse_import(r.content)["events"] == watch.backup_events(newest["id"])
    assert client.get("/api/watch/backups/999/export").status_code == 404


def test_only_the_watch_module_writes_to_the_watch():
    import ast
    writes = {"push_events", "delete_events", "update_event"}
    found = [f"{path.name}:{node.lineno}" for path in sorted(Path(watch.__file__).parent.glob("*.py")) if path.name != "watch.py"
             for node in ast.walk(ast.parse(path.read_text()))
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in writes]
    assert found == []
    tree = ast.parse(Path(watch.__file__).read_text())
    callers = {fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
               for node in ast.walk(fn) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in writes}
    assert callers == {"_apply"}
    lock_holder, = [fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) and fn.name == "apply"]
    assert "APPLY_LOCK.acquire" in ast.unparse(lock_holder) and "_apply(" in ast.unparse(lock_holder)
    assert [fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) and "_apply(" in ast.unparse(fn.body)] == ["apply"]


def test_watch_client_reads_updates_and_deletes_by_id():
    from app.intervals import BASE, Intervals
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, dict(req.url.params), json.loads(req.content) if req.content else None))
        return httpx.Response(200, json=[])

    iv = Intervals("i42", "key", httpx.Client(base_url=BASE, transport=httpx.MockTransport(handler)))
    iv.events("2027-01-01", "2027-07-20")
    iv.update_event(7, {"name": "Easy"})
    iv.delete_events(ids=[7, 8])
    assert calls == [("GET", "/api/v1/athlete/i42/events", {"oldest": "2027-01-01", "newest": "2027-07-20"}, None),
                     ("PUT", "/api/v1/athlete/i42/events/7", {}, {"name": "Easy"}),
                     ("PUT", "/api/v1/athlete/i42/events/bulk-delete", {}, [{"id": 7}, {"id": 8}])]


def test_the_window_starts_on_the_athletes_today_not_the_servers(client, monkeypatch):
    late = datetime.now(timezone.utc).replace(hour=23, minute=30)
    utc_day, berlin_day = late.date().isoformat(), (late.date() + timedelta(days=1)).isoformat()

    class LateEvening(datetime):
        @classmethod
        def now(cls, tz=None):
            return late.astimezone(tz)

    monkeypatch.setattr(coach, "datetime", LateEvening)
    client.put("/api/settings", json={"timezone": "Europe/Berlin"})
    client.fake.add(utc_day, "Done yesterday")
    client.fake.add(berlin_day, "Today")
    shown = client.get("/api/watch").json()
    assert shown["first_day"] == berlin_day and [e["name"] for e in shown["events"]] == ["Today"]
    empty = watch.backup([], "before something")
    plan = client.post(f"/api/watch/backups/{empty}/restore", json={"apply": False}).json()
    assert ops(plan) == [("delete", berlin_day, "Today")]


def test_an_older_backup_restores_only_the_days_it_covers(client):
    six_days_ago = watch.backup([], "before something")
    db.q("UPDATE watch_backups SET first_day=?, last_day=? WHERE id=?", (day(-6), day(-6 + watch.WINDOW_DAYS), six_days_ago))
    client.fake.add(day(2), "Inside")
    client.fake.add(day(watch.WINDOW_DAYS - 2), "Planned far ahead")
    plan = client.post(f"/api/watch/backups/{six_days_ago}/restore", json={"apply": False}).json()
    assert ops(plan) == [("delete", day(2), "Inside")]


def test_an_old_export_never_touches_days_after_its_last_day(client):
    client.fake.add(day(2), "Inside")
    client.fake.add(day(5), "After the file")
    data = export_with([], first_day=day(-10), last_day=day(3))
    shown = client.post("/api/watch/import", data={"apply": "false"}, files={"file": ("w.json", data, "application/json")}).json()
    assert ops(shown) == [("delete", day(2), "Inside")]


@pytest.mark.parametrize("answer", [None, {"error": "busy"}, ["not an event"]], ids=["nothing", "an-object", "not-events"])
def test_an_unreadable_watch_calendar_writes_nothing(client, monkeypatch, answer):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(2, "Run")]))
    monkeypatch.setattr(client.fake, "events", lambda o, n: answer)
    r = approve(client, pid)
    assert r.status_code == 502 and "could not read the watch calendar" in r.json()["detail"]
    assert client.get("/api/watch").status_code == 502 and client.fake.log == [] and db.rows("SELECT * FROM watch_backups") == []


def test_past_workouts_of_a_pending_plan_are_not_sent_to_the_watch(client, monkeypatch):
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    payload = {"workouts": [{"date": day(d), "sport": "Run", "name": f"Run {d}", "blocks": EASY} for d in (-2, -1, 1)]}
    pid = db.q("INSERT INTO proposals(kind, created, status, payload) VALUES('weekly', ?, 'pending', ?)", (yesterday, json.dumps(payload))).lastrowid
    plan = preview(client, pid)
    assert ops(plan) == [("create", day(1), "Run 1")] and plan["summary"]["skipped_past"] == 2
    r = approve(client, pid).json()
    assert (r["watch_written"], r["skipped_past"], r["pushed"], r["watch"]) == (1, 2, 3, True)
    assert [e["name"] for e in client.fake.calendar.values()] == ["Run 1"]


def test_two_writes_at_once_take_turns(client):
    import threading
    import time
    gate, first_push = threading.Event(), threading.Event()
    real_push = client.fake.push_events

    def slow_push(events):
        first_push.set()
        gate.wait(5)
        return real_push(events)

    client.fake.push_events = slow_push
    gym = watch.normalise({"category": "WORKOUT", "start_date_local": f"{day(2)}T00:00:00", "type": "WeightTraining", "name": "Gym"})
    make_plan = watch.restorer([gym], day(0), day(watch.WINDOW_DAYS))
    seen = watch.preview(client.fake, make_plan)["hash"]
    results = []

    def run():
        try:
            results.append(watch.apply(client.fake, make_plan, "before import", seen)["created"])
        except watch.CalendarChanged as e:
            results.append(str(e))

    threads = [threading.Thread(target=run) for _ in range(2)]
    threads[0].start()
    first_push.wait(5)
    threads[1].start()
    time.sleep(0.2)
    assert client.fake.log.count("push") == 0 and len(results) == 0
    gate.set()
    for t in threads:
        t.join(5)
    assert sorted(map(str, results)) == ["1", "The watch calendar changed since the preview. Nothing was written; look at the new preview."]
    assert [e["name"] for e in client.fake.calendar.values()] == ["Gym"] and len(db.rows("SELECT * FROM watch_backups")) == 1


def test_a_write_that_cannot_get_its_turn_says_so(client, monkeypatch):
    monkeypatch.setattr(watch, "APPLY_WAIT_SECONDS", 0.05)
    make_plan = watch.restorer([], day(0), day(watch.WINDOW_DAYS))
    with watch.APPLY_LOCK:
        with pytest.raises(watch.WatchError, match="Another change to the watch is still running"):
            watch.apply(client.fake, make_plan, "before import")
    assert client.fake.log == []


def coach_ids_of_another_day(fake, updates):
    written = fake.pushed + [event for _, event in updates]
    return [e for e in written if (e.get("external_id") or "").startswith("coach-") and e["external_id"][6:16] != e["start_date_local"][:10]]


def test_a_dragged_coach_workout_is_imported_and_restored_as_the_users_own(client, monkeypatch):
    updates = []
    real_update = client.fake.update_event
    monkeypatch.setattr(client.fake, "update_event", lambda i, e: (updates.append((i, e)), real_update(i, e))[1])
    dragged = client.fake.add(day(3), "Easy run", external_id=f"coach-{day(1)}-Run")
    exported = client.get("/api/watch/export").content
    snapshot = watch.backup(watch.read_calendar(client.fake), "before something")
    del client.fake.calendar[dragged]
    client.fake.add(day(1), "Easy run", external_id=f"coach-{day(1)}-Run")

    def post(**form):
        return client.post("/api/watch/import", data=form, files={"file": ("w.json", exported, "application/json")})

    shown = post(apply="false").json()
    assert shown["summary"]["moved_ids_dropped"] == 1
    assert ops(shown) == [("create", day(3), "Easy run"), ("delete", day(1), "Easy run")]
    created, = [a for a in shown["actions"] if a["op"] == "create"]
    assert created["after"]["source"] == "other" and "external_id" not in created["payload"]
    assert post(apply="true", hash=shown["hash"]).json()["applied"]
    assert [(e["start_date_local"][:10], e["external_id"]) for e in client.fake.calendar.values()] == [(day(3), None)]

    client.fake.calendar.clear()
    plan = client.post(f"/api/watch/backups/{snapshot}/restore", json={"apply": False}).json()
    client.post(f"/api/watch/backups/{snapshot}/restore", json={"apply": True, "hash": plan["hash"]})
    assert [(e["start_date_local"][:10], e["external_id"]) for e in client.fake.calendar.values()] == [(day(3), None)]
    assert coach_ids_of_another_day(client.fake, updates) == []


# --- next step, covered days, plain errors, kept answers, double-booked days ------------
def test_today_names_one_next_step_a_waiting_plan_first(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert client.get("/api/dashboard").json()["next_step"] == {"step": "watch"} == client.get("/api/setup").json()["next_step"]
    client.put("/api/settings", json={"half_date": day(90)})
    assert client.get("/api/setup").json()["next_step"] == {"step": "watch"}

    ready(client, monkeypatch)
    waiting = client.get("/api/proposals?kind=weekly").json()[0]
    assert client.get("/api/dashboard").json()["next_step"] == {"step": "review", "covers": waiting["covers"]}
    approve(client, waiting["id"])
    assert client.get("/api/dashboard").json()["next_step"] is None


def test_the_optional_steps_are_listed_but_never_the_next_step(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    basics = client.get("/api/setup").json()
    assert basics["optional_steps"] == ["races", "library"] and basics["next_step"] == {"step": "watch"}
    assert not basics["setup"]["races"] and not basics["setup"]["library"]
    ready(client, monkeypatch)
    client.put("/api/settings", json={"half_date": "", "marathon_date": ""})
    db.q("DELETE FROM documents")
    waiting = client.get("/api/proposals?kind=weekly").json()[0]
    approve(client, waiting["id"])
    basics = client.get("/api/setup").json()
    assert (basics["setup"]["races"], basics["setup"]["library"]) == (False, False)
    assert basics["next_step"] is None


def test_the_week_says_which_days_an_approved_plan_covers(client, monkeypatch):
    assert not any(d["covered"] for d in client.get("/api/dashboard").json()["week"])
    approved_week(client, monkeypatch, [(1, "Run"), (3, "Run")])
    week = client.get("/api/dashboard").json()["week"]
    first, last = json.loads(db.rows("SELECT payload FROM proposals")[0]["payload"])["coverage"]
    assert (first, last) == (day(1), day(6))
    assert [d["date"] for d in week if d["covered"]] == [d["date"] for d in week if first <= d["date"] <= last]
    assert not next(d for d in week if d["date"] == day(0))["covered"]


@pytest.mark.parametrize(("raised", "shown"), [
    ("intervals.icu 503: <html>Service Unavailable</html>", "intervals.icu did not answer. Try again in a few minutes."),
    ("intervals.icu 401: {\"error\": \"bad key\"}", "intervals.icu refused the API key. Check it in Settings → Connections."),
    ("intervals.icu could not be reached: [Errno 61] Connection refused", "intervals.icu did not answer. Try again in a few minutes."),
], ids=["5xx", "bad-key", "unreachable"])
def test_a_failed_fetch_shows_plain_words_and_logs_the_raw_text(client, monkeypatch, caplog, raised, shown):
    monkeypatch.setattr(client.fake, "activities", lambda o, n: (_ for _ in ()).throw(IntervalsError(raised)))
    r = client.post("/api/sync")
    assert r.status_code == 502 and r.json()["detail"] == shown
    assert raised in caplog.text


def test_a_lost_connection_to_intervals_is_a_plain_failure_not_a_crash(client, monkeypatch):
    from app.intervals import BASE, Intervals

    def handler(req):
        raise httpx.ConnectError("[Errno 61] Connection refused")
    iv = Intervals("0", "made-up", httpx.Client(base_url=BASE, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(main, "intervals_factory", lambda s: iv)
    for r in (client.post("/api/sync"), client.get("/api/watch")):
        assert r.status_code == 502 and r.json()["detail"] == "intervals.icu did not answer. Try again in a few minutes."


def test_a_garbled_coach_reply_is_said_plainly(client, monkeypatch):
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "no plan today"))
    job = coach_job(client, "coach/weekly")
    assert job["error"] == "The coach's answer came back garbled. Try again."
    assert client.get("/api/dashboard").json()["error"]["summary"] == "The weekly plan could not be made: The coach's answer came back garbled. Try again."


# Monday 21 Dec 2026, 18:00 in Europe/Berlin (the default zone): the scheduled runs below are worked out from it.
MONDAY_EVENING = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)


def frozen(monkeypatch, instant=MONDAY_EVENING):
    monkeypatch.setattr(jobs, "_now", lambda: instant)


def plainly(text):
    """What the athlete reads: the no-break joins of dates shown as plain spaces."""
    return text.replace(clock.NO_BREAK, " ").replace(clock.JOIN, "")


def test_a_later_success_clears_the_old_failure_notice(client, monkeypatch):
    frozen(monkeypatch)
    monkeypatch.setattr(client.fake, "activities", lambda o, n: (_ for _ in ()).throw(IntervalsError("intervals.icu 503: down")))
    main._run(main.job_daily)
    error = client.get("/api/dashboard").json()["error"]
    assert error["summary"] == "The automatic daily check could not run: intervals.icu did not answer. It will try again tomorrow at 06:30."
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(1, "Run")])))
    coach_job(client, "coach/weekly")
    assert client.get("/api/dashboard").json()["error"]["id"] == error["id"]

    monkeypatch.setattr(client.fake, "activities", FakeIntervals().activities)
    assert client.post("/api/sync").status_code == 200
    assert client.get("/api/dashboard").json()["error"] is None


def test_a_successful_run_clears_failures_of_its_own_kind_only(client, monkeypatch):
    def broken(system, user):
        raise errors.CoachUnavailable("made-up outage")
    monkeypatch.setattr(main, "llm_factory", lambda s: broken)
    coach_job(client, "coach/weekly")
    coach_job(client, "coach/daily")
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply(verdict="go", message="ok")))
    coach_job(client, "coach/daily")
    assert client.get("/api/dashboard").json()["error"]["summary"] == f"The weekly plan could not be made: {errors.COACH_FAILED}"


def test_the_volume_warning_names_the_real_limit():
    workouts = [{"date": day(d), "name": "Run", "sport": "Run", "est_km": 16, "blocks": EASY} for d in (1, 3, 5)]
    _, warnings = coach.validate_workouts(workouts, 39)
    volume, = [w for w in warnings if "above your recent" in w]
    assert volume.startswith("This week plans about 48 km, more than 15% above your recent 39 km a week.")


def test_answers_typed_on_a_plan_are_kept_when_it_is_approved(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    assert client.post(f"/api/proposals/{pid}/approve", json={"answers": ["Fine"]}).status_code == 422
    assert client.post(f"/api/proposals/{pid}/approve", json={"answers": ["Saturday works.", " "]}).status_code == 200
    assert stored_answers() == [(pid, QUESTIONS[0], "Saturday works.")]
    prompts = []
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: prompts.append(user) or coach_reply([(2, "Run")])))
    coach_job(client, "coach/weekly")
    assert f"Q: {QUESTIONS[0]} A: Saturday works." in prompts[0].split(coach.ANSWERS_HEADER)[1]


def test_a_double_booked_day_can_lose_the_athletes_own_workout_on_request(client, monkeypatch):
    pid = two_plans(client, monkeypatch)
    client.fake.add(day(3), "Swim club", sport="Swim")
    client.fake.add(day(1), "Old coach ride", sport="Ride", external_id="coach-from-elsewhere")
    ids = {e["name"]: k for k, e in client.fake.calendar.items()}
    gym, ride, swim, coach_ride = ids["Gym"], ids["Club ride"], ids["Swim club"], ids["Old coach ride"]
    asked_for = [gym, ride, swim, coach_ride]
    kept = client.get(f"/api/proposals/{pid}/preview").json()
    asked = client.get(f"/api/proposals/{pid}/preview", params={"remove": asked_for}).json()
    assert ("stays", day(1), "Gym") in ops(kept) and ("delete", day(1), "Gym") in ops(asked)
    assert ("stays", day(3), "Swim club") in ops(asked) and ("stays", day(1), "Old coach ride") in ops(asked)
    assert "Club ride" not in json.dumps(asked) and asked["hash"] != kept["hash"]

    refused = client.post(f"/api/proposals/{pid}/approve", json={"remove": [gym]})
    assert refused.status_code == 422 and "preview" in refused.json()["detail"]
    assert client.post(f"/api/proposals/{pid}/approve", json={"hash": kept["hash"], "remove": [gym]}).status_code == 409
    assert gym in client.fake.calendar
    done = client.post(f"/api/proposals/{pid}/approve", json={"hash": asked["hash"], "remove": asked_for}).json()
    assert done["removed_own"] == ["Gym"] and done["not_removed"] == []
    assert gym not in client.fake.calendar and {ride, swim, coach_ride} <= set(client.fake.calendar)


def test_a_workout_intervals_did_not_delete_is_reported_and_not_counted(client, monkeypatch):
    pid = two_plans(client, monkeypatch)
    ids = {e["name"]: k for k, e in client.fake.calendar.items()}
    client.fake.ignored_ids |= {ids["Gym"], ids["Run 3"]}
    shown = client.get(f"/api/proposals/{pid}/preview", params={"remove": [ids["Gym"]]}).json()
    done = client.post(f"/api/proposals/{pid}/approve", json={"hash": shown["hash"], "remove": [ids["Gym"]]}).json()
    assert done["removed_own"] == [] and sorted(done["not_removed"]) == ["Gym", "Run 3"] and done["retired"] == 0
    assert {ids["Gym"], ids["Run 3"]} <= set(client.fake.calendar)

    stale = watch.backup([], "before something")
    client.fake.ignored_ids = {ids["Gym"]}
    shown = client.post(f"/api/watch/backups/{stale}/restore", json={"apply": False}).json()
    done = client.post(f"/api/watch/backups/{stale}/restore", json={"apply": True, "hash": shown["hash"]}).json()
    assert done["deleted"] == len(shown["actions"]) - 1 and [a["name"] for a in done["not_removed"]] == ["Gym"]


def test_one_helper_shows_toasts_and_one_function_words_failures():
    js = (STATIC / "app.js").read_text()
    assert js.count("acUi.toast(") == 1 and "function notify(" in js
    sources = {path.name: path.read_text() for path in Path(main.__file__).parent.glob("*.py")}
    assert [name for name, text in sources.items() if "def plain_error" in text] == ["errors.py"]
    assert not [name for name, text in sources.items() if "HTTPException(502, str(e))" in text or "reply could not be used" in text]


def test_phone_rows_are_compact_and_the_keep_toggle_is_a_full_tap_target():
    html, css = (STATIC / "index.html").read_text(), (STATIC / "app.css").read_text()
    assert "ac-table-stack" not in html
    toggle = re.search(r"\.keep-toggle \{([^}]*)\}", css)[1]
    assert "min-height: var(--ui-touch)" in toggle and "min-width: var(--ui-touch)" in toggle


def test_settings_have_one_save_button_and_google_calendar_is_folded():
    html = (STATIC / "index.html").read_text()
    assert html.count("Save settings") == 1
    assert '<details class="ac-group" id="s-google-calendar">' in html


def test_zone_words_carry_the_athletes_own_bpm_when_settings_name_them(client):
    assert coach.zone_ranges("easy <143, steady 144-157, tempo 158-170, hard 171-190") == {
        2: "under 143 bpm", 3: "144–157 bpm", 4: "171–190 bpm"}
    assert coach.zone_ranges("Very easy below 128, easy 129-142") == {1: "under 128 bpm", 2: "129–142 bpm"}
    assert coach.zone_ranges("see my lab test") == {}
    client.put("/api/settings", json={"zones": "easy <143, hard 171-190"})
    zones = client.get("/api/setup").json()["zones"]
    assert zones["2"] == {"word": "easy", "bpm": "under 143 bpm"} and zones["3"] == {"word": "steady", "bpm": None}
    assert client.get("/api/dashboard").json()["zones"] == zones


def test_answers_typed_on_a_declined_plan_are_kept_too(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    assert client.post(f"/api/proposals/{pid}/reject", json={"answers": ["", "Yes, Friday works."]}).status_code == 200
    assert statuses() == {pid: "rejected"} and stored_answers() == [(pid, QUESTIONS[1], "Yes, Friday works.")]
    assert client.post(f"/api/proposals/{pid}/reject").status_code == 200


def unreachable_calendar():
    def handler(req):
        raise httpx.ConnectError("[Errno 61] Connection refused")
    return gcal_with(handler)


def test_a_good_watch_fetch_leaves_a_calendar_failure_until_the_calendar_answers(client, monkeypatch):
    frozen(monkeypatch)
    monkeypatch.setattr(main, "gcal_factory", lambda s: unreachable_calendar())
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(1, "Run")])))
    main._run(main.job_weekly)
    said = "The automatic weekly plan could not run: Google Calendar did not answer. It will try again on Mon 28 Dec at 06:00."
    assert plainly(client.get("/api/dashboard").json()["error"]["summary"]) == said
    r = client.post("/api/sync")
    assert r.status_code == 502 and r.json()["detail"] == "Google Calendar did not answer. Try again in a few minutes."

    monkeypatch.setattr(main, "gcal_factory", lambda s: None)
    assert client.post("/api/sync").status_code == 200
    assert plainly(client.get("/api/dashboard").json()["error"]["summary"]) == said
    monkeypatch.setattr(main, "gcal_factory", lambda s: FakeCal())
    assert client.post("/api/sync").status_code == 200
    assert client.get("/api/dashboard").json()["error"] is None


def test_a_notice_stored_before_keeps_its_sentence_and_can_be_dismissed(client, monkeypatch):
    old = db.q("INSERT INTO proposals(kind, created, status, summary, rationale, payload, warnings) VALUES(?,?,?,?,?,?,?)",
               ("error", db.now_iso(), "error", "The weekly plan could not be made: an older sentence", "", "{}", "[]")).lastrowid
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: coach_reply([(1, "Run")])))
    coach_job(client, "coach/weekly")
    assert client.post("/api/sync").status_code == 200
    assert client.get("/api/dashboard").json()["error"] == {"id": old, "created": db.rows("SELECT created FROM proposals WHERE id=?", (old,))[0]["created"],
                                                         "summary": "The weekly plan could not be made: an older sentence", "retry": None}
    client.post(f"/api/proposals/{old}/dismiss")
    assert client.get("/api/dashboard").json()["error"] is None


def test_declining_with_answers_a_plan_that_no_longer_waits_is_still_ok(client, monkeypatch):
    pid = propose(client, monkeypatch, "weekly", coach_reply([(1, "Run")], questions=QUESTIONS))
    approve(client, pid)
    assert client.post(f"/api/proposals/{pid}/reject", json={"answers": ["Late answer", ""]}).status_code == 200
    assert statuses() == {pid: "approved"} and stored_answers() == []


def test_an_unexpected_server_fault_is_not_blamed_on_the_coach(client, monkeypatch, caplog):
    def broken(system, user):
        raise ValueError("internal detail")
    monkeypatch.setattr(main, "llm_factory", lambda s: broken)
    job = coach_job(client, "coach/ask", json={"question": "today?"})
    assert job["error"] == errors.UNEXPECTED and "internal detail" in caplog.text


def test_a_delete_that_cannot_be_read_back_still_approves_and_says_so(client, monkeypatch):
    pid = two_plans(client, monkeypatch)
    gym = next(k for k, e in client.fake.calendar.items() if e["name"] == "Gym")
    shown = client.get(f"/api/proposals/{pid}/preview", params={"remove": [gym]}).json()
    read = client.fake.events

    def read_until_deleted(*a):
        if "delete" in client.fake.log:
            raise IntervalsError("intervals.icu 503: busy")
        return read(*a)
    monkeypatch.setattr(client.fake, "events", read_until_deleted)
    r = client.post(f"/api/proposals/{pid}/approve", json={"hash": shown["hash"], "remove": [gym]})
    assert r.status_code == 200 and r.json()["unchecked"] is True and r.json()["removed_own"] == []
    assert statuses()[pid] == "approved" and gym not in client.fake.calendar


def test_the_google_key_file_cannot_send_the_sign_in_elsewhere(monkeypatch):
    from google.oauth2 import service_account
    seen = {}
    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", lambda info, scopes: seen.update(info))
    gcal.token_from_service_account({"client_email": "a@example.invalid", "token_uri": "http://127.0.0.1:1/"})
    assert seen["token_uri"] == "https://oauth2.googleapis.com/token"


def test_an_unreadable_service_account_key_is_said_plainly_and_logged_raw(client, monkeypatch, caplog):
    monkeypatch.setattr(main, "gcal_factory", main._gcal)
    key = {"type": "service_account", "client_email": "coach@example.invalid", "private_key": "not a key", "token_uri": "https://example.invalid"}
    db.save_settings({"gcal_service_account": json.dumps(key), "gcal_calendar_id": "made-up@example.invalid"})
    r = client.post("/api/sync")
    assert r.status_code == 502
    assert r.json()["detail"] == "The Google service account key could not be read. Paste the whole key file in Settings → Google Calendar."
    assert "cause:" in caplog.text and "made-up" not in r.json()["detail"]


# --- what a failure notice says and offers ---------------------------------------------------
@pytest.mark.parametrize("advice", [errors.GARBLED, errors.COACH_FAILED, errors.UNEXPECTED,
                                    "intervals.icu did not answer. Try again in a few minutes."])
def test_every_retry_advice_can_be_left_out_of_a_run_that_tries_again_by_itself(advice):
    left = errors.without_retry_advice(advice)
    assert left and left.endswith(".") and "Try again" not in left


def test_an_automatic_failure_says_when_it_tries_again_and_offers_the_retry_that_fits(client, monkeypatch):
    frozen(monkeypatch)
    client.put("/api/settings", json={"daily_time": "07:15", "weekly_day": "sun", "weekly_time": "18:45"})
    working = client.fake.activities
    monkeypatch.setattr(client.fake, "activities", lambda o, n: (_ for _ in ()).throw(IntervalsError("intervals.icu 503: down")))
    main._run(main.job_daily)
    notice = client.get("/api/dashboard").json()["error"]
    assert notice["summary"] == "The automatic daily check could not run: intervals.icu did not answer. It will try again tomorrow at 07:15."
    assert notice["retry"] == "fetch"  # fetching failed, so fetching is what to try again
    client.post(f"/api/proposals/{notice['id']}/dismiss")
    monkeypatch.setattr(client.fake, "activities", working)
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "no json here"))
    main._run(main.job_weekly)
    notice = client.get("/api/dashboard").json()["error"]
    assert plainly(notice["summary"]) == "The automatic weekly plan could not run: The coach's answer came back garbled. It will try again on Sun 27 Dec at 18:45."
    assert notice["retry"] == "weekly"


def test_a_failure_the_athlete_has_to_fix_promises_no_retry_and_a_manual_one_keeps_its_advice(client, monkeypatch):
    monkeypatch.setattr(main, "intervals_factory", lambda s: None)
    main._run(main.job_daily)
    assert "try again" not in client.get("/api/dashboard").json()["error"]["summary"].lower()
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "no json here"))
    job = client.post("/api/coach/daily").json()
    finished(client, job)
    notice = client.get("/api/dashboard").json()["error"]
    assert notice["summary"].endswith("The coach's answer came back garbled. Try again.") and notice["retry"] == "daily"


def test_a_backup_is_described_in_days_and_counts_not_ids_and_symbols():
    shown = lambda text: text.replace(clock.NO_BREAK, " ").replace(clock.JOIN, "")  # what the athlete reads
    assert shown(clock.day_label("2026-12-24")) == "Thu 24 Dec" and shown(clock.day_label("2027-01-03")) == "Sun 3 Jan"
    assert shown(clock.span_label("2026-12-22", "2026-12-27")) == "22–27 Dec"
    assert shown(clock.span_label("2026-12-28", "2027-01-03")) == "28 Dec – 3 Jan"
    assert " " not in clock.day_label("2026-12-24") + clock.span_label("2026-12-28", "2027-01-03")  # never split across lines
    assert watch._count(1, "workout") == "1 workout" and watch._count(0, "workout") == "0 workouts"


def test_the_watch_backup_before_a_daily_change_names_the_daily_change(client, monkeypatch):
    approve(client, propose(client, monkeypatch, "daily", coach_reply([(0, "Run")], verdict="soften", message="Go easier.")))
    assert client.get("/api/watch").json()["backups"][0]["reason"] == "Before you accepted the coach's change for today"


def at_berlin(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Europe/Berlin"))


@pytest.mark.parametrize(("kind", "failed", "seen", "said"), [
    ("daily", "2026-12-21 05:00", "2026-12-21 05:10", "today at 06:30"),      # failed early, read before the daily run
    ("daily", "2026-12-21 06:30", "2026-12-21 18:00", "tomorrow at 06:30"),
    ("daily", "2026-12-20 06:30", "2026-12-21 06:00", "today at 06:30"),      # yesterday's failure, read before today's run
    ("daily", "2026-12-20 06:30", "2026-12-21 07:00", None),                  # that run has happened: nothing sure to say
    ("weekly", "2026-12-21 06:00", "2026-12-21 18:00", "on Mon 28 Dec at 06:00"),
    ("weekly", "2026-12-21 06:00", "2026-12-27 12:00", "tomorrow at 06:00"),
    ("ask", "2026-12-21 06:00", "2026-12-21 07:00", None),                    # no schedule
])
def test_the_next_scheduled_run_is_worked_out_from_when_the_run_failed(client, kind, failed, seen, said):
    got = jobs.next_try(kind, at_berlin(failed), at_berlin(seen))
    assert (plainly(got) if got else got) == said


@pytest.mark.parametrize("day_value", ["MON", "0", "mon,thu", "mon-fri", "*"])
def test_a_schedule_day_the_scheduler_takes_never_breaks_a_failure_notice(client, monkeypatch, day_value):
    frozen(monkeypatch)
    assert client.put("/api/settings", json={"weekly_day": day_value}).status_code == 200
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: "no json here"))
    main._run(main.job_weekly)
    r = client.get("/api/dashboard")
    assert r.status_code == 200 and r.json()["error"]["retry"] == "weekly"
    expected = "It will try again on Mon 28 Dec at 06:00." if day_value == "MON" else errors.GARBLED
    assert plainly(r.json()["error"]["summary"]).endswith(expected)


def test_a_schedule_time_that_cannot_be_read_leaves_the_advice_as_it_was(client, monkeypatch):
    frozen(monkeypatch)
    db.save_settings({"daily_time": "soon"})  # an old stored value the settings form would refuse today
    assert jobs.next_try("daily", MONDAY_EVENING, MONDAY_EVENING) is None
