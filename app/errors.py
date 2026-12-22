"""Every failure the athlete sees passes through plain_error: only words written for them get through, the raw text goes to the log."""
import logging
import re

from .intervals import IntegrationError

SERVICE = re.compile(r"(intervals\.icu|Google Calendar) (?:(\d{3})\b|could not be reached)")
RETRY_ADVICE = re.compile(r" Try again(?: in a few minutes)?\.$")
GARBLED = "The coach's answer came back garbled. Try again."
COACH_FAILED = "The coach could not answer just now. Try again in a few minutes."
UNEXPECTED = "Something went wrong on the server. Try again in a few minutes."


def without_retry_advice(text: str) -> str:
    """The message minus its closing "Try again…" advice, for a run that tries again by itself."""
    return RETRY_ADVICE.sub("", text)


class PlainError(RuntimeError):
    """A failure whose message is already written for the athlete."""


class CoachUnavailable(RuntimeError):
    """Claude could not be reached or did not give a usable answer; the raw reason is for the log only."""


class GarbledReply(ValueError):
    """The coach's reply could not be read as the JSON it was asked for."""


def plain_error(e: Exception) -> str:
    raw = str(e) or type(e).__name__
    plain = _plain(e, raw)
    if plain != raw or e.__cause__:
        logging.warning("Shown as %r: %s%s", plain, raw, f" (cause: {e.__cause__})" if e.__cause__ else "")
    return plain


def _plain(e: Exception, raw: str) -> str:
    if isinstance(e, PlainError):
        return raw
    if isinstance(e, GarbledReply):
        return GARBLED
    if isinstance(e, CoachUnavailable):
        return COACH_FAILED
    if not isinstance(e, IntegrationError):
        return UNEXPECTED
    if not (failed := SERVICE.match(raw)):
        return raw
    service, status = failed[1], int(failed[2] or 503)
    if status >= 500 or status == 429:
        return f"{service} did not answer. Try again in a few minutes."
    if status in (401, 403):
        return f"{service} refused the API key. Check it in Settings → Connections." if service == "intervals.icu" \
            else f"{service} refused the service account. Check it in Settings → Google Calendar."
    return f"{service} refused the request ({status}). Check the connection in Settings."
