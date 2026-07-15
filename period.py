"""
Period engine for the reporting web app (standalone, stdlib only).

Three period kinds share one model so week / month / year behave identically:
  - week : Tuesday -> Tuesday (7 days, starts on the Tuesday on/before a date)
  - month: calendar month
  - year : calendar year

A Period has a stable string `key` so it can be stored, linked, and compared:
  - week : the starting Tuesday, ISO date   e.g. "2026-07-07"
  - month: "YYYY-MM"                          e.g. "2026-06"
  - year : "YYYY"                             e.g. "2026"

Bounds are [start, end) with end exclusive. Everything is naive local datetime,
matching how the tracker stores event times.
"""

from datetime import date, datetime, timedelta

KINDS = ("week", "month", "year")
WEEK_END = 1            # Monday=0 ... Tuesday=1 : weeks END on Tuesday


class Period:
    __slots__ = ("kind", "key", "start", "end", "label")

    def __init__(self, kind, key, start, end, label):
        self.kind = kind
        self.key = key
        self.start = start      # datetime, inclusive
        self.end = end          # datetime, exclusive
        self.label = label

    def is_partial(self, now=None):
        """True if this period hasn't finished yet."""
        now = now or datetime.now()
        return self.end > now

    def as_dict(self, now=None):
        return {
            "kind": self.kind, "key": self.key,
            "start": self.start.isoformat(timespec="seconds"),
            "end": self.end.isoformat(timespec="seconds"),
            "label": self.label,
            "partial": self.is_partial(now),
        }


# --- helpers ---------------------------------------------------------------
def _week_end(d):
    """The Tuesday that ends d's week (the first Tuesday on or after d)."""
    return d + timedelta(days=(WEEK_END - d.weekday()) % 7)


def _month_start(d):
    return date(d.year, d.month, 1)


def _next_month(d):
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def _mk(kind, anchor):
    """Build a Period. `anchor` is the ending Tuesday for a week, or any date
    inside the month/year otherwise."""
    if kind == "week":
        end_tue = anchor                    # inclusive last day (a Tuesday)
        s = end_tue - timedelta(days=6)     # week runs Wed..Tue
        e = end_tue + timedelta(days=1)     # exclusive
        key = end_tue.isoformat()
        label = f"Week ending {end_tue:%a %-d %b %Y}"
    elif kind == "month":
        s = date(anchor.year, anchor.month, 1)
        e = _next_month(s)
        key = f"{s.year:04d}-{s.month:02d}"
        label = f"{s:%B %Y}"
    elif kind == "year":
        s = date(anchor.year, 1, 1)
        e = date(anchor.year + 1, 1, 1)
        key = f"{s.year:04d}"
        label = f"{s.year}"
    else:
        raise ValueError(f"unknown period kind: {kind!r}")
    return Period(kind, key,
                  datetime(s.year, s.month, s.day),
                  datetime(e.year, e.month, e.day), label)


# --- public API ------------------------------------------------------------
def containing(kind, when):
    """The period of `kind` that contains datetime/date `when`."""
    d = when.date() if isinstance(when, datetime) else when
    if kind == "week":
        return _mk("week", _week_end(d))
    if kind == "month":
        return _mk("month", _month_start(d))
    if kind == "year":
        return _mk("year", date(d.year, 1, 1))
    raise ValueError(f"unknown period kind: {kind!r}")


def from_key(kind, key):
    """Rebuild a Period from its stored key."""
    if kind == "week":
        y, m, d = (int(x) for x in key.split("-"))
        return _mk("week", _week_end(date(y, m, d)))
    if kind == "month":
        y, m = (int(x) for x in key.split("-"))
        return _mk("month", date(y, m, 1))
    if kind == "year":
        return _mk("year", date(int(key), 1, 1))
    raise ValueError(f"unknown period kind: {kind!r}")


def shift(period, delta):
    """Move `delta` whole periods forward (negative = back)."""
    if period.kind == "week":
        end_tue = date.fromisoformat(period.key)
        return _mk("week", end_tue + timedelta(weeks=delta))
    if period.kind == "month":
        # advance by month arithmetic
        base = period.start.date()
        m = base.month - 1 + delta
        y = base.year + m // 12
        return _mk("month", date(y, m % 12 + 1, 1))
    if period.kind == "year":
        return _mk("year", date(period.start.year + delta, 1, 1))
    raise ValueError(period.kind)


def last_complete(kind, now=None):
    """The most recent period of `kind` that has fully finished."""
    now = now or datetime.now()
    cur = containing(kind, now)
    return shift(cur, -1)


def same_last_year(period):
    """The comparable period one year earlier. For weeks we step back 364 days
    (52 weeks) so the Tuesday alignment is preserved."""
    if period.kind == "week":
        end_tue = date.fromisoformat(period.key)
        return _mk("week", end_tue - timedelta(days=364))
    if period.kind == "month":
        base = period.start.date()
        return _mk("month", date(base.year - 1, base.month, 1))
    if period.kind == "year":
        return _mk("year", date(period.start.year - 1, 1, 1))
    raise ValueError(period.kind)


def trailing(period, n):
    """The `n` complete periods immediately before `period` (oldest first)."""
    return [shift(period, -i) for i in range(n, 0, -1)]


# default trailing-baseline sizes per kind (used when there's no year-old data)
TRAILING_N = {"week": 12, "month": 6, "year": 3}
