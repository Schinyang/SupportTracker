"""
Domain shape of an entry.

An "entry" is captured/edited as a plain dict ("work dict") keyed by lookup
table name, which keeps the UI and the DB layer decoupled — the form fills a
dict, the DB turns dict -> rows.

Every entry now has a `kind` (the decision record's `source` concept). Most
entries are support tickets, but an entry can also be a proactive equipment
dispatch, a stock adjustment, or a freeform audit note — none of which are
tickets, so they don't require the issue/severity taxonomy. Which fields are
mandatory is driven by REQUIRED_BY_KIND, so the form and the DB agree.
"""

# (table_name, human_label) — order is the order fields appear in the form.
LOOKUPS = [
    ("clients", "Client"),
    ("sites", "Site"),
    ("issue_categories", "Issue Category"),
    ("specific_issues", "Specific Issue"),
    ("severities", "Severity"),
]
LOOKUP_LABEL = dict(LOOKUPS)

# Lookup table -> the column alias returned by Database.entries().
LOOKUP_ENTRY_KEY = {
    "clients": "client",
    "sites": "site",
    "issue_categories": "issue_category",
    "specific_issues": "specific_issue",
    "severities": "severity",
}

DEFAULT_SEVERITIES = ["Low", "Medium", "High", "Critical", "Invalid"]

# -- kinds (the design's `source` dimension) --------------------------------
# (value_stored_in_db, human_label)
KINDS = [
    ("ticket", "Support ticket"),
    ("dispatch", "Proactive dispatch"),
    ("stock", "Stock adjustment"),
    ("audit", "Audit / note"),
]
KIND_LABEL = dict(KINDS)
KIND_VALUES = [k for k, _ in KINDS]
DEFAULT_KIND = "ticket"

# Which lookup fields are mandatory for each kind. Anything not listed is
# optional and stored as NULL when left blank. (Both the form and the DB
# validation read this, so they never disagree.)
REQUIRED_BY_KIND = {
    "ticket": ["clients", "sites", "issue_categories", "specific_issues",
               "severities"],
    "dispatch": ["clients", "sites"],
    "stock": [],
    "audit": [],
}


# Which lookup fields the form SHOWS for each kind (a superset of the required
# ones — e.g. a stock adjustment may optionally note a client/site but needn't).
FIELDS_BY_KIND = {
    "ticket": ["clients", "sites", "issue_categories", "specific_issues",
               "severities"],
    "dispatch": ["clients", "sites"],
    "stock": ["clients", "sites"],
    "audit": ["clients"],
}


def required_fields(kind):
    """Lookup tables that must be filled for this kind of entry."""
    return REQUIRED_BY_KIND.get(kind or DEFAULT_KIND, [])


def visible_fields(kind):
    """Lookup tables the form should show for this kind (order matters)."""
    return FIELDS_BY_KIND.get(kind or DEFAULT_KIND, [])


def blank_work(kind=DEFAULT_KIND):
    """An empty work dict with every field present."""
    w = {table: "" for table, _ in LOOKUPS}
    w.update({"kind": kind, "hardware_replaced": "", "hardware": [],
              "comment": "",
              "front_id": None, "front_title": None, "issue_since": None})
    return w


def work_from_entry(entry):
    """Build an editable work dict from a row returned by Database.entries()."""
    w = {table: (entry.get(LOOKUP_ENTRY_KEY[table]) or "")
         for table, _ in LOOKUPS}
    w["kind"] = entry.get("kind") or DEFAULT_KIND
    w["hardware_replaced"] = entry.get("hardware_replaced") or ""
    w["hardware"] = list(entry.get("hardware") or [])
    w["comment"] = entry.get("comment") or ""
    w["front_id"] = entry.get("front_id")
    w["front_title"] = entry.get("front_title")
    w["issue_since"] = entry.get("issue_since")
    return w


def alert_work(front=None):
    """Preset work dict for a false-positive alert (an Invalid-severity ticket)."""
    w = blank_work("ticket")
    w["clients"], w["sites"] = "N/A", "N/A"
    w["issue_categories"], w["specific_issues"] = "Alert", "False Positive"
    w["severities"] = "Invalid"
    if front:
        w["front_id"], w["front_title"] = front[0], front[1]
    return w


def dispatch_work(front=None):
    """Preset work dict for a proactive equipment dispatch (no ticket needed)."""
    w = blank_work("dispatch")
    if front:
        w["front_id"], w["front_title"] = front[0], front[1]
    return w
