#!/usr/bin/env python3
"""
Add `event_at` to entries — when the issue a ticket covers actually happened,
as opposed to `created_at` (when it was logged) — and backfill it for existing
rows using the same rule the app now applies to new tickets:

  * the FIRST ticket on a conversation  -> the conversation's creation time
  * a LATER ticket on the same conversation (a reopen / new issue) -> that
    ticket's own logged time
  * a ticket with no linked conversation -> its own logged time

Reports then filter on event_at instead of created_at, so a June issue logged
in July reports in June, and last week's reopen of a year-old thread reports
last week.

Retroactive note: for a later (reopen) ticket we can only use its logged time —
the true reopen moment isn't recorded historically — so those are as accurate
as when you logged them. First tickets are exact (the conversation date).

Safe to re-run. Backs up first.

Usage:
  python3 migrate_event_at.py --db issues.db
"""

import argparse
import shutil
import sqlite3
import sys


def has_col(conn, table, col):
    return col in [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def n_unset(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM entries WHERE event_at IS NULL").fetchone()[0]


def main():
    ap = argparse.ArgumentParser(description="Add + backfill entries.event_at")
    ap.add_argument("--db", required=True)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    if has_col(conn, "entries", "event_at") and n_unset(conn) == 0:
        print("Already migrated — nothing to do.")
        conn.close()
        return
    conn.close()

    backup = args.db + ".bak"
    shutil.copyfile(args.db, backup)
    print(f"Backed up {args.db} -> {backup}")

    conn = sqlite3.connect(args.db)
    if not has_col(conn, "entries", "event_at"):
        conn.execute("ALTER TABLE entries ADD COLUMN event_at REAL")

    # 1) default everything to its own logged time (as a unix epoch)
    conn.execute(
        """UPDATE entries
           SET event_at = CAST(strftime('%s', created_at) AS REAL)
           WHERE event_at IS NULL""")

    # 2) the FIRST ticket on each linked conversation -> the conversation's
    #    creation time (when the issue was first raised)
    conn.execute(
        """
        UPDATE entries
        SET event_at = (SELECT fc.created_at FROM front_conversations fc
                        WHERE fc.id = entries.front_id)
        WHERE front_id IS NOT NULL
          AND id = (SELECT MIN(id) FROM entries e2
                    WHERE e2.front_id = entries.front_id)
          AND (SELECT fc.created_at FROM front_conversations fc
               WHERE fc.id = entries.front_id) IS NOT NULL
        """)
    left = n_unset(conn)
    total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    check = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.commit()
    conn.close()
    if check != "ok":
        print(f"! integrity check: {check}. Original safe at {backup}.",
              file=sys.stderr)
        sys.exit(1)
    print(f"Backfilled event_at for {total - left}/{total} entries."
          + (f" ({left} could not be dated and remain unset.)" if left else ""))


if __name__ == "__main__":
    main()
