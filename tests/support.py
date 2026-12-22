"""Stand-ins for the services the app talks to, and what the tests share.

The stand-ins answer at the network, so the app's own clients build every request. `outside.sent` keeps each one whole,
for the snapshots; a request to a service without a stand-in fails the test.
"""

import base64
import io
import json
import re
import time
from collections import deque
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import httpx

from app import coach, main

# The tests' clock stands still here, a Monday evening, so the days in the snapshots stay true.
NOW = datetime(2026, 12, 21, 18, 0, tzinfo=ZoneInfo("Europe/Berlin"))
TODAY = NOW.date()

PASSWORD = "a made-up passphrase"
API_KEY = "sk-ant-api-made-up"
EASY = [{"repeat": 1, "steps": [{"label": "Easy", "minutes": 45, "zone": 2}]}]


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


# --- the network -------------------------------------------------------------
# Set by the HTTP libraries, and different with each of their versions.
LIBRARY_HEADERS = re.compile(
    r"accept|accept-encoding|connection|content-length|host|user-agent|x-stainless-.*|idempotency-key|x-api-client|x-goog-api-client"
)


class Outside:
    """Every request that leaves the app: `sent` holds "METHOD host/path?query", with the body when there is one."""

    def __init__(self):
        self.services, self.sent, self.headers, self.unplanned = {}, [], [], []

    def refuse(self, what):
        """Kept as well as raised: a library may turn the error into one the app handles."""
        self.unplanned.append(what)
        raise AssertionError(f"nothing stands in for {what}")

    def answer(self, method, url, headers, content):
        parts = urlsplit(url)
        line = f"{method} {parts.netloc}{parts.path}" + (f"?{parts.query}" if parts.query else "")
        body = _body(headers.get("content-type", ""), content)
        self.sent.append(line if body is None else (line, body))
        self.headers.append({k.lower(): v for k, v in headers.items() if not LIBRARY_HEADERS.fullmatch(k.lower())})
        if parts.netloc not in self.services:
            self.refuse(line)
        try:
            return self.services[parts.netloc](method, parts.path, dict(parse_qsl(parts.query)), body)
        except (AssertionError, LookupError, TypeError) as e:  # the stand-in does not know what to answer: a mistake in the test
            self.refuse(f"{line} ({type(e).__name__}: {e})")

    def writes(self, host=""):
        """What was asked to change something, in order; at one service when `host` names it."""
        lines = [(r if isinstance(r, str) else r[0], r) for r in self.sent]
        return [r for line, r in lines if not line.startswith("GET ") and f" {host}" in line]

    def clear(self):
        self.sent.clear()
        self.headers.clear()


def _body(content_type, content):
    if not content:
        return None
    if "json" in content_type:
        return readable(json.loads(content))
    form = dict(parse_qsl(content.decode()))
    if token := form.get("assertion"):  # a signed token: its header and claims, without the signature
        form["assertion"] = [json.loads(base64.urlsafe_b64decode(part + "==")) for part in token.split(".")[:2]]
    return form


def readable(value):
    """The same JSON with a picture described instead of spelled out in base64."""
    if isinstance(value, list):
        return [readable(v) for v in value]
    if not isinstance(value, dict):
        return value
    if value.get("type") == "base64":
        from PIL import Image

        picture = Image.open(io.BytesIO(base64.b64decode(value["data"])))
        return value | {"data": f"<{picture.format} {picture.width}x{picture.height}>"}
    return {k: readable(v) for k, v in value.items()}


def reply(status=200, body=None):
    return httpx.Response(status) if body is None else httpx.Response(status, json=body)


UNREACHABLE = httpx.ConnectError("[Errno 61] Connection refused")


class Service:
    """`instead` maps a request ("GET events") to another answer: a response, an error to raise, or a function giving either."""

    def __init__(self):
        self.instead = {}

    def __call__(self, method, path, query, body):
        name = f"{method} {self.name_of(path)}"
        other = self.instead.get(name)
        if callable(other):
            other = other()
        if isinstance(other, Exception):
            raise other
        if other is not None:
            return httpx.Response(other.status_code, headers=other.headers, content=other.content)
        return self.respond(name, path, query, body)


# --- intervals.icu -----------------------------------------------------------
class IntervalsIcu(Service):
    """Keeps a calendar in memory, as the events endpoints of intervals.icu do."""

    host = "intervals.icu"

    def __init__(self):
        super().__init__()
        self.calendar, self.next_id, self.ignored_ids = {}, 100, set()

    def name_of(self, path):
        return re.sub(r"^/api/v1/athlete/[^/]+/|/\d+$", "", path)

    def add(self, day_, name, sport="Run", external_id=None, category="WORKOUT", description=""):
        self.next_id += 1
        self.calendar[self.next_id] = {
            "id": self.next_id,
            "category": category,
            "start_date_local": f"{day_}T00:00:00",
            "type": sport,
            "name": name,
            "description": description,
            "external_id": external_id,
        }
        return self.next_id

    def respond(self, name, path, query, body):
        if name == "GET activities":
            return reply(
                body=[
                    {
                        "id": "a1",
                        "start_date_local": day(-2) + "T07:00:00",
                        "type": "Run",
                        "distance": 40000,
                        "moving_time": 14400,
                        "average_heartrate": 140,
                        "name": "Long run",
                    }
                ]
            )
        if name == "GET wellness":
            return reply(body=[{"id": day(0), "hrv": 62, "restingHR": 48, "sleepSecs": 27000}])
        if name == "GET events":
            return reply(body=[e for e in self.calendar.values() if query["oldest"] <= e["start_date_local"][:10] <= query["newest"]])
        if name == "POST events/bulk":
            return reply(body=[self._upsert(e) for e in body])
        if name == "PUT events":
            self.calendar[int(path.rsplit("/", 1)[1])].update(body)
            return reply(body={})
        assert name == "PUT events/bulk-delete", name
        for wanted in body:
            for key, e in list(self.calendar.items()):
                if key == wanted.get("id") and key not in self.ignored_ids or e["external_id"] and e["external_id"] == wanted.get("external_id"):
                    del self.calendar[key]
        return reply(body={})

    def _upsert(self, event):
        for e in self.calendar.values():
            if event.get("external_id") and e["external_id"] == event["external_id"]:
                e.update(event)
                return e
        key = self.add(
            event["start_date_local"][:10], event["name"], event["type"], event.get("external_id"), event["category"], event.get("description", "")
        )
        return self.calendar[key]


# --- Google Calendar ---------------------------------------------------------
class GoogleCalendar(Service):
    """A calendar with a flight tomorrow morning and one workout the coach put there earlier. It never gives an id twice, not even
    one of a deleted event: such an event is changed with PUT."""

    host = "www.googleapis.com"

    def __init__(self):
        super().__init__()
        self.there, self.deleted = set(), set()
        self.pages = [
            [
                {
                    "id": "e1",
                    "status": "confirmed",
                    "summary": "Flight to Berlin",
                    "start": {"dateTime": day(1) + "T06:30:00+01:00"},
                    "end": {"dateTime": day(1) + "T09:00:00+01:00"},
                },
                {
                    "id": "c1",
                    "status": "confirmed",
                    "summary": "old workout",
                    "start": {"dateTime": day(1) + "T18:00:00+01:00"},
                    "end": {"dateTime": day(1) + "T19:00:00+01:00"},
                    "extendedProperties": {"private": {"coach": "1"}},
                },
            ]
        ]

    def name_of(self, path):
        return "events" if path.endswith("/events") else "event"

    def respond(self, name, path, query, body):
        if name == "GET events":
            page = int(query.get("pageToken", 0))
            more = {"nextPageToken": str(page + 1)} if page + 1 < len(self.pages) else {}
            return reply(body={"items": self.pages[page]} | more)
        event = body["id"] if body else path.rsplit("/", 1)[1]
        if name == "DELETE event":
            if event not in self.there:
                return reply(410 if event in self.deleted else 404)
            self.there.remove(event)
            self.deleted.add(event)
            return reply(204)
        if name == "POST events" and event in self.there | self.deleted:
            return reply(409, {"error": {"code": 409, "message": "The requested identifier already exists."}})
        self.there.add(event)
        self.deleted.discard(event)
        return reply(body={"id": event})


class GoogleSignIn(Service):
    host = "oauth2.googleapis.com"

    def name_of(self, path):
        return path.strip("/")

    def respond(self, name, path, query, body):
        return reply(body={"access_token": "made-up-google-token", "expires_in": 3600, "token_type": "Bearer"})


# --- Claude ------------------------------------------------------------------
class ClaudeApi(Service):
    """Gives the texts in `replies` one after the other."""

    host = "api.anthropic.com"

    def __init__(self):
        super().__init__()
        self.replies, self.stop_reason = deque(), "end_turn"

    def name_of(self, path):
        return path.removeprefix("/v1/")

    def respond(self, name, path, query, body):
        return reply(
            body={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "stop_reason": self.stop_reason,
                "stop_sequence": None,
                "content": [{"type": "text", "text": self.replies.popleft()}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )


# --- what the coach answers, and the steps the tests share -------------------
def plan_reply(days=(1, 3, 5), km=10):
    ws = [
        {
            "date": day(d),
            "name": f"Run {d}",
            "est_km": km,
            "notes": "easy",
            "blocks": [{"repeat": 1, "steps": [{"label": "Easy", "minutes": 50, "zone": 2}]}],
        }
        for d in days
    ]
    return "```json\n" + json.dumps({"summary": "Good week", "rationale": "per Book A", "workouts": ws}) + "\n```"


def coach_reply(workouts=(), **extra):
    ws = [
        {"date": day(d), "name": f"{sport} {d}", "sport": sport, "notes": "easy", "blocks": EASY, **(fields[0] if fields else {})}
        for d, sport, *fields in workouts
    ]
    return "```json\n" + json.dumps({"summary": "s", "rationale": "r", "workouts": ws, **extra}) + "\n```"


def facts_reply(facts):
    return f"TRAINING FACTS\n{facts}"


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


def upload(client, facts, files=None, **data):
    """Add a document whose model-read facts are `facts`."""
    before = main.llm_factory
    main.llm_factory = lambda s: (lambda system, user: facts_reply(facts))
    try:
        return client.post("/api/docs", data=data, files=files)
    finally:
        main.llm_factory = before


def propose(client, monkeypatch, kind, answer):
    monkeypatch.setattr(main, "llm_factory", lambda s: (lambda system, user: answer))
    return coach_job(client, f"coach/{kind}")["result"]["proposal_id"]


def approve(client, pid):
    return client.post(f"/api/proposals/{pid}/approve")


def claude_answers(client, *replies, key_in_settings=True):
    """From here on the coach is Claude behind an API key, giving these replies."""
    if key_in_settings:
        client.put("/api/settings", json={"anthropic_api_key": API_KEY})
    main.llm_factory = coach.make_llm
    client.claude.replies.extend(replies)


def asked(outside):
    """The messages to Claude. The rest of the request is the same every time, and stated whole in test_services.py."""
    return [r[1]["messages"] for r in outside.sent if r[0] == "POST api.anthropic.com/v1/messages"]
