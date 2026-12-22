"""An open page hears when something changed, whoever changed it, and then reads again what it shows.

One stream of server-sent events for each open page. It carries no data of the athlete, only a mark that is different after
each change (a write to the database, a new day, a restart) and the coach runs that are going.
"""
import asyncio
import json
import uuid
from collections.abc import AsyncIterator

from . import coach, db, jobs

STEP = 0.3  # seconds between two looks; a change is told once two looks agree, so a fetch that writes many rows is told once
BEAT = 15  # seconds of silence before a sign of life, so that no proxy closes the stream and the page notices a dead one
STARTED = uuid.uuid4().hex[:8]


def mark(revision: int, settings: dict) -> str:
    return f"{STARTED}-{revision}-{coach.today_in(settings)}"


async def news(step: float = STEP, beat: float = BEAT) -> AsyncIterator[str]:
    settings, read_at = {}, None
    told = before = None
    silent = 0.0
    yield "retry: 2000\n\n"
    while True:
        if read_at != (revision := db.revision):
            settings, read_at = await asyncio.to_thread(db.get_settings), revision
        now = {"mark": mark(revision, settings), "jobs": [{"id": job.id, "kind": job.kind, "status": job.status} for job in jobs.running()]}
        if now != told and (told is None or now == before):
            told, silent = now, 0.0
            yield f"data: {json.dumps(now)}\n\n"
        elif silent >= beat:
            silent = 0.0
            yield "event: beat\ndata: {}\n\n"
        before = now
        await asyncio.sleep(step)
        silent += step
