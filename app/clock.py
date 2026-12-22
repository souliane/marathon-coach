from datetime import date, datetime, time


def clock_time(text: str) -> time:
    """Read HH:MM or HH:MM:SS; seconds are dropped."""
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time().replace(second=0)
        except (TypeError, ValueError):
            pass
    raise ValueError(f"{text!r} is not a time like 07:30")


# Words that join what they stand between, so a line never breaks inside a date or a span of dates.
NO_BREAK, JOIN = "\u00a0", "\u2060"


def day_label(iso: str) -> str:
    """"Thu 24 Dec", the way the page writes a day, kept on one line."""
    d = date.fromisoformat(iso)
    return f"{d:%a}{NO_BREAK}{d.day}{NO_BREAK}{d:%b}"


def span_label(first: str, last: str) -> str:
    """"22–27 Dec", or "28 Dec – 3 Jan" across a month, kept on one line."""
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day}{JOIN}–{JOIN}{b.day}{NO_BREAK}{b:%b}"
    return f"{a.day}{NO_BREAK}{a:%b}{NO_BREAK}–{NO_BREAK}{b.day}{NO_BREAK}{b:%b}"
