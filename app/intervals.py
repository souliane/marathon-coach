"""Thin client for intervals.icu (which syncs planned workouts to Garmin Connect / the watch).

API: https://intervals.icu/api/v1 with HTTP Basic auth (user "API_KEY", password = your key).
Endpoint shapes follow the public intervals.icu API docs; verify against your account on first use.
"""
import re

import httpx

BASE = "https://intervals.icu/api/v1"


class IntegrationError(RuntimeError):
    """Base for errors talking to an external service (intervals.icu, Google Calendar)."""


class IntervalsError(IntegrationError):
    pass


class Intervals:
    def __init__(self, athlete_id, api_key, client=None):
        if not api_key:
            raise IntervalsError("intervals.icu API key is not set (Settings).")
        self.aid = athlete_id or "0"
        self.http = client or httpx.Client(base_url=BASE, auth=("API_KEY", api_key), timeout=30)

    def _req(self, method, path, **kw):
        try:
            r = self.http.request(method, f"/athlete/{self.aid}{path}", **kw)
        except httpx.TransportError as e:
            raise IntervalsError(f"intervals.icu could not be reached: {e}") from e
        if r.status_code >= 400:
            raise IntervalsError(f"intervals.icu {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else None

    def activities(self, oldest, newest):
        return self._req("GET", "/activities", params={"oldest": oldest, "newest": newest})

    def wellness(self, oldest, newest):
        return self._req("GET", "/wellness", params={"oldest": oldest, "newest": newest})

    def push_events(self, events):
        """Create/update planned workouts. `external_id` makes re-pushing idempotent (upsert)."""
        return self._req("POST", "/events/bulk", params={"upsert": "true"}, json=events)

    def events(self, oldest, newest):
        return self._req("GET", "/events", params={"oldest": oldest, "newest": newest})

    def update_event(self, event_id, event):
        return self._req("PUT", f"/events/{event_id}", json=event)

    def delete_events(self, external_ids=(), ids=()):
        """Unknown events are ignored; an external id only finds events this API key created."""
        return self._req("PUT", "/events/bulk-delete", json=[{"external_id": x} for x in external_ids] + [{"id": i} for i in ids])


ZONE_LABEL = {1: "Z1", 2: "Z2", 3: "Z3", 4: "Z4", 5: "Z5"}


def _duration(minutes):
    """2.5 -> "2m30s": intervals.icu documents whole minutes and seconds, not decimals, and "m" is minutes there."""
    whole, seconds = divmod(max(1, round(minutes * 60)), 60)
    return (f"{whole}m" if whole else "") + (f"{seconds}s" if seconds else "")


def _plain_notes(text):
    """intervals.icu reads a line that starts with "-" as a step and "5x" as a repeat: written so that they stay text."""
    text = "\n".join(text.strip().splitlines())
    text = re.sub(r"(?m)^(\s*)-(?=\d)", "\\1\u2212", text)  # "-5°C" keeps its minus, as a minus sign
    text = re.sub(r"(?m)^(\s*)-++[^\S\n]*+(?=\S)", r"\1• ", text)
    text = re.sub(r"(\d)[^\S\n]*[xX][^\S\n]*(?=\d)", r"\1 × ", text)
    return re.sub(r"(\d)(?:[xX](?!\w)|[^\S\n][xX](?![\w-]))", r"\1 ×", text)  # not the X of "Zone 2 X-Trainer"


UNIT = r"(?:h|min|minutes?|m|sec|seconds?|s|km|k|mtr|meters?|metres?|mi|miles?|x|%|bpm)"


def _cue(label):
    """The words before a step's length. A number there would be read as the length, so only the words without one stay."""
    label = re.sub(r"(?i)VO2", "VO₂", label or "")  # not a digit that starts a length
    words = re.sub(rf"(?i)(?<!\w)\d[\d.,:]*(?:[\s-]*{UNIT})?(?:/{UNIT})?(?![^\W\d_])", " ", label)
    words = (w.strip("-–/.,:;()") for w in words.split())
    return " ".join(w for w in words if re.search(r"[^\W\d_]", w) and not re.search(r"[\d^<>]", w))


def render_workout(workout):
    """Render our structured workout into intervals.icu workout text (heart-rate zones)."""
    lines = []
    if workout.get("notes"):
        lines.append(_plain_notes(workout["notes"]))
        lines.append("")
    for block in workout.get("blocks", []):
        reps = int(block.get("repeat") or 1)
        if reps > 1:
            lines.append(f"{reps}x")
        for st in block["steps"]:
            if st.get("minutes"):
                dur = _duration(st["minutes"])
            else:
                dur = f"{st['km']:g}km"
            label = _cue(st.get("label"))
            zone = ZONE_LABEL[int(st["zone"])]
            lines.append(f"- {label + ' ' if label else ''}{dur} {zone} HR")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def external_id(workout):
    """One planned workout per day and sport, so a re-push updates it and a delete finds it."""
    return f"coach-{workout['date']}-{workout.get('sport') or 'Run'}"


def to_event(workout, proposal_id):
    return {
        "category": "WORKOUT",
        "start_date_local": f"{workout['date']}T00:00:00",
        "type": workout.get("sport") or "Run",
        "name": workout["name"],
        "description": render_workout(workout),
        "external_id": external_id(workout),
    }
