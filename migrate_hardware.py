#!/usr/bin/env python3
"""
Migrate the free-text `hardware_replaced` field toward structured storage.

Adds two tables (idempotent):
  hardware_types(id, name)                              -- the pick-list source
  entry_hardware(id, entry_id, hardware_type_id, qty)   -- one row per part

The old `hardware_replaced` text on each entry is left untouched. This script
reports which entries still need re-entry as structured parts; you do that in
the app (open the entry, press 6 in the Hardware section). Nothing is lost if
you never do: the old summary string is still what reports read.

Safe to run repeatedly. Backs the DB up to <db>.bak first.

Usage:
  python3 migrate_hardware.py --db issues.db
  python3 migrate_hardware.py --db issues.db --audit   # read-only: list ALL
                                                        # entries + why each is
                                                        # or isn't pending
"""

import argparse
import os
import shutil
import sqlite3
import sys


def ensure_tables(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS hardware_types (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE
        );
        CREATE TABLE IF NOT EXISTS entry_hardware (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id         INTEGER NOT NULL REFERENCES entries(id),
            hardware_type_id INTEGER NOT NULL REFERENCES hardware_types(id),
            qty              INTEGER NOT NULL DEFAULT 1 CHECK (qty > 0)
        );
        CREATE INDEX IF NOT EXISTS idx_entry_hardware_entry
            ON entry_hardware(entry_id);
        CREATE INDEX IF NOT EXISTS idx_entry_hardware_type
            ON entry_hardware(hardware_type_id);
        """
    )
    conn.commit()


def _has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _rows_with_status(conn):
    """Every entry with its hardware situation. Returns list of dicts."""
    has_eh = _has_table(conn, "entry_hardware")
    part_counts = {}
    if has_eh:
        for eid, n in conn.execute(
                "SELECT entry_id, COUNT(*) FROM entry_hardware GROUP BY entry_id"):
            part_counts[eid] = n
    rows = conn.execute(
        """
        SELECT e.id, e.kind, e.hardware_replaced,
               COALESCE(c.name,'?'), COALESCE(s.name,'?'), COALESCE(si.name,'?')
        FROM entries e
        LEFT JOIN clients c          ON c.id  = e.client_id
        LEFT JOIN sites s            ON s.id  = e.site_id
        LEFT JOIN specific_issues si ON si.id = e.specific_issue_id
        ORDER BY e.id
        """).fetchall()
    out = []
    for eid, kind, hw, client, site, issue in rows:
        parts = part_counts.get(eid, 0)
        has_text = bool((hw or "").strip())
        if not has_text:
            status = "no hardware text"
        elif parts > 0:
            status = f"already structured ({parts} part{'s' if parts != 1 else ''})"
        else:
            status = "PENDING re-entry"
        out.append(dict(id=eid, kind=kind, hw=hw, parts=parts,
                        client=client, site=site, issue=issue,
                        has_text=has_text, status=status))
    return out


def audit(db):
    if not _has_table_db(db, "entries"):
        sys.exit(f"No 'entries' table in {db} — is this the right database?")
    conn = sqlite3.connect(db)
    total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    rows = _rows_with_status(conn)
    conn.close()
    print(f"Database: {os.path.abspath(db)}")
    print(f"Total entries: {total}\n")
    pending = [r for r in rows if r["status"] == "PENDING re-entry"]
    structured = [r for r in rows if r["parts"] > 0]
    with_text = [r for r in rows if r["has_text"]]
    for r in rows:
        print(f"  #{r['id']:<5} kind={r['kind'] or '?':<8} parts={r['parts']} "
              f"hw={r['hw']!r:<30} {r['client']}·{r['site']} — {r['issue']}  "
              f"-> {r['status']}")
    print(f"\n{len(with_text)} entr(y/ies) have hardware text; "
          f"{len(structured)} already have structured parts; "
          f"{len(pending)} pending re-entry.")
    if not pending and with_text:
        print("\nEverything with hardware text already has structured parts. "
              "If you expected an entry here that shows hw='' above, its "
              "hardware was never stored in the hardware field (check its "
              "comment, or that you're on the right database file).")


def _has_table_db(db, name):
    conn = sqlite3.connect(db)
    try:
        return _has_table(conn, name)
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(
        description="Add structured-hardware tables; report entries to re-enter")
    ap.add_argument("--db", required=True, help="path to the tracker SQLite DB")
    ap.add_argument("--audit", action="store_true",
                    help="read-only: list every entry and its hardware status")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"No such database file: {os.path.abspath(args.db)}")

    if args.audit:
        audit(args.db)
        return

    backup = args.db + ".bak"
    try:
        shutil.copyfile(args.db, backup)
    except OSError as e:
        sys.exit(f"Could not back up the database: {e}")
    print(f"Backed up {args.db} -> {backup}")

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")
    ensure_tables(conn)
    print("Ensured tables: hardware_types, entry_hardware (+ indexes).")

    pending = [r for r in _rows_with_status(conn)
               if r["status"] == "PENDING re-entry"]
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.close()
    print(f"Integrity check: {ok}")

    if not pending:
        print("\nNo entries need re-entry. (Run with --audit to see why, e.g. "
              "if some already have structured parts.)")
        return

    n = len(pending)
    print(f"\n{n} entr{'y' if n == 1 else 'ies'} still hold hardware only as "
          f"free text and should be re-entered in the app:")
    for r in pending:
        print(f"  #{r['id']:<5} {r['client']} - {r['site']} - {r['issue']}: "
              f"\"{r['hw']}\"")
    print("\nIn the app, open each of these entries and press 6 in the Hardware "
          "section to re-enter it as structured parts.\nThe old text is kept "
          "until you do, so reports keep working in the meantime.")
    print("\nMissing one you expected? Run:  "
          "python3 migrate_hardware.py --db %s --audit" % args.db)


if __name__ == "__main__":
    main()
