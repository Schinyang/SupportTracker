#!/usr/bin/env python3
"""
Entry point for the Front issue tracker.

The real code lives in the `tracker/` package next to this file:
  tracker/config.py    - settings (env-overridable; paste your token or export it)
  tracker/models.py    - the shape of an entry
  tracker/db.py        - SQLite data-access layer (Database class)
  tracker/front.py     - Front API client (FrontClient class)
  tracker/textutil.py  - HTML->text, quoted-reply trimming, formatting
  tracker/app.py       - Textual UI (screens + App)

Run:  python3 tracker_tui.py [--db issues.db]
"""

from tracker.app import main

if __name__ == "__main__":
    main()
