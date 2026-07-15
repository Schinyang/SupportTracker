"""
Configuration for the tracker.

Every value can be overridden by an environment variable of the same name, so
you can keep secrets out of the file:

    export FRONT_API_KEY=tok_xxx
    export MESSAGE_RETENTION_DAYS=14

Or just paste your token into FRONT_API_KEY below.
"""

import os


def _flag(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Paste your Front API token here, or set the FRONT_API_KEY env var.
FRONT_API_KEY = os.environ.get("FRONT_API_KEY", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpYXQiOjE3ODEwNTM0MzgsImlzcyI6ImZyb250Iiwic3ViIjoiMTExMjE3NDU0MGY1ZTRiM2Q0MTIiLCJqdGkiOiIzM2NkOGI3ZjRkMDk3MTUwIn0.n6xb9y9hBk6fTp9uM2n-WUB7WRQQkMn5pqMKIdUEv9k")

# Pull conversations with activity on/after this date (YYYY-MM-DD).
START_DATE = os.environ.get("START_DATE", "2026-06-01")

FRONT_BASE_URL = os.environ.get("FRONT_BASE_URL", "https://api2.frontapp.com")

# Default database path (overridable on the command line with --db).
DB_PATH = os.environ.get("TRACKER_DB", "issues.db")

SERVER_HOST = os.environ.get("SERVER_HOST", "0.0.0.0")   # 0.0.0.0 = reachable on the LAN
SERVER_PORT = int(os.environ.get("SERVER_PORT", "8242"))
