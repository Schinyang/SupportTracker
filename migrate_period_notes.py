#!/usr/bin/env python3
"""
Add the period_notes table used by the web app for weekly/monthly/yearly
manual summaries.

  period_notes(period_kind, period_key, note, updated_at)  PRIMARY KEY(kind,key)

Idempotent and safe: backs up to <db>.bak, creates the table if missing, runs
an integrity check. (The app self-heals this table on launch and serve.py also
ensures it, so this is mainly for peace of mind / explicit migration.)

Usage:
  python3 migrate_period_notes.py --db issues.db
"""

import argparse
import shutil
import sqlite3
import sys


def main():
    ap = argparse.ArgumentParser(description="Add period_notes table")
    ap.add_argument("--db", required=True)
    args = ap.parse_args()

    backup = args.db + ".bak"
    try:
        shutil.copyfile(args.db, backup)
    except OSError as e:
        sys.exit(f"Could not back up the database: {e}")
    print(f"Backed up {args.db} -> {backup}")

    conn = sqlite3.connect(args.db)
    existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='period_notes'"
    ).fetchone() is not None
    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_notes (
               period_kind TEXT NOT NULL,
               period_key  TEXT NOT NULL,
               note        TEXT NOT NULL DEFAULT '',
               updated_at  TEXT,
               PRIMARY KEY (period_kind, period_key))""")
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.commit()
    conn.close()
    print(f"Integrity check: {ok}")
    print("period_notes already present." if existed
          else "Created period_notes.")


if __name__ == "__main__":
    main()
