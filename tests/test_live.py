"""An open page hears of every change, and only of changes (app/live.py)."""

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path

from app import coach, db, jobs, live, main

STATIC = Path(main.__file__).parent.parent / "static"


SILENCE = "event: beat\ndata: {}\n\n"  # what the stream says after fifty looks without a change


def listening(story):
    """Runs `story(hears, first)`: `first` is what a page hears on opening, `await hears()` what it hears next."""

    async def told():
        stream = live.news(step=0.001, beat=0.05)

        async def hears():
            said = await anext(stream)
            return json.loads(said.removeprefix("data: ")) if said.startswith("data: ") else said

        assert await hears() == "retry: 2000\n\n"
        await story(hears, await hears())

    asyncio.run(told())


def test_a_page_hears_where_things_stand_and_then_each_change(client):
    async def story(hears, first):
        assert first == {"mark": client.get("/api/setup").json()["mark"], "jobs": []}
        assert await hears() == SILENCE
        client.post("/api/feedback", json={"note": "good legs"})
        second = await hears()
        assert second["mark"] == client.get("/api/setup").json()["mark"] != first["mark"]
        with db.transaction() as c:
            c.execute("INSERT INTO chat(created, question, answer) VALUES('2027-01-04', 'q', 'a')")
        assert (await hears())["mark"] not in (first["mark"], second["mark"])
        assert await hears() == SILENCE

    listening(story)


def test_many_writes_in_a_row_are_told_once(client, monkeypatch):
    async def at_once(read):  # the settings, read in a thread after each change: here each look meets the next write
        return read()

    async def told():
        stream = live.news(step=0)
        await anext(stream), await anext(stream)
        next_word = asyncio.ensure_future(anext(stream))
        for n in range(30):  # a fetch writes row by row: no two looks agree until it is through
            db.q("INSERT INTO wellness(date, data) VALUES(?, '{}')", (f"2026-11-{n + 1:02d}",))
            await asyncio.sleep(0)
            assert not next_word.done()
        assert f"-{db.revision}-" in await next_word

    monkeypatch.setattr(live.asyncio, "to_thread", at_once)
    asyncio.run(told())


def test_a_coach_run_is_told_when_it_starts_and_when_it_ends(client):
    async def story(hears, first):
        job, _ = jobs._claim("weekly", "weekly")
        assert await hears() == {"mark": first["mark"], "jobs": [{"id": job.id, "kind": "weekly", "status": "running"}]}
        job.status = "done"
        assert await hears() == first

    listening(story)


def test_a_new_day_and_another_time_zone_are_changes(client, the_time):
    async def story(hears, first):
        the_time.shift(timedelta(days=1))
        second = await hears()
        assert second["mark"] != first["mark"]
        db.save_settings({"timezone": "Pacific/Kiritimati"})
        assert (await hears())["mark"].endswith(coach.today_in(db.get_settings()).isoformat())

    listening(story)


def test_the_stream_is_sent_as_events_and_needs_the_password(client, monkeypatch):
    async def opened():
        answer = await main.events()
        assert answer.media_type == "text/event-stream"
        assert await anext(answer.body_iterator) == "retry: 2000\n\n"
        assert json.loads((await anext(answer.body_iterator)).removeprefix("data: "))["mark"] == client.get("/api/setup").json()["mark"]

    asyncio.run(opened())
    monkeypatch.setenv("COACH_PASSWORD", "a made-up passphrase")
    assert client.get("/api/events").status_code == 401


def test_a_change_while_the_page_reads_its_setup_is_told_afterwards(client, monkeypatch):
    read, before = db.get_settings, db.revision

    def a_change_right_after():
        settings = read()
        db.save_settings({"weekly_km": "50"})
        return settings

    monkeypatch.setattr(db, "get_settings", a_change_right_after)
    assert client.get("/api/setup").json()["mark"].split("-")[1] == str(before) != str(db.revision)


def page_reads():
    block = re.search(r"const READS = \{(.*?)\};", (STATIC / "app.js").read_text(), re.S)[1]
    return re.findall(r"'(/[^']+)'", block)


def test_what_an_open_page_reads_again_changes_nothing(client):
    """Else each look at the news would be news."""
    client.post("/api/sync")
    before = db.revision
    paths = ["/setup", "/jobs", *page_reads()]
    assert len(paths) > 7
    for path in paths:
        assert client.get(f"/api{path}").status_code == 200, path
    assert db.revision == before
