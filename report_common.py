"""
Shared helpers for the reporting tools (report.py, export_csv.py).

These scripts are deliberately standalone — they do NOT import the tracker
package. They open the tracker's database strictly read-only, so running a
report can never create, modify, or lock out the app's data.
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta

DEFAULT_DB = "issues.db"
INVALID = "Invalid"          # severity used for alerts / false positives


def connect_ro(path):
    """Open the database read-only. Exits with a clear message if missing."""
    if not os.path.exists(path):
        sys.exit(f"Database not found: {path}\n"
                 f"Point --db at your tracker's issues.db.")
    uri = f"file:{os.path.abspath(path)}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError as e:
        sys.exit(f"Could not open {path} read-only: {e}")
    conn.row_factory = sqlite3.Row
    return conn


def add_common_args(parser):
    parser.add_argument("--db", default=DEFAULT_DB,
                        help=f"path to the tracker database (default: {DEFAULT_DB})")
    parser.add_argument("--days", type=int, default=7,
                        help="report on the last N days (default: 7)")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="start date (overrides --days)")
    parser.add_argument("--until", metavar="YYYY-MM-DD",
                        help="end date, inclusive (defaults to now)")


def resolve_period(args):
    """Return (start_dt, end_dt) where end is exclusive."""
    now = datetime.now()
    if args.since:
        try:
            start = datetime.strptime(args.since, "%Y-%m-%d")
        except ValueError:
            sys.exit(f"--since must be YYYY-MM-DD, got {args.since!r}")
    else:
        start = now - timedelta(days=args.days)
    if args.until:
        try:
            end = datetime.strptime(args.until, "%Y-%m-%d") + timedelta(days=1)
        except ValueError:
            sys.exit(f"--until must be YYYY-MM-DD, got {args.until!r}")
    else:
        end = now
    if end <= start:
        sys.exit("End of period is before start — check --since/--until.")
    return start, end


# event time = when the issue happened (event_at), falling back to the logged
# time for any row not yet backfilled. Reports filter and group on THIS, not on
# created_at (which is only when the row was typed in).
_EVENT = "COALESCE(e.event_at, CAST(strftime('%s', e.created_at) AS REAL))"

_QUERY = f"""
    SELECT e.id, e.created_at, {_EVENT} AS event_at,
           c.name  AS client,
           s.name  AS site,
           ic.name AS category,
           si.name AS specific,
           sev.name AS severity,
           e.hardware_replaced, e.front_id, e.front_title, e.comment
    FROM entries e
    LEFT JOIN clients c            ON c.id  = e.client_id
    LEFT JOIN sites s              ON s.id  = e.site_id
    LEFT JOIN issue_categories ic  ON ic.id = e.issue_category_id
    LEFT JOIN specific_issues si   ON si.id = e.specific_issue_id
    LEFT JOIN severities sev       ON sev.id = e.severity_id
    WHERE e.kind = 'ticket'
      AND {_EVENT} >= ? AND {_EVENT} < ?
    ORDER BY event_at
"""


def _has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _parts_by_entry(conn, ids):
    """{entry_id: [{'name','qty'}, ...]} for the given ids. Empty if the
    structured tables don't exist yet (pre-migration databases)."""
    if not ids or not _has_table(conn, "entry_hardware") \
            or not _has_table(conn, "hardware_types"):
        return {}
    q = ("SELECT eh.entry_id, ht.name, eh.qty FROM entry_hardware eh "
         "JOIN hardware_types ht ON ht.id = eh.hardware_type_id "
         f"WHERE eh.entry_id IN ({','.join('?' * len(ids))}) "
         "ORDER BY eh.entry_id, eh.id")
    out = {}
    for eid, name, qty in conn.execute(q, list(ids)):
        out.setdefault(eid, []).append({"name": name, "qty": qty})
    return out


def load_entries(conn, start_dt, end_dt, client=None):
    """Tickets whose event time falls in [start, end) as dicts. Each dict gets
    `event_at` (unix), `event_dt` (datetime), `event_date` (ISO string) and
    `parts` (list of {'name','qty'} from the structured hardware tables).

    If `client` is given (an exact client name), only that client's tickets are
    returned. Tickets with no client set are excluded when a client is
    selected. Passing None (the default) returns every client, unchanged."""
    rows = conn.execute(
        _QUERY, (start_dt.timestamp(), end_dt.timestamp())).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        ev = d.get("event_at")
        d["event_dt"] = datetime.fromtimestamp(ev) if ev is not None else None
        d["event_date"] = (d["event_dt"].isoformat(timespec="seconds")
                           if d["event_dt"] else "")
        out.append(d)
    if client:
        out = [d for d in out if d.get("client") == client]
    parts = _parts_by_entry(conn, [d["id"] for d in out])
    for d in out:
        d["parts"] = parts.get(d["id"], [])
    return out


def list_clients(conn):
    """Distinct client names that have at least one ticket, sorted. Feeds the
    dashboard's client picker."""
    q = ("SELECT DISTINCT c.name FROM entries e "
         "JOIN clients c ON c.id = e.client_id "
         "WHERE e.kind = 'ticket' AND c.name IS NOT NULL "
         "  AND TRIM(c.name) <> '' "
         "ORDER BY c.name COLLATE NOCASE")
    return [r[0] for r in conn.execute(q).fetchall()]


def hardware_totals(entries):
    """Sum quantities per hardware part across a list of loaded entries.
    Returns [(name, total_qty)] sorted by qty desc then name."""
    totals = {}
    for e in entries:
        for p in e.get("parts") or []:
            totals[p["name"]] = totals.get(p["name"], 0) + int(p["qty"])
    return sorted(totals.items(), key=lambda kv: (-kv[1], kv[0].lower()))


def parsed_when(iso):
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
