"""Google Calendar via a service account (no expiring user login). Share a calendar with the service
account's e-mail (with the right to change events) and put the calendar ID + the key JSON in Settings.
Uses the Calendar v3 REST API. Idempotent: events get deterministic IDs, so re-approving a plan updates them."""
import hashlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .clock import clock_time
from .intervals import IntegrationError

API = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar"
TOKEN_URI = "https://oauth2.googleapis.com/token"  # always Google's own, whatever the pasted key file says


class GCalError(IntegrationError):
    pass


def token_from_service_account(info):
    from google.auth.exceptions import GoogleAuthError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    try:
        creds = service_account.Credentials.from_service_account_info({**info, "token_uri": TOKEN_URI}, scopes=[SCOPE])
    except Exception as e:
        raise GCalError("The Google service account key could not be read. Paste the whole key file in Settings → Google Calendar.") from e

    def token():
        if not creds.valid:
            try:
                creds.refresh(Request())
            except GoogleAuthError as e:
                if isinstance(e, TransportError) or e.retryable:
                    raise GCalError(f"Google Calendar could not be reached: {e}") from e
                raise GCalError(f"Google Calendar 401: the sign-in was refused: {e}") from e  # a deleted key, a removed account
            except (TypeError, ValueError) as e:  # an answer that is not Google's, such as a network's own sign-in page
                raise GCalError(f"Google Calendar could not be reached: its sign-in gave no readable answer: {e}") from e
        return creds.token
    return token


def _coach_id(*parts):
    """Calendar IDs must be base32hex (0-9, a-v), 5-1024 chars; "coach" and hex digits qualify."""
    return "coach" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:27]


def event_id(workout):
    return _coach_id(workout["date"], workout.get("sport") or "Run")


def workout_minutes(w):
    if w.get("est_minutes"):
        return int(w["est_minutes"])
    total = 0.0
    for b in w.get("blocks", []):
        for st in b["steps"]:
            total += int(b.get("repeat") or 1) * (st.get("minutes") or (st.get("km") or 0) * 6.5)
    return max(int(total), 20)


class GCal:
    def __init__(self, calendar_id, token_fn, tz, http=None):
        self.cid, self.token, self.tz = calendar_id, token_fn, ZoneInfo(tz)
        self.http = http or httpx.Client(timeout=30)

    def _req(self, method, path, accept=(), **kw):
        try:
            r = self.http.request(method, f"{API}/calendars/{self.cid}{path}",
                                  headers={"Authorization": f"Bearer {self.token()}"}, **kw)
        except httpx.TransportError as e:
            raise GCalError(f"Google Calendar could not be reached: {e}") from e
        if r.status_code >= 400 and r.status_code not in accept:
            raise GCalError(f"Google Calendar {r.status_code}: {r.text[:300]}")
        return r

    def events(self, start, end):
        """Normalised events between two datetimes: dicts with start/end (ISO), all_day, summary, coach."""
        out, token = [], None
        while True:
            params = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                      "orderBy": "startTime", "maxResults": 250}
            if token:
                params["pageToken"] = token
            data = self._req("GET", "/events", params=params).json()
            for e in data.get("items", []):
                if e.get("status") == "cancelled":
                    continue
                s, en = e["start"], e["end"]
                out.append({"id": e["id"], "summary": e.get("summary", ""), "all_day": "date" in s,
                            "start": s.get("dateTime") or s["date"], "end": en.get("dateTime") or en["date"],
                            "coach": bool((e.get("extendedProperties") or {}).get("private", {}).get("coach"))})
            token = data.get("nextPageToken")
            if not token:
                return out

    def upsert_workout(self, w, description, default_time):
        at = clock_time(w.get("start") or default_time)
        start = datetime.strptime(w["date"], "%Y-%m-%d").replace(hour=at.hour, minute=at.minute, tzinfo=self.tz)
        end = start + timedelta(minutes=workout_minutes(w))
        body = {"id": event_id(w), "status": "confirmed", "summary": w["name"], "description": description,
                "start": {"dateTime": start.isoformat(), "timeZone": str(self.tz)},
                "end": {"dateTime": end.isoformat(), "timeZone": str(self.tz)},
                "extendedProperties": {"private": {"coach": "1"}}}
        r = self._req("POST", "/events", accept=(409,), json=body)
        if r.status_code == 409:  # already exists (or was deleted earlier, hence "status"): update in place
            r = self._req("PUT", f"/events/{body['id']}", json=body)
        return r.json()["id"]

    def delete_workout(self, w):
        self._req("DELETE", f"/events/{event_id(w)}", accept=(404, 410))

    def create_all_day(self, day, title):
        """For race days etc. Deterministic ID so it is created only once."""
        eid = _coach_id("race-day", day, title)
        nxt = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        body = {"id": eid, "summary": title, "start": {"date": day}, "end": {"date": nxt},
                "extendedProperties": {"private": {"coach": "1"}}}
        r = self._req("POST", "/events", accept=(409,), json=body)
        if r.status_code == 409:
            r = self._req("PUT", f"/events/{eid}", json=body)
        return r.json()["id"]
