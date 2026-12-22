import os
import socket

os.environ["COACH_DEV"] = "1"
os.environ["COACH_NO_SCHEDULER"] = "1"

import httpx
import httpx2
import pytest
import requests
import time_machine
from fastapi.testclient import TestClient

from app import coach, db, main
from app.gcal import GCal
from app.intervals import Intervals
from support import NOW, ClaudeApi, GoogleCalendar, GoogleSignIn, IntervalsIcu, Outside


@pytest.fixture(autouse=True)
def the_time():
    """It stands still at NOW; `the_time.shift(seconds)` lets some pass. The machine keeps its own time zone."""
    with time_machine.travel(NOW.timestamp(), tick=False) as traveller:
        yield traveller


@pytest.fixture(autouse=True)
def outside(monkeypatch):
    """The network. The app's HTTP libraries end at the stand-ins, and this process opens no other connection."""
    world = Outside()

    def ending_at_the_stand_ins(library):  # Google Calendar and intervals.icu use httpx, the Anthropic SDK httpx2
        def handle_request(transport, request):
            try:
                given = world.answer(request.method, str(request.url), request.headers, request.read())
            except httpx.ConnectError as e:
                raise library.ConnectError(str(e), request=request) from None
            return library.Response(given.status_code, headers=given.headers, content=given.content, request=request)

        return handle_request

    def send(adapter, request, **kw):  # the sign-in at Google uses requests
        content = request.body.encode() if isinstance(request.body, str) else request.body
        try:
            given = world.answer(request.method, request.url, request.headers, content)
        except httpx.ConnectError as e:
            raise requests.ConnectionError(str(e), request=request) from None
        answer = requests.Response()
        answer.status_code, answer._content, answer.request, answer.url = given.status_code, given.content, request, request.url
        return answer

    for library in (httpx, httpx2):
        monkeypatch.setattr(library.HTTPTransport, "handle_request", ending_at_the_stand_ins(library))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, lambda self, *a: world.refuse(f"a connection to {a[-1]}"))
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, name, lambda host, *a, **kw: world.refuse(f"a look-up of {host}"))
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    yield world
    assert world.unplanned == []


@pytest.fixture
def client(tmp_path, monkeypatch, outside):
    db.reset_for_tests(str(tmp_path / "t.db"))
    c = TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    c.watch, c.google, c.claude = IntervalsIcu(), GoogleCalendar(), ClaudeApi()
    outside.services |= {service.host: service for service in (c.watch, c.google, c.claude, GoogleSignIn())}
    monkeypatch.setattr(main, "intervals_factory", lambda s: Intervals(s["intervals_athlete_id"], s["intervals_api_key"] or "made-up-key"))
    monkeypatch.setattr(main, "gcal_factory", lambda s: None)
    monkeypatch.setattr(main, "llm_factory", coach.make_llm)
    main.FAILS.clear()
    monkeypatch.setattr(main.jobs, "_jobs", {})
    return c


@pytest.fixture
def with_calendar(monkeypatch):
    monkeypatch.setattr(main, "gcal_factory", lambda s: GCal("cal@group.calendar.google.com", lambda: "made-up-token", s["timezone"]))
