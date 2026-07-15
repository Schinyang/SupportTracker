"""
SQLite data-access layer.

One class, one connection. Construct a Database per thread that writes (the UI
thread holds one; sync/thread workers make their own from `.path`). Schema and
every query live here, so the UI never writes SQL.

Entries carry a `kind` (ticket / dispatch / stock / audit). Only the fields
required for that kind are mandatory (see models.REQUIRED_BY_KIND); everything
else is stored NULL. Fresh databases get the nullable schema below; existing
databases are brought up to it by migrate_entries_kind.py.
"""

import json
import sqlite3
from datetime import datetime

from .models import (
    LOOKUPS, LOOKUP_LABEL, DEFAULT_SEVERITIES,
    DEFAULT_KIND, KIND_LABEL, KIND_VALUES, required_fields,
)


def format_hardware(parts):
    """[{'name','qty'}] → 'V3 Puck ×2, Antenna ×1' (the legacy summary string)."""
    return ", ".join(f"{p['name']} ×{p['qty']}" for p in parts)


class Database:
    def __init__(self, path):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=30)
        self._ensure_schema()

    def close(self):
        self.conn.close()

    # -- schema --------------------------------------------------------------
    def _ensure_schema(self):
        cur = self.conn.cursor()
        for table, _ in LOOKUPS:
            if table in ("sites", "specific_issues"):
                continue                       # these are parent-scoped (below)
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS {table} "
                f"(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                f"name TEXT NOT NULL UNIQUE COLLATE NOCASE)"
            )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sites (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id INTEGER NOT NULL REFERENCES clients(id),
                name      TEXT NOT NULL COLLATE NOCASE,
                UNIQUE (client_id, name)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS specific_issues (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL REFERENCES issue_categories(id),
                name        TEXT NOT NULL COLLATE NOCASE,
                UNIQUE (category_id, name)
            )
            """
        )
        # entries: lookup FKs are NULLable so non-ticket kinds can omit the
        # issue taxonomy. `kind` defaults to 'ticket'. `issue_since` marks where
        # in a thread this ticket's issue began (NULL = from the start).
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entries (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                kind              TEXT NOT NULL DEFAULT 'ticket',
                client_id         INTEGER REFERENCES clients(id),
                site_id           INTEGER REFERENCES sites(id),
                issue_category_id INTEGER REFERENCES issue_categories(id),
                specific_issue_id INTEGER REFERENCES specific_issues(id),
                severity_id       INTEGER REFERENCES severities(id),
                hardware_replaced TEXT, front_id TEXT, front_title TEXT,
                comment TEXT, issue_since REAL, event_at REAL, created_at TEXT NOT NULL
            )
            """
        )
        # Defensive column adds for DBs created before these existed.
        ecols = [r[1] for r in cur.execute("PRAGMA table_info(entries)")]
        if "kind" not in ecols:
            cur.execute(
                "ALTER TABLE entries ADD COLUMN kind TEXT NOT NULL DEFAULT 'ticket'")
        if "issue_since" not in ecols:
            cur.execute("ALTER TABLE entries ADD COLUMN issue_since REAL")
        if "event_at" not in ecols:
            cur.execute("ALTER TABLE entries ADD COLUMN event_at REAL")
        # front_id link is NO LONGER unique — a thread may carry several tickets.
        # Self-heal: drop a pre-existing UNIQUE index and replace it non-unique.
        for idx in cur.execute("PRAGMA index_list(entries)").fetchall():
            # (seq, name, unique, origin, partial)
            if idx[1] == "idx_entries_front_id" and idx[2]:
                cur.execute("DROP INDEX idx_entries_front_id")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_entries_front_id "
                    "ON entries(front_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_entries_kind "
                    "ON entries(kind)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS front_conversations (
                id TEXT PRIMARY KEY, subject TEXT, created_at REAL,
                status TEXT, status_category TEXT, last_message_id TEXT,
                waiting_since REAL, fetched_at TEXT, reviewed_through REAL,
                first_resolved_seen_at REAL, reviewed_message_id TEXT,
                reviewed_at REAL
            )
            """
        )
        ccols = [r[1] for r in cur.execute("PRAGMA table_info(front_conversations)")]
        for col, decl in (("reviewed_through", "REAL"),
                          ("status_category", "TEXT"),
                          ("last_message_id", "TEXT"),
                          ("waiting_since", "REAL"),
                          ("first_resolved_seen_at", "REAL"),
                          ("reviewed_message_id", "TEXT"),
                          ("reviewed_at", "REAL")):
            if col not in ccols:
                cur.execute(
                    f"ALTER TABLE front_conversations ADD COLUMN {col} {decl}")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS front_messages (
                message_id      TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                created_at      REAL,
                payload         TEXT NOT NULL,
                fetched_at      TEXT
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fm_conv "
                    "ON front_messages(conversation_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fm_created "
                    "ON front_messages(created_at)")
        # structured hardware: a lookup of part types + one row per part used
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS hardware_types (
                id   INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entry_hardware (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id         INTEGER NOT NULL REFERENCES entries(id),
                hardware_type_id INTEGER NOT NULL REFERENCES hardware_types(id),
                qty              INTEGER NOT NULL DEFAULT 1 CHECK (qty > 0)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_eh_entry "
                    "ON entry_hardware(entry_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_eh_type "
                    "ON entry_hardware(hardware_type_id)")
        # per-period manual summaries (week / month / year); the web app is the
        # single writer, reports read them. Keyed by (kind, key) e.g.
        # ('week','2026-07-14'), ('month','2026-06'), ('year','2026').
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS period_notes (
                period_kind TEXT NOT NULL,
                period_key  TEXT NOT NULL,
                note        TEXT NOT NULL DEFAULT '',
                updated_at  TEXT,
                PRIMARY KEY (period_kind, period_key)
            )
            """
        )
        cur.executemany(
            "INSERT OR IGNORE INTO severities (name) VALUES (?)",
            [(s,) for s in DEFAULT_SEVERITIES],
        )
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.commit()

    # -- lookups -------------------------------------------------------------
    def lookup_values(self, table):
        return [r[0] for r in self.conn.execute(
            f"SELECT name FROM {table} ORDER BY name COLLATE NOCASE")]

    def get_or_create(self, table, name):
        name = (name or "").strip()
        row = self.conn.execute(
            f"SELECT id FROM {table} WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(f"INSERT INTO {table} (name) VALUES (?)", (name,))
        self.conn.commit()
        return cur.lastrowid

    # -- "in use" values (referenced by at least one entry) ------------------
    _ENTRY_FK = {"clients": "client_id", "issue_categories": "issue_category_id"}

    def used_values(self, table):
        """Top-level lookup names referenced by >=1 entry (clutter-free picker)."""
        fk = self._ENTRY_FK[table]
        return [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT t.name FROM {table} t "
            f"JOIN entries e ON e.{fk} = t.id "
            f"ORDER BY t.name COLLATE NOCASE")]

    # -- client-scoped sites -------------------------------------------------
    def client_id_for(self, name):
        row = self.conn.execute(
            "SELECT id FROM clients WHERE name = ? COLLATE NOCASE",
            ((name or "").strip(),)).fetchone()
        return row[0] if row else None

    def sites_for_client(self, client_id):
        """In-use sites for a client (referenced by >=1 entry)."""
        if client_id is None:
            return []
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT s.name FROM sites s JOIN entries e ON e.site_id = s.id "
            "WHERE s.client_id = ? ORDER BY s.name COLLATE NOCASE", (client_id,))]

    def get_or_create_site(self, client_id, name):
        name = (name or "").strip()
        row = self.conn.execute(
            "SELECT id FROM sites WHERE client_id = ? AND name = ? COLLATE NOCASE",
            (client_id, name)).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(
            "INSERT INTO sites (client_id, name) VALUES (?, ?)", (client_id, name))
        self.conn.commit()
        return cur.lastrowid

    # -- category-scoped specific issues -------------------------------------
    def category_id_for(self, name):
        row = self.conn.execute(
            "SELECT id FROM issue_categories WHERE name = ? COLLATE NOCASE",
            ((name or "").strip(),)).fetchone()
        return row[0] if row else None

    def specific_issues_for_category(self, category_id):
        """In-use specific issues for a category (referenced by >=1 entry)."""
        if category_id is None:
            return []
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT si.name FROM specific_issues si "
            "JOIN entries e ON e.specific_issue_id = si.id "
            "WHERE si.category_id = ? ORDER BY si.name COLLATE NOCASE",
            (category_id,))]

    def get_or_create_specific_issue(self, category_id, name):
        name = (name or "").strip()
        row = self.conn.execute(
            "SELECT id FROM specific_issues WHERE category_id = ? "
            "AND name = ? COLLATE NOCASE", (category_id, name)).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(
            "INSERT INTO specific_issues (category_id, name) VALUES (?, ?)",
            (category_id, name))
        self.conn.commit()
        return cur.lastrowid

    # -- entries -------------------------------------------------------------
    def entries(self):
        # LEFT JOINs: non-ticket entries have NULL taxonomy fields and must
        # still appear. (An inner join would silently hide every dispatch.)
        self.conn.row_factory = sqlite3.Row
        rows = self.conn.execute(
            """
            SELECT e.id, e.kind, c.name AS client, s.name AS site,
                   ic.name AS issue_category, si.name AS specific_issue,
                   sev.name AS severity, e.hardware_replaced, e.front_id,
                   e.front_title, e.comment, e.issue_since, e.event_at,
                   e.created_at
            FROM entries e
            LEFT JOIN clients c           ON c.id  = e.client_id
            LEFT JOIN sites s             ON s.id  = e.site_id
            LEFT JOIN issue_categories ic ON ic.id = e.issue_category_id
            LEFT JOIN specific_issues si  ON si.id = e.specific_issue_id
            LEFT JOIN severities sev      ON sev.id = e.severity_id
            ORDER BY e.id DESC
            """
        ).fetchall()
        self.conn.row_factory = None
        return [dict(r) for r in rows]

    def entry_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]

    def entries_between(self, start_ts, end_ts, kind="ticket"):
        """Entries whose event time (`event_at` — when the issue happened, not
        when it was logged) falls in [start_ts, end_ts). Filtered to one kind by
        default (tickets). Pass kind=None for all kinds."""
        self.conn.row_factory = sqlite3.Row
        sql = """
            SELECT e.id, e.kind, c.name AS client, s.name AS site,
                   ic.name AS issue_category, si.name AS specific_issue,
                   sev.name AS severity, e.hardware_replaced, e.front_id,
                   e.front_title, e.comment, e.issue_since, e.event_at,
                   e.created_at
            FROM entries e
            LEFT JOIN clients c           ON c.id  = e.client_id
            LEFT JOIN sites s             ON s.id  = e.site_id
            LEFT JOIN issue_categories ic ON ic.id = e.issue_category_id
            LEFT JOIN specific_issues si  ON si.id = e.specific_issue_id
            LEFT JOIN severities sev      ON sev.id = e.severity_id
            WHERE e.event_at IS NOT NULL
              AND e.event_at >= ? AND e.event_at < ?
        """
        params = [start_ts, end_ts]
        if kind is not None:
            sql += " AND e.kind = ?"
            params.append(kind)
        sql += " ORDER BY e.event_at"
        rows = self.conn.execute(sql, params).fetchall()
        self.conn.row_factory = None
        return [dict(r) for r in rows]

    def _resolve_ids(self, work):
        """Turn a work dict into (client_id, site_id, category_id, specific_id,
        severity_id), creating lookups as needed. Blank fields -> None. A child
        is forced None when its parent is blank (site needs client, specific
        needs category)."""
        client_id = (self.get_or_create("clients", work["clients"])
                     if (work.get("clients") or "").strip() else None)
        site_id = (self.get_or_create_site(client_id, work["sites"])
                   if client_id and (work.get("sites") or "").strip() else None)
        category_id = (self.get_or_create("issue_categories", work["issue_categories"])
                       if (work.get("issue_categories") or "").strip() else None)
        specific_id = (self.get_or_create_specific_issue(category_id, work["specific_issues"])
                       if category_id and (work.get("specific_issues") or "").strip()
                       else None)
        severity_id = (self.get_or_create("severities", work["severities"])
                       if (work.get("severities") or "").strip() else None)
        return client_id, site_id, category_id, specific_id, severity_id

    def save_entry(self, work, eid=None):
        """Insert (eid None) or update an entry. Returns (ok, message)."""
        kind = work.get("kind") or DEFAULT_KIND
        if kind not in KIND_VALUES:
            return False, f"Unknown entry kind: {kind!r}."
        for table in required_fields(kind):
            if not (work.get(table) or "").strip():
                return (False,
                        f"{LOOKUP_LABEL[table]} is required for a "
                        f"{KIND_LABEL[kind].lower()}.")
        client_id, site_id, category_id, specific_id, severity_id = \
            self._resolve_ids(work)
        front_id = work.get("front_id") or None
        issue_since = work.get("issue_since")
        # Structured hardware: work["hardware"] is a list of {"name","qty"}.
        # We store the parts in entry_hardware AND keep a formatted summary in
        # the legacy hardware_replaced column so the CSV/report/dashboard that
        # read that string keep working.
        parts = self._clean_hardware(work.get("hardware"))
        if parts is not None:
            hardware_str = format_hardware(parts)
        else:                       # caller didn't pass a list → keep legacy text
            hardware_str = work.get("hardware_replaced") or ""
        fields = (
            kind, client_id, site_id, category_id, specific_id, severity_id,
            hardware_str, front_id,
            work.get("front_title"), work.get("comment") or "", issue_since,
        )
        try:
            if eid is None:
                event_at = self._event_at_for(front_id)
                cur = self.conn.execute(
                    """INSERT INTO entries
                       (kind, client_id, site_id, issue_category_id,
                        specific_issue_id, severity_id, hardware_replaced,
                        front_id, front_title, comment, issue_since,
                        event_at, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    fields + (event_at,
                              datetime.now().isoformat(timespec="seconds")),
                )
                entry_id = cur.lastrowid
            else:
                entry_id = eid
                # event_at is set once at creation and never moves on edit
                self.conn.execute(
                    """UPDATE entries SET kind=?, client_id=?, site_id=?,
                       issue_category_id=?, specific_issue_id=?, severity_id=?,
                       hardware_replaced=?, front_id=?, front_title=?,
                       comment=?, issue_since=? WHERE id=?""",
                    fields + (eid,),
                )
            if parts is not None:
                self._write_entry_hardware(entry_id, parts)
            self.conn.commit()
            # A newly-created ticket has, by definition, accounted for the thread
            # as it stands now — so baseline the review watermark to the current
            # last message. That keeps the thread out of the Review queue until a
            # genuinely NEW message arrives, instead of flagging every ticket once.
            if eid is None and front_id:
                self.conn.execute(
                    """UPDATE front_conversations
                       SET reviewed_message_id = last_message_id,
                           reviewed_at = ?
                       WHERE id = ? AND last_message_id IS NOT NULL""",
                    (datetime.now().timestamp(), front_id))
                self.conn.commit()
            return True, "Saved."
        except sqlite3.IntegrityError as e:
            self.conn.rollback()
            return False, f"Could not save ({e})."

    def _event_at_for(self, front_id):
        """When the issue this ticket covers happened. First ticket on a
        conversation → the conversation's creation time; a later ticket on the
        same conversation (a reopen / new issue) → now; no conversation → now."""
        now_epoch = datetime.now().timestamp()
        if not front_id:
            return now_epoch
        prior = self.conn.execute(
            "SELECT COUNT(*) FROM entries WHERE front_id = ?", (front_id,)
        ).fetchone()[0]
        if prior == 0:
            row = self.conn.execute(
                "SELECT created_at FROM front_conversations WHERE id = ?",
                (front_id,)).fetchone()
            if row and row[0] is not None:
                return row[0]
        return now_epoch

    # -- structured hardware -------------------------------------------------
    @staticmethod
    def _clean_hardware(parts):
        """Normalise a work['hardware'] list into [{'name','qty'}]. Returns None
        if the caller supplied no list at all (so legacy text is left alone)."""
        if parts is None:
            return None
        out = []
        for p in parts:
            name = (p.get("name") or "").strip()
            if not name:
                continue
            try:
                qty = int(p.get("qty") or 1)
            except (TypeError, ValueError):
                qty = 1
            out.append({"name": name, "qty": max(1, qty)})
        return out

    def hardware_type_values(self):
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM hardware_types ORDER BY name COLLATE NOCASE")]

    def get_or_create_hardware_type(self, name):
        name = (name or "").strip()
        row = self.conn.execute(
            "SELECT id FROM hardware_types WHERE name = ? COLLATE NOCASE",
            (name,)).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(
            "INSERT INTO hardware_types (name) VALUES (?)", (name,))
        return cur.lastrowid

    def _write_entry_hardware(self, entry_id, parts):
        """Replace all hardware rows for an entry with `parts` (no commit)."""
        self.conn.execute(
            "DELETE FROM entry_hardware WHERE entry_id = ?", (entry_id,))
        for p in parts:
            tid = self.get_or_create_hardware_type(p["name"])
            self.conn.execute(
                "INSERT INTO entry_hardware (entry_id, hardware_type_id, qty) "
                "VALUES (?,?,?)", (entry_id, tid, p["qty"]))

    def entry_hardware(self, entry_id):
        """The structured hardware for one entry as [{'name','qty'}]."""
        rows = self.conn.execute(
            """SELECT ht.name, eh.qty FROM entry_hardware eh
               JOIN hardware_types ht ON ht.id = eh.hardware_type_id
               WHERE eh.entry_id = ? ORDER BY eh.id""", (entry_id,)).fetchall()
        return [{"name": r[0], "qty": r[1]} for r in rows]

    def hardware_reentry_pending(self):
        """Entries that still carry legacy free-text hardware but have no
        structured rows yet — i.e. the ones you can manually re-enter."""
        rows = self.conn.execute(
            """SELECT e.id, e.hardware_replaced FROM entries e
               WHERE COALESCE(e.hardware_replaced,'') <> ''
                 AND NOT EXISTS (SELECT 1 FROM entry_hardware eh
                                 WHERE eh.entry_id = e.id)
               ORDER BY e.id""").fetchall()
        return [{"id": r[0], "hardware_replaced": r[1]} for r in rows]

    # -- period notes --------------------------------------------------------
    def period_note(self, kind, key):
        row = self.conn.execute(
            "SELECT note FROM period_notes WHERE period_kind=? AND period_key=?",
            (kind, key)).fetchone()
        return row[0] if row else ""

    def set_period_note(self, kind, key, note):
        from datetime import datetime as _dt
        self.conn.execute(
            """INSERT INTO period_notes (period_kind, period_key, note, updated_at)
               VALUES (?,?,?,?)
               ON CONFLICT(period_kind, period_key)
               DO UPDATE SET note=excluded.note, updated_at=excluded.updated_at""",
            (kind, key, note or "", _dt.now().isoformat(timespec="seconds")))
        self.conn.commit()

    def baseline_unreviewed(self):
        """Mark every ticketed-but-never-reviewed thread as reviewed at its
        current last message. Clears the first-run backlog without touching
        threads that have genuine new activity (those have a baseline already)."""
        cur = self.conn.execute(
            """
            UPDATE front_conversations
            SET reviewed_message_id = last_message_id, reviewed_at = ?
            WHERE last_message_id IS NOT NULL
              AND reviewed_message_id IS NULL
              AND id IN (SELECT front_id FROM entries WHERE front_id IS NOT NULL)
            """,
            (datetime.now().timestamp(),))
        self.conn.commit()
        return cur.rowcount

    def delete_entry(self, eid):
        self.conn.execute("DELETE FROM entries WHERE id = ?", (eid,))
        self.conn.commit()

    # -- conversations -------------------------------------------------------
    def all_conversations(self):
        return self.conn.execute(
            "SELECT id, subject, created_at FROM front_conversations "
            "ORDER BY created_at DESC"
        ).fetchall()

    def unlinked_rows(self):
        return self.conn.execute(
            """
            SELECT fc.id, fc.subject, fc.created_at
            FROM front_conversations fc
            LEFT JOIN entries e ON e.front_id = fc.id
            WHERE e.front_id IS NULL
            ORDER BY fc.created_at ASC
            """
        ).fetchall()

    def conversation_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM front_conversations").fetchone()[0]

    def unlinked_count(self):
        return len(self.unlinked_rows())

    def upsert_conversation(self, conv, now):
        """Insert/update a conversation from a synced Front dict WITHOUT
        clobbering our own columns (reviewed_through, first_resolved_seen_at).
        Captures activity fields that are free on the conversation object."""
        cid = conv.get("id")
        last_msg = None
        try:
            url = conv["_links"]["related"]["last_message"]
            last_msg = url.rsplit("/", 1)[-1] if url else None
        except (KeyError, TypeError, AttributeError):
            last_msg = None
        status_category = conv.get("status_category")
        waiting_since = conv.get("waiting_since")
        resolved_now = 1 if status_category == "resolved" else 0
        now_epoch = datetime.now().timestamp()
        self.conn.execute(
            """
            INSERT INTO front_conversations
                (id, subject, created_at, status, status_category,
                 last_message_id, waiting_since, fetched_at,
                 first_resolved_seen_at)
            VALUES (?,?,?,?,?,?,?,?, CASE WHEN ?=1 THEN ? ELSE NULL END)
            ON CONFLICT(id) DO UPDATE SET
                subject = excluded.subject,
                created_at = excluded.created_at,
                status = excluded.status,
                status_category = excluded.status_category,
                last_message_id = excluded.last_message_id,
                waiting_since = excluded.waiting_since,
                fetched_at = excluded.fetched_at,
                first_resolved_seen_at = CASE
                    WHEN first_resolved_seen_at IS NOT NULL
                        THEN first_resolved_seen_at
                    WHEN ?=1 THEN ?
                    ELSE NULL END
            """,
            (cid, conv.get("subject") or "(no subject)", conv.get("created_at"),
             conv.get("status"), status_category, last_msg, waiting_since, now,
             resolved_now, now_epoch, resolved_now, now_epoch))

    def commit(self):
        self.conn.commit()

    # -- review queue --------------------------------------------------------
    def conversations_with_entries(self):
        """(cid, subject) for every conversation that has >=1 linked entry."""
        return self.conn.execute(
            "SELECT DISTINCT fc.id, fc.subject FROM front_conversations fc "
            "JOIN entries e ON e.front_id = fc.id "
            "ORDER BY fc.created_at DESC").fetchall()

    def latest_entry_id_for(self, cid):
        row = self.conn.execute(
            "SELECT id FROM entries WHERE front_id = ? ORDER BY id DESC LIMIT 1",
            (cid,)).fetchone()
        return row[0] if row else None

    def set_reviewed(self, cid, message_id):
        """Record the last_message_id we've accounted for on this thread (and
        when), so it won't re-flag until a newer message arrives."""
        self.conn.execute(
            "UPDATE front_conversations SET reviewed_message_id = ?, "
            "reviewed_at = ? WHERE id = ?",
            (message_id, datetime.now().timestamp(), cid))
        self.conn.commit()

    def review_candidates(self):
        """Ticketed conversations whose current `last_message_id` differs from
        the id we last reviewed (`reviewed_message_id`) — i.e. a new message has
        arrived since we accounted for the thread, OR it has never been reviewed.
        Computed from the conversation row alone: no per-message fetch. (A changed
        last message could be our own reply; direction is confirmed lazily when
        the thread is opened.)"""
        self.conn.row_factory = sqlite3.Row
        rows = self.conn.execute(
            """
            SELECT fc.id AS cid, fc.subject AS subject,
                   fc.last_message_id AS last_message_id,
                   fc.reviewed_message_id AS reviewed_message_id,
                   fc.reviewed_at AS reviewed_at,
                   fc.status_category AS status_category,
                   fc.waiting_since AS waiting_since,
                   COUNT(e.id) AS entry_count, MAX(e.created_at) AS last_entry_at
            FROM front_conversations fc
            JOIN entries e ON e.front_id = fc.id
            WHERE fc.last_message_id IS NOT NULL
              AND (fc.reviewed_message_id IS NULL
                   OR fc.reviewed_message_id <> fc.last_message_id)
            GROUP BY fc.id
            """
        ).fetchall()
        out = [{
            "cid": c["cid"], "subject": c["subject"],
            "entry_count": c["entry_count"],
            "last_message_id": c["last_message_id"],
            "reviewed_message_id": c["reviewed_message_id"],
            "reviewed_at": c["reviewed_at"],
            "never_reviewed": c["reviewed_message_id"] is None,
            "status_category": c["status_category"],
            "waiting_since": c["waiting_since"],
            "last_entry_at": c["last_entry_at"],
        } for c in rows]
        self.conn.row_factory = None
        # never-reviewed first (initial pass), then most-recent ticket
        out.sort(key=lambda r: (not r["never_reviewed"], r["last_entry_at"] or ""),
                 reverse=True)
        return out

    # -- cached messages -----------------------------------------------------
    def cache_messages(self, conversation_id, msgs):
        now = datetime.now().isoformat(timespec="seconds")
        self.conn.executemany(
            """INSERT OR REPLACE INTO front_messages
               (message_id, conversation_id, created_at, payload, fetched_at)
               VALUES (?,?,?,?,?)""",
            [(mm.get("id"), conversation_id, mm.get("created_at"),
              json.dumps(mm), now) for mm in msgs if mm.get("id")],
        )
        self.conn.commit()

    def cached_messages(self, conversation_id):
        rows = self.conn.execute(
            "SELECT payload FROM front_messages WHERE conversation_id = ? "
            "ORDER BY created_at ASC", (conversation_id,)
        ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def cached_message_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM front_messages").fetchone()[0]

    def purge_old_messages(self, days):
        cutoff = datetime.now().timestamp() - days * 86400
        cur = self.conn.execute(
            "DELETE FROM front_messages WHERE created_at IS NOT NULL "
            "AND created_at < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount
