#!/usr/bin/env python3
"""
Local web app for the tracker's period reports (standalone, stdlib only).

Serves a live, database-backed dashboard for Week (Tue->Tue), Month and Year
periods, each with a "vs. same period last year" comparison (falling back to a
trailing average until a year of history exists) and an inline-editable manual
summary stored in the database.

Runs on localhost only:
    python3 serve.py --db issues.db
then open http://127.0.0.1:8765 in a browser.

No login; binds to 127.0.0.1 so it is not reachable from the network.
"""

import argparse
import csv
import io
import json
import os
import sqlite3
import socket
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import period as P
import report_common as rc

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = "issues.db"


def _slug(s):
    """Filesystem-safe fragment for download filenames."""
    keep = "".join(ch if (ch.isalnum() or ch in "-_") else "-"
                   for ch in str(s)).strip("-")
    return keep or "client"


# --- data access -----------------------------------------------------------
def open_db(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_notes (
               period_kind TEXT NOT NULL, period_key TEXT NOT NULL,
               note TEXT NOT NULL DEFAULT '', updated_at TEXT,
               PRIMARY KEY (period_kind, period_key))""")
    conn.commit()
    return conn


def _earliest_event(conn):
    row = conn.execute(
        "SELECT MIN(COALESCE(event_at, CAST(strftime('%s', created_at) AS REAL)))"
        " FROM entries WHERE kind='ticket'").fetchone()
    return row[0] if row and row[0] is not None else None


_START_OVERRIDE = None      # set from --start on the command line


_CFG = None
_CFG_TRIED = False


def _load_config():
    """Load the project's single settings module (tracker/config.py, or a
    top-level config.py) by file path — without importing the tracker package."""
    global _CFG, _CFG_TRIED
    if _CFG_TRIED:
        return _CFG
    _CFG_TRIED = True
    import importlib.util
    for base in (HERE, os.getcwd()):
        for rel in ("tracker/config.py", "config.py"):
            path = os.path.normpath(os.path.join(base, rel))
            if not os.path.exists(path):
                continue
            try:
                spec = importlib.util.spec_from_file_location("_tracker_cfg", path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _CFG = mod
                return mod
            except Exception:
                continue
    return None


def _cfg(key, default=None):
    """Read a setting from the config file, falling back to `default`."""
    mod = _load_config()
    return getattr(mod, key, default) if mod is not None else default


def _configured_start():
    """A tracking start date, if one is known: --start wins, else config.START_DATE."""
    if _START_OVERRIDE is not None:
        return _START_OVERRIDE
    s = _cfg("START_DATE")
    if s:
        try:
            return datetime.strptime(str(s)[:10], "%Y-%m-%d").timestamp()
        except ValueError:
            return None
    return None


def _data_start(conn):
    """Timestamp from which we consider the data complete: the later of the
    configured start date and the first recorded ticket (so we never treat
    weeks from before we were actually tracking as 'full' weeks)."""
    earliest = _earliest_event(conn)
    cfg = _configured_start()
    if earliest is None:
        return cfg
    if cfg is None:
        return earliest
    return max(earliest, cfg)


def _rows(conn, per, client=None):
    return rc.load_entries(conn, per.start, per.end, client=client)


def _headline(entries):
    issues = [e for e in entries if e["severity"] != rc.INVALID]
    serious = sum(1 for e in issues
                  if e["severity"] in ("High", "Critical"))
    hw_units = sum(q for _, q in rc.hardware_totals(issues))
    return {"issues": len(issues), "serious": serious, "hw_units": hw_units}


def _clean_rows(entries):
    """JSON-serialisable ticket rows for the frontend (same shape as the CSV,
    incl. a machine-readable hardware_parts JSON cell)."""
    out = []
    for e in entries:
        parts = e.get("parts") or []
        out.append({
            "id": e["id"], "event_date": e["event_date"],
            "created_at": e["created_at"], "client": e["client"],
            "site": e["site"], "category": e["category"],
            "specific": e["specific"], "severity": e["severity"],
            "hardware_replaced": e["hardware_replaced"],
            "hardware_parts": json.dumps([[p["name"], p["qty"]] for p in parts],
                                         ensure_ascii=False) if parts else "",
            "front_id": e["front_id"], "front_title": e["front_title"],
            "comment": e["comment"],
        })
    return out


def _full_periods(conn, kind):
    """Every COMPLETE period of this kind that is fully covered by our data
    (start on/after data_start, end on/before now)."""
    ds = _data_start(conn)
    if ds is None:
        return []
    now_ts = datetime.now().timestamp()
    out = []
    p = P.containing(kind, datetime.fromtimestamp(ds))
    guard = 0
    while p.start.timestamp() < ds and guard < 6000:      # skip a partial first period
        p = P.shift(p, 1); guard += 1
    while p.end.timestamp() <= now_ts and guard < 6000:
        out.append(p)
        p = P.shift(p, 1); guard += 1
    return out


def _comparison(conn, per, client=None):
    """current vs the average of the OTHER full periods that actually contain
    tickets (empty calendar weeks in range are not counted as 'data'). When a
    client is given, both the current figure and the baseline average are that
    client's own numbers."""
    cur = _headline(_rows(conn, per, client))
    metrics = ("issues", "serious", "hw_units")

    hs = []
    for p in _full_periods(conn, per.kind):
        if p.key == per.key:
            continue
        h = _headline(_rows(conn, p, client))
        if h["issues"] > 0:                 # only periods with real data count
            hs.append(h)
    if hs:
        base = {m: round(sum(h[m] for h in hs) / len(hs), 1) for m in metrics}
        basis = "trailing"
        s = "" if len(hs) == 1 else "s"
        label = f"average of {len(hs)} {per.kind}{s} with data"
    else:
        base, basis, label = None, "none", None

    deltas = None
    if base is not None:
        deltas = {}
        for m in metrics:
            b = base[m]
            d = round(cur[m] - b, 1)
            deltas[m] = {"abs": d, "pct": (round(d / b * 100) if b else None)}
    return {"basis": basis, "label": label, "baseline": base,
            "current": cur, "deltas": deltas}


def resolve_period(conn, kind, key=None, now=None):
    """Return a Period for any kind, including the synthetic 'all' (all-time,
    from the earliest event through now)."""
    now = now or datetime.now()
    if kind == "all":
        earliest = _earliest_event(conn)
        start = datetime.fromtimestamp(earliest) if earliest else now
        return P.Period("all", "all", start, now,
                        f"All time (through {now:%d %b %Y})")
    if kind not in P.KINDS:
        raise ValueError(f"bad kind {kind!r}")
    if key:
        return P.from_key(kind, key)
    # default with no key: last completed WEEK (review the week just gone),
    # but the CURRENT month / year (you want the year/month you're in).
    if kind == "week":
        return P.last_complete(kind, now)
    return P.containing(kind, now)


def build_payload(conn, kind, key=None, client=None):
    now = datetime.now()
    per = resolve_period(conn, kind, key, now)
    entries = _rows(conn, per, client)
    if kind == "all":
        nav = {"prev": None, "next": None, "latest": "all", "current": "all"}
        comparison = {"basis": "alltime", "label": None, "baseline": None,
                      "current": _headline(entries), "deltas": None}
        note_key = "all"
    else:
        cur_period = P.containing(kind, now)
        nxt = P.shift(per, 1)
        nav = {
            "prev": P.shift(per, -1).key,
            # allow moving forward only up to the current (in-progress) period
            "next": (nxt.key if nxt.start <= cur_period.start else None),
            "latest": cur_period.key,
            "current": cur_period.key,
        }
        comparison = _comparison(conn, per, client)
        note_key = per.key
    note_row = conn.execute(
        "SELECT note FROM period_notes WHERE period_kind=? AND period_key=?",
        (kind, note_key)).fetchone()
    return {
        "period": per.as_dict(now),
        "nav": nav,
        "comparison": comparison,
        "note": note_row[0] if note_row else "",
        "rows": _clean_rows(entries),
        "client": client or "",
        "generated": now.isoformat(timespec="seconds"),
    }


def save_note(conn, kind, key, note):
    if kind == "all":
        key = "all"
    elif kind in P.KINDS:
        P.from_key(kind, key)          # validates the key
    else:
        raise ValueError("bad kind")
    ts = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO period_notes (period_kind, period_key, note, updated_at)
           VALUES (?,?,?,?)
           ON CONFLICT(period_kind, period_key)
           DO UPDATE SET note=excluded.note, updated_at=excluded.updated_at""",
        (kind, key, note or "", ts))
    conn.commit()
    return ts


def export_csv_text(conn, kind, key, client=None):
    per = resolve_period(conn, kind, key)
    rows = _clean_rows(_rows(conn, per, client))
    cols = ["id", "event_date", "client", "site", "category", "specific",
            "severity", "hardware_replaced", "hardware_parts", "front_title",
            "comment"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    stem = "all-time" if kind == "all" else f"{kind}_{per.key}"
    if client:
        stem = f"{_slug(client)}_{stem}"
    return buf.getvalue(), f"{stem}.csv"


# --- entry detail & analytics ----------------------------------------------
_SEVR = {"Low": 1, "Medium": 2, "High": 3, "Critical": 4}


def _event_date(ev, created):
    if ev is not None:
        return datetime.fromtimestamp(ev).date().isoformat()
    return (created or "")[:10]


def _mini(r):
    return {"id": r["id"], "event_date": _event_date(r["event_at"], r["created_at"]),
            "severity": r["severity"], "client": r["client"], "site": r["site"],
            "category": r["category"], "specific": r["specific"],
            "front_id": r["front_id"]}


_MINI_SQL = """
  SELECT e.id, e.event_at, e.created_at, sev.name AS severity,
         c.name AS client, s.name AS site, ic.name AS category,
         si.name AS specific, e.front_id
  FROM entries e
  LEFT JOIN clients c          ON c.id  = e.client_id
  LEFT JOIN sites s            ON s.id  = e.site_id
  LEFT JOIN issue_categories ic ON ic.id = e.issue_category_id
  LEFT JOIN specific_issues si  ON si.id = e.specific_issue_id
  LEFT JOIN severities sev      ON sev.id = e.severity_id
  WHERE e.kind='ticket' AND {where}
  ORDER BY COALESCE(e.event_at, CAST(strftime('%s', e.created_at) AS REAL)) DESC
  LIMIT ?"""


def entry_detail(conn, eid):
    base = conn.execute(_MINI_SQL.format(where="e.id = ?"), (eid, 1)).fetchone()
    if not base:
        return None
    row = conn.execute("""
        SELECT e.id, e.kind, e.event_at, e.created_at, e.hardware_replaced,
               e.comment, e.front_id, e.front_title, e.client_id, e.site_id,
               c.name AS client, s.name AS site, ic.name AS category,
               si.name AS specific, sev.name AS severity
        FROM entries e
        LEFT JOIN clients c           ON c.id  = e.client_id
        LEFT JOIN sites s             ON s.id  = e.site_id
        LEFT JOIN issue_categories ic ON ic.id = e.issue_category_id
        LEFT JOIN specific_issues si  ON si.id = e.specific_issue_id
        LEFT JOIN severities sev      ON sev.id = e.severity_id
        WHERE e.id = ?""", (eid,)).fetchone()
    d = dict(row)
    d["event_date"] = _event_date(d["event_at"], d["created_at"])
    parts = rc._parts_by_entry(conn, [eid]).get(eid, [])
    d["parts"] = parts
    d["hardware_parts"] = json.dumps([[p["name"], p["qty"]] for p in parts],
                                     ensure_ascii=False) if parts else ""

    def listing(where, params):
        rows = conn.execute(_MINI_SQL.format(where=where),
                            tuple(params) + (25,)).fetchall()
        return [_mini(r) for r in rows]

    same_conv = (listing("e.front_id = ? AND e.id <> ?", [d["front_id"], eid])
                 if d["front_id"] else [])
    client_hist = (listing("e.client_id = ? AND e.id <> ?", [d["client_id"], eid])
                   if d["client_id"] else [])
    site_hist = (listing("e.site_id = ? AND e.id <> ?", [d["site_id"], eid])
                 if d["site_id"] else [])

    thread = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='front_messages'").fetchone() and d["front_id"]:
        n = conn.execute("SELECT COUNT(*), MIN(created_at), MAX(created_at) "
                         "FROM front_messages WHERE conversation_id=?",
                         (d["front_id"],)).fetchone()
        if n and n[0]:
            thread = {"count": n[0],
                      "first": _event_date(n[1], None),
                      "last": _event_date(n[2], None)}
    return {"entry": d, "same_conversation": same_conv,
            "client_history": client_hist, "site_history": site_hist,
            "thread": thread}


def analytics(conn, kind, n, client=None):
    if kind not in P.KINDS:
        kind = "week"
    n = max(3, min(int(n or 12), 52))
    now = datetime.now()
    cur = P.containing(kind, now)
    periods = [P.shift(cur, -(n - 1) + i) for i in range(n)]   # oldest..current
    SEVS = ("Low", "Medium", "High", "Critical")
    trend = []
    for p in periods:
        rows = _rows(conn, p, client)
        h = _headline(rows)
        sev = {s: 0 for s in SEVS}
        for r in rows:
            if r["severity"] in sev:
                sev[r["severity"]] += 1
        trend.append({"key": p.key, "label": p.label,
                      "partial": p.is_partial(now), **h, **sev})

    allrows = _rows(conn, resolve_period(conn, "all", None, now), client)
    issues_all = [r for r in allrows if r["severity"] != rc.INVALID]
    data_start = _data_start(conn)
    now_ts = now.timestamp()

    def full_data(p):
        return (data_start is not None
                and p.start.timestamp() >= data_start
                and p.end.timestamp() <= now_ts)

    def board(keyfn):
        m = {}
        for r in issues_all:
            k = keyfn(r)
            if not k:
                continue
            g = m.setdefault(k, {"key": k, "count": 0, "serious": 0, "sevSum": 0})
            g["count"] += 1
            g["sevSum"] += _SEVR.get(r["severity"], 0)
            if r["severity"] in ("High", "Critical"):
                g["serious"] += 1
        out = [{**g, "avgSev": (g["sevSum"] / g["count"] if g["count"] else 0)}
               for g in m.values()]
        out.sort(key=lambda g: (-g["count"], g["key"].lower()))
        return out[:50]

    # KPIs
    total = len(issues_all)
    serious_all = sum(1 for r in issues_all
                      if r["severity"] in ("High", "Critical"))
    hw_all = sum(p["qty"] for r in issues_all for p in (r.get("parts") or []))
    complete = [t for t, p in zip(trend, periods)
                if full_data(p) and t["issues"] > 0]
    weeks_counted = len(complete)
    avg_per = round(sum(t["issues"] for t in complete) / weeks_counted, 1) \
        if weeks_counted else 0
    busiest = max(trend, key=lambda t: t["issues"]) if trend else None
    kpis = {
        "total": total,
        "avg_per": avg_per,
        "avg_per_label": f"per {kind} · {weeks_counted} with data",
        "pct_serious": (round(serious_all / total * 100) if total else 0),
        "hw_units": hw_all,
        "clients": len({r["client"] for r in issues_all if r["client"]}),
        "sites": len({(r["client"], r["site"]) for r in issues_all if r["site"]}),
        "busiest": ({"label": busiest["label"], "count": busiest["issues"]}
                    if busiest else None),
    }

    # --- movers: change between the two most recent complete periods --------
    lc = P.last_complete(kind, now)
    pc = P.shift(lc, -1)
    now_rows = _rows(conn, lc, client)
    prev_rows = _rows(conn, pc, client)

    def _counts(rows, keyfn):
        c = {}
        for r in rows:
            if r["severity"] == rc.INVALID:
                continue
            k = keyfn(r)
            if k:
                c[k] = c.get(k, 0) + 1
        return c

    def _movers(keyfn):
        a = _counts(now_rows, keyfn)
        b = _counts(prev_rows, keyfn)
        rows = [{"key": k, "now": a.get(k, 0), "prev": b.get(k, 0),
                 "delta": a.get(k, 0) - b.get(k, 0)}
                for k in (set(a) | set(b))]
        rows = [r for r in rows if r["delta"] != 0]
        rows.sort(key=lambda r: (-r["delta"], r["key"].lower()))
        return rows

    movers = {
        "now_label": lc.label, "prev_label": pc.label,
        "clients": _movers(lambda r: r["client"]),
        "categories": _movers(lambda r: r["category"]),
    }

    return {
        "kind": kind, "n": n, "sevs": list(SEVS),
        "client": client or "",
        "kpis": kpis,
        "trend": trend,
        "movers": movers,
        "clients": board(lambda r: r["client"]),
        "sites": board(lambda r: (f'{r["site"]} — {r["client"]}'
                                  if r["site"] else "")),
        "categories": board(lambda r: r["category"]),
        "specifics": board(lambda r: (f'{r["specific"]} — {r["category"]}'
                                      if r["specific"] else "")),
    }


# --- shareable report files ------------------------------------------------
def make_snapshot_html(payload):
    """A self-contained copy of the app with the data baked in — the same
    rendering code, no server, opens offline and looks exactly like the app."""
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as fh:
        html = fh.read()
    inject = ("<script>window.__SNAPSHOT__ = "
              + json.dumps(payload) + ";</script>")
    return html.replace("<!--SNAPSHOT-SLOT-->", inject, 1)


def _py_tally(rows, keyfn):
    m = {}
    for r in rows:
        k = (keyfn(r) or "").strip()
        if not k:
            continue
        m[k] = m.get(k, 0) + 1
    return sorted(m.items(), key=lambda kv: (-kv[1], kv[0].lower()))


def _py_hardware(rows):
    m = {}
    for r in rows:
        raw = (r.get("hardware_parts") or "").strip()
        parts = []
        if raw:
            try:
                parts = [(str(a[0]).strip(), int(a[1])) for a in json.loads(raw)]
            except Exception:                       # noqa
                parts = []
        for name, qty in parts:
            if name and qty > 0:
                m[name] = m.get(name, 0) + qty
    return sorted(m.items(), key=lambda kv: (-kv[1], kv[0].lower()))


def report_docx(payload):
    """Formal Word version of the same report. Lazily imports python-docx."""
    from docx import Document                       # lazy: optional dependency

    per, cmp = payload["period"], payload["comparison"]
    rows = payload["rows"]
    issues = [r for r in rows if r["severity"] != rc.INVALID]
    doc = Document()
    doc.add_heading(per["label"], level=0)
    doc.add_paragraph(
        f"Support report · generated {payload['generated'].replace('T', ' ')}")
    if payload.get("client"):
        doc.add_paragraph(f"Client: {payload['client']}")

    if cmp["basis"] == "alltime":
        doc.add_heading("All-time totals", level=1)
    else:
        doc.add_heading(f"Compared with {cmp['label']}", level=1)
    cur, base, dl = cmp["current"], cmp["baseline"], cmp["deltas"]
    t = doc.add_table(rows=1, cols=4)
    try:
        t.style = "Light Grid Accent 1"
    except Exception:                               # noqa
        pass
    h = t.rows[0].cells
    h[0].text, h[1].text, h[2].text, h[3].text = \
        "Metric", "This period", "Baseline", "Change"
    for k, lab in (("issues", "Issues"), ("serious", "High + Critical"),
                   ("hw_units", "Hardware units")):
        c = t.add_row().cells
        c[0].text, c[1].text = lab, str(cur[k])
        c[2].text = "—" if base is None else str(base[k])
        if dl and dl.get(k):
            d = dl[k]
            pct = "" if d["pct"] is None else \
                f" ({'+' if d['abs'] > 0 else ''}{d['pct']}%)"
            c[3].text = f"{'+' if d['abs'] > 0 else ''}{d['abs']}{pct}"
        else:
            c[3].text = "—"

    doc.add_heading("Manual summary", level=1)
    doc.add_paragraph(payload["note"] or "(none)")

    def two_col(title, pairs):
        doc.add_heading(title, level=1)
        if not pairs:
            doc.add_paragraph("None in this period.")
            return
        tb = doc.add_table(rows=1, cols=2)
        try:
            tb.style = "Light List Accent 1"
        except Exception:                           # noqa
            pass
        tb.rows[0].cells[0].text = "Name"
        tb.rows[0].cells[1].text = "Count"
        for name, n in pairs:
            r = tb.add_row().cells
            r[0].text, r[1].text = str(name), str(n)

    two_col("Most common clients", _py_tally(issues, lambda r: r["client"]))
    two_col("Issue categories", _py_tally(issues, lambda r: r["category"]))
    two_col("Specific issues",
            _py_tally(issues, lambda r: f"{r['specific']} — {r['category']}"
                      if r["specific"] else ""))
    two_col("Hardware replacements (units)", _py_hardware(issues))

    doc.add_heading("High & Critical issues", level=1)
    serious = sorted([r for r in issues
                      if r["severity"] in ("High", "Critical")],
                     key=lambda r: (r["severity"] != "Critical",
                                    r["event_date"]))
    if not serious:
        doc.add_paragraph("None in this period.")
    else:
        tb = doc.add_table(rows=1, cols=4)
        hc = tb.rows[0].cells
        hc[0].text, hc[1].text, hc[2].text, hc[3].text = \
            "Date", "Severity", "Client / site", "Issue"
        for r in serious:
            c = tb.add_row().cells
            c[0].text = (r["event_date"] or "")[:10]
            c[1].text = r["severity"]
            c[2].text = f"{r['client']} · {r['site']}"
            c[3].text = f"{r['category']} → {r['specific']}"

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --- HTTP -------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    db_path = DB_PATH

    def log_message(self, *a):       # quiet
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._file("index.html", "text/html; charset=utf-8")
        if u.path == "/api/period":
            try:
                conn = open_db(self.db_path)
                payload = build_payload(conn, q.get("kind", ["week"])[0],
                                        q.get("key", [None])[0],
                                        q.get("client", [None])[0] or None)
                conn.close()
                return self._json(200, payload)
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/clients":
            try:
                conn = open_db(self.db_path)
                names = rc.list_clients(conn)
                conn.close()
                return self._json(200, {"clients": names})
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/export":
            try:
                conn = open_db(self.db_path)
                text, fname = export_csv_text(conn, q.get("kind", ["week"])[0],
                                              q.get("key", [None])[0],
                                              q.get("client", [None])[0] or None)
                conn.close()
                return self._send(200, text, "text/csv",
                                  {"Content-Disposition":
                                   f'attachment; filename="{fname}"'})
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/report.html":
            try:
                conn = open_db(self.db_path)
                pl = build_payload(conn, q.get("kind", ["week"])[0],
                                   q.get("key", [None])[0],
                                   q.get("client", [None])[0] or None)
                conn.close()
                stem = "all-time" if pl["period"]["kind"] == "all" \
                    else f'{pl["period"]["kind"]}-{pl["period"]["key"]}'
                if pl.get("client"):
                    stem = f'{_slug(pl["client"])}-{stem}'
                return self._send(
                    200, make_snapshot_html(pl), "text/html; charset=utf-8",
                    {"Content-Disposition":
                     f'attachment; filename="report-{stem}.html"'})
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/report.docx":
            try:
                conn = open_db(self.db_path)
                pl = build_payload(conn, q.get("kind", ["week"])[0],
                                   q.get("key", [None])[0],
                                   q.get("client", [None])[0] or None)
                conn.close()
                try:
                    blob = report_docx(pl)
                except ImportError:
                    return self._json(400, {"error": "Word export needs "
                                            "python-docx (pip install python-docx)"})
                stem = "all-time" if pl["period"]["kind"] == "all" \
                    else f'{pl["period"]["kind"]}-{pl["period"]["key"]}'
                if pl.get("client"):
                    stem = f'{_slug(pl["client"])}-{stem}'
                return self._send(
                    200, blob,
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document",
                    {"Content-Disposition":
                     f'attachment; filename="report-{stem}.docx"'})
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/analytics":
            try:
                conn = open_db(self.db_path)
                out = analytics(conn, q.get("kind", ["week"])[0],
                                q.get("n", [12])[0],
                                q.get("client", [None])[0] or None)
                conn.close()
                return self._json(200, out)
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        if u.path == "/api/entry":
            try:
                conn = open_db(self.db_path)
                out = entry_detail(conn, int(q["id"][0]))
                conn.close()
                if out is None:
                    return self._json(404, {"error": "no such entry"})
                return self._json(200, out)
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/note":
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                conn = open_db(self.db_path)
                ts = save_note(conn, body["kind"], body["key"],
                               body.get("note", ""))
                conn.close()
                return self._json(200, {"ok": True, "updated_at": ts})
            except Exception as e:                       # noqa
                return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _file(self, name, ctype):
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            return self._json(404, {"error": f"{name} missing"})
        with open(path, "rb") as fh:
            self._send(200, fh.read(), ctype)


def _lan_ip():
    """Best-effort primary LAN IP of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))     # no packets sent; just picks the route
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    global _START_OVERRIDE
    def_db = str(_cfg("DB_PATH", "issues.db"))
    def_host = str(_cfg("SERVER_HOST", "127.0.0.1"))
    try:
        def_port = int(_cfg("SERVER_PORT", 8242))
    except (TypeError, ValueError):
        def_port = 8242
    ap = argparse.ArgumentParser(description="Local period-report web app")
    ap.add_argument("--db", default=def_db,
                    help="SQLite database (default: config DB_PATH)")
    ap.add_argument("--port", type=int, default=def_port,
                    help="port to serve on (default: config SERVER_PORT)")
    ap.add_argument("--host", default=def_host,
                    help="interface to bind (default: config SERVER_HOST). "
                         "127.0.0.1 = this machine only; 0.0.0.0 = the LAN")
    ap.add_argument("--start",
                    help="tracking start date YYYY-MM-DD (overrides config); "
                         "only full periods on/after this count in averages")
    ap.add_argument("--no-open", action="store_true",
                    help="don't auto-open the browser")
    args = ap.parse_args()
    if not (0 < args.port <= 65535):
        raise SystemExit(f"Port must be 1-65535 (got {args.port}).")
    if not os.path.exists(args.db):
        raise SystemExit(f"Database not found: {os.path.abspath(args.db)}\n"
                         "Set DB_PATH in tracker/config.py (copy it from "
                         "config.example.py) or pass --db.")
    if args.start:
        try:
            _START_OVERRIDE = datetime.strptime(args.start, "%Y-%m-%d").timestamp()
        except ValueError:
            raise SystemExit("--start must look like 2026-06-24")
    Handler.db_path = args.db

    exposed = args.host not in ("127.0.0.1", "localhost")
    local_url = f"http://127.0.0.1:{args.port}"
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Serving {os.path.abspath(args.db)}  (Ctrl+C to stop)")
    print(f"  local:   {local_url}")
    if exposed:
        print(f"  network: http://{_lan_ip()}:{args.port}   "
              "(open this from other machines on the LAN)")
        print("  NOTE: there is no login — anyone who can reach this address "
              "can read the tracker. Only do this on a trusted network.")
    if not args.no_open:
        try:
            webbrowser.open(local_url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
