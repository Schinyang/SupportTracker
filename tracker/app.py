"""
Textual UI for the tracker.

Screens:
  MenuScreen    - first-run-friendly landing page
  EntriesScreen - browse / filter / edit everything logged (any kind)
  EntryForm     - split view: a numbered field form on the left, email on the right
  ProcessScreen - turn unlinked Front conversations into entries
  ThreadScreen  - full-screen email reader (vim navigation)
  ValuePicker   - search existing values; create-new is an explicit choice
  FrontPicker   - search Front conversations to link
  ConfirmScreen - yes/no modal

Form interaction (the important part):
  Every field has a number — press it to edit that field immediately.
  Simultaneously, ↑/↓ or j/k move between fields and Enter edits the highlighted
  one. New entries auto-advance: pick a value and the next field opens itself, so
  you can key straight down the form the way the old command line let you. Esc in
  a picker stops the chain and drops you back on the form.
"""

import argparse
import os
import subprocess
import tempfile
import urllib.error
from datetime import datetime

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button, Collapsible, DataTable, Footer, Header, Input, Label,
    LoadingIndicator, OptionList, Static, TextArea,
)
from textual.widgets.option_list import Option

from . import config
from .db import Database
from .front import FrontClient
from .models import (
    LOOKUPS, LOOKUP_LABEL, required_fields,
    alert_work, blank_work, work_from_entry,
)
from .textutil import (
    conv_label, msg_body, msg_header, pick_editor, strip_quoted, thread_plaintext,
)

# child field -> the parent it depends on (child list is scoped to the parent)
FIELD_PARENT = {"sites": "clients", "specific_issues": "issue_categories"}
FIELD_CHILD = {v: k for k, v in FIELD_PARENT.items()}
SEV_STYLE = {
    "low": "cyan", "medium": "yellow", "high": "magenta",
    "critical": "bold red", "invalid": "dim",
}


def as_text(value, style=""):
    return Text("" if value is None else str(value), style=style)


def sev_text(name):
    return as_text(name, style=SEV_STYLE.get((name or "").lower(), ""))


def safe_notify(app, message, **kwargs):
    try:
        app.notify(message, markup=False, **kwargs)
    except TypeError:
        app.notify(message, **kwargs)


# ===========================================================================
# Small modals
# ===========================================================================
class ConfirmScreen(ModalScreen):
    BINDINGS = [
        Binding("escape,n", "no", "No"),
        Binding("y", "yes", "Yes"),
    ]

    def __init__(self, question):
        super().__init__()
        self._q = question

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self._q, id="dialog-title")
            with Horizontal(id="dialog-buttons"):
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no")

    @on(Button.Pressed, "#yes")
    def action_yes(self):
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self):
        self.dismiss(False)


class ValuePicker(ModalScreen):
    """Search existing values; '➕ Create' appears only when you type a new one."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("down", "hl_down", "Down", show=False),
        Binding("up", "hl_up", "Up", show=False),
    ]

    def __init__(self, title, values, allow_create=True, current=None):
        super().__init__()
        self._title = title
        self._values = list(values)
        self._allow = allow_create
        self._current = current
        self._typed = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self._title, id="dialog-title")
            yield Input(placeholder="type to search…", id="vp-filter")
            yield OptionList(id="vp-list")
            hint = ("Type to filter · ↑/↓ choose · Enter select · Esc cancel"
                    if self._allow else
                    "↑/↓ choose · Enter select · Esc cancel")
            yield Label(hint, classes="dim")

    def on_mount(self):
        self._populate("")
        self.query_one("#vp-filter", Input).focus()

    def _populate(self, flt):
        self._typed = flt.strip()
        ol = self.query_one("#vp-list", OptionList)
        ol.clear_options()
        low = flt.lower()
        pool = list(self._values)
        if self._current and self._current not in pool:
            pool.insert(0, self._current)
        matches = [v for v in pool if low in v.lower()]
        exact = any(v.lower() == self._typed.lower() for v in pool)
        if self._allow and self._typed and not exact:
            ol.add_option(Option(as_text(f"➕ Create “{self._typed}”"),
                                 id="__CREATE__"))
        for v in matches:
            ol.add_option(Option(as_text(v), id=v))
        if not ol.option_count:
            msg = ("(no matches — type to create)" if self._allow
                   else "(no matches)")
            ol.add_option(Option(as_text(msg), id="__NONE__"))
        else:
            ol.highlighted = 0

    @on(Input.Changed, "#vp-filter")
    def _filter(self, event: Input.Changed):
        self._populate(event.value)

    @on(Input.Submitted, "#vp-filter")
    def _submit(self):
        ol = self.query_one("#vp-list", OptionList)
        if ol.highlighted is None:
            return
        self._resolve(ol.get_option_at_index(ol.highlighted).id)

    @on(OptionList.OptionSelected, "#vp-list")
    def _chosen(self, event: OptionList.OptionSelected):
        self._resolve(event.option.id)

    def _resolve(self, oid):
        if oid == "__NONE__":
            return
        if oid == "__CREATE__":
            self.dismiss(self._typed)
        else:
            self.dismiss(oid)

    def action_hl_down(self):
        ol = self.query_one("#vp-list", OptionList)
        if ol.option_count:
            ol.highlighted = min((ol.highlighted or 0) + 1, ol.option_count - 1)

    def action_hl_up(self):
        ol = self.query_one("#vp-list", OptionList)
        if ol.option_count:
            ol.highlighted = max((ol.highlighted or 0) - 1, 0)

    def action_cancel(self):
        self.dismiss(None)


class FrontPicker(ModalScreen):
    """Search Front conversations to link. Keyed by position (dup-ID safe)."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("down", "hl_down", "Down", show=False),
        Binding("up", "hl_up", "Up", show=False),
    ]

    def __init__(self, rows):
        super().__init__()
        self._rows = rows
        self._view = []

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Link a Front conversation", id="dialog-title")
            yield Input(placeholder="type to filter…", id="picker-filter")
            yield OptionList(id="picker-list")
            yield Label("↑/↓ choose · Enter select · Esc cancel", classes="dim")

    def on_mount(self):
        self._populate("")
        self.query_one("#picker-filter", Input).focus()

    def _populate(self, flt):
        ol = self.query_one("#picker-list", OptionList)
        ol.clear_options()
        ol.add_option(Option(as_text("✕  clear / no link")))   # index 0
        flt = flt.lower()
        self._view = []
        for cid, subject, created in self._rows:
            label = conv_label(subject, cid, created)
            if flt in label.lower():
                ol.add_option(Option(as_text(label)))
                self._view.append((cid, subject))
        ol.highlighted = 1 if self._view else 0

    @on(Input.Changed, "#picker-filter")
    def _filter(self, event: Input.Changed):
        self._populate(event.value)

    @on(Input.Submitted, "#picker-filter")
    def _submit(self):
        ol = self.query_one("#picker-list", OptionList)
        if ol.highlighted is not None:
            self._resolve(ol.highlighted)

    @on(OptionList.OptionSelected, "#picker-list")
    def _chosen(self, event: OptionList.OptionSelected):
        self._resolve(event.option_index)

    def _resolve(self, idx):
        if idx == 0:
            self.dismiss("__CLEAR__")
        else:
            self.dismiss(self._view[idx - 1])

    def action_hl_down(self):
        ol = self.query_one("#picker-list", OptionList)
        if ol.option_count:
            ol.highlighted = min((ol.highlighted or 0) + 1, ol.option_count - 1)

    def action_hl_up(self):
        ol = self.query_one("#picker-list", OptionList)
        if ol.option_count:
            ol.highlighted = max((ol.highlighted or 0) - 1, 0)

    def action_cancel(self):
        self.dismiss(None)


# ===========================================================================
# Email thread view (reusable) — live fetch, vim navigation
# ===========================================================================
class ThreadView(VerticalScroll):
    can_focus = True

    BINDINGS = [
        Binding("j,down", "line_down", "Down", show=False),
        Binding("k,up", "line_up", "Up", show=False),
        Binding("ctrl+d", "half_down", "½ down", show=False),
        Binding("ctrl+u", "half_up", "½ up", show=False),
        Binding("ctrl+f,pagedown,space", "pg_down", "Page ↓", show=False),
        Binding("ctrl+b,pageup", "pg_up", "Page ↑", show=False),
        Binding("g,home", "to_top", "Top", show=False),
        Binding("G,end", "to_bottom", "Bottom", show=False),
        Binding("o", "editor", "Open in editor", show=False),
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._cid = None
        self._reviewed_after = None
        self.messages = []

    class Loaded(Message):
        """Posted when a thread's messages have been fetched/rendered."""
        def __init__(self, thread_view, cid, newest_ts):
            super().__init__()
            self._thread_view = thread_view
            self.cid = cid
            self.newest_ts = newest_ts

        @property
        def control(self):
            return self._thread_view

    def show(self, cid, subject="", reviewed_after=None):
        self._cid = cid
        self._reviewed_after = reviewed_after
        self.messages = []
        self.remove_children()
        if not cid:
            self.mount(Static(as_text("No email linked.\nPress  l  to link a "
                                      "Front conversation."), classes="dim pad"))
            return
        if not self.app.front.enabled:
            self.mount(Static(as_text("No API key set — emails can't be loaded.\n"
                                      "The entry still saves fine without one."),
                              classes="dim pad"))
            return
        self.mount(LoadingIndicator())
        self._fetch(cid)

    @work(thread=True, exclusive=True)
    def _fetch(self, cid):
        try:
            msgs = self.app.front.messages(cid)
            try:  # cache for the review queue (own connection in this thread)
                cdb = Database(self.app.db.path)
                cdb.cache_messages(cid, msgs)
                cdb.close()
            except Exception:  # noqa: BLE001
                pass
            self.app.call_from_thread(self._render_messages, cid, msgs)
        except urllib.error.HTTPError as e:
            self.app.call_from_thread(
                self._error, f"Front API error {e.code} {e.reason}")
        except urllib.error.URLError as e:
            self.app.call_from_thread(self._error, f"Network error: {e.reason}")
        except Exception as e:  # noqa: BLE001
            self.app.call_from_thread(self._error, str(e))

    def _render_messages(self, cid, msgs):
        if cid != self._cid:
            return
        self.messages = msgs
        self.remove_children()
        if not msgs:
            self.mount(Static(as_text("No messages in this conversation."),
                              classes="dim pad"))
            return
        cards = []
        for m in msgs:
            inbound = bool(m.get("is_inbound"))
            arrow = "▼ " if inbound else "▲ "
            visible, hidden = strip_quoted(msg_body(m))
            children = [
                Static(as_text(arrow + msg_header(m)), classes="msg-head"),
                Static(as_text(visible), classes="msg-body"),
            ]
            if hidden:
                children.append(
                    Collapsible(Static(as_text(hidden), classes="msg-body dim"),
                                title="⋯ quoted history", collapsed=True,
                                classes="quoted"))
            cards.append(Vertical(
                *children,
                classes="msg " + ("inbound" if inbound else "outbound")))
            if self._reviewed_after and m.get("id") == self._reviewed_after:
                cards.append(Static(as_text("──── reviewed up to here · "
                                            "everything below is new ────"),
                                    classes="review-divider"))
        self.mount(*cards)
        newest = max((m.get("created_at") or 0) for m in msgs) if msgs else None
        self.post_message(self.Loaded(self, cid, newest))

    def _error(self, message):
        self.remove_children()
        self.mount(Static(as_text(message), classes="error"))

    def _half(self):
        return max(1, self.size.height // 2)

    def action_line_down(self):
        self.scroll_down(animate=False)

    def action_line_up(self):
        self.scroll_up(animate=False)

    def action_half_down(self):
        self.scroll_relative(y=self._half(), animate=False)

    def action_half_up(self):
        self.scroll_relative(y=-self._half(), animate=False)

    def action_pg_down(self):
        self.scroll_page_down(animate=False)

    def action_pg_up(self):
        self.scroll_page_up(animate=False)

    def action_to_top(self):
        self.scroll_home(animate=False)

    def action_to_bottom(self):
        self.scroll_end(animate=False)

    def action_editor(self):
        if not self.messages:
            return
        cmd = pick_editor()
        if not cmd:
            safe_notify(self.app,
                        "No nvim / vim / less found and $EDITOR not set.",
                        severity="warning")
            return
        fd, path = tempfile.mkstemp(prefix="thread_", suffix=".txt")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(thread_plaintext(self.messages))
            with self.app.suspend():
                subprocess.run(cmd + [path])
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


class ThreadScreen(Screen):
    """Full-screen email reader (used from the entries list)."""

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("r", "refresh", "Reload"),
    ]

    def __init__(self, cid, subject=""):
        super().__init__()
        self._cid = cid
        self._subject = subject or cid

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield ThreadView(id="thread-full")
        yield Footer()

    def on_mount(self):
        self.title = "Email thread"
        self.sub_title = self._subject
        view = self.query_one(ThreadView)
        view.show(self._cid, self._subject)
        view.focus()

    def action_refresh(self):
        self.query_one(ThreadView).show(self._cid, self._subject)


# ===========================================================================
# Entry form (split: numbered fields left, email right)
# ===========================================================================
class EntryForm(Screen):
    # a ticket's fields (kind is no longer surfaced — every entry is a ticket)
    FIELDS = ["clients", "sites", "issue_categories", "specific_issues",
              "severities"]

    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("ctrl+s", "save", "Save"),
        Binding("tab", "toggle_pane", "Focus form ⇄ email"),
        Binding("ctrl+t", "toggle_layout", "Split / form / email"),
        Binding("l", "link_email", "Link email", show=False),
        Binding("j,down", "cursor_down", "Down", show=False),
        Binding("k,up", "cursor_up", "Up", show=False),
        *[Binding(str(n), f"jump({n})", show=False) for n in range(1, 6)],
        Binding("6,h", "focus_hardware", "Hardware", show=False),
        Binding("7,c", "focus_comment", "Comment", show=False),
    ]

    def __init__(self, work, eid=None, heading="New entry"):
        super().__init__()
        self._work = dict(work)
        self._work.setdefault("kind", "ticket")   # always a ticket now
        self._eid = eid
        self._heading = heading
        self._dirty = False
        self._picking_key = None        # which field the in-pane picker is on
        self._hw_mode = None            # None | "type" | "qty" (hardware add-loop)
        self._hw_pending = None         # hardware type awaiting a quantity
        self._hw_touched = False        # did the user edit structured hardware?
        self._work.setdefault("hardware", [])
        self._layout = "split"
        # auto-advance only for a genuinely blank new entry
        self._auto = eid is None and not any(
            (self._work.get(t) or "").strip() for t in self.FIELDS)

    # -- layout --------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Horizontal(id="ticket"):
            with VerticalScroll(id="form"):
                yield Label(self._heading, id="form-title")
                yield OptionList(id="fields")
                with Vertical(id="field-picker"):
                    yield Label("", id="fp-title")
                    yield Input(placeholder="type to search…", id="fp-filter")
                    yield OptionList(id="fp-list")
                    yield Label("type to filter · ↑/↓ choose · Enter select · "
                                "Esc cancel", id="fp-hint", classes="dim")
                with Horizontal(classes="linkrow"):
                    yield Button("Link email…  (l)", id="link-front",
                                 variant="primary")
                    yield Button("Unlink", id="unlink-front")
                yield Static(self._front_summary(), id="front-summary")
                expanded = bool(self._work.get("hardware")
                                or self._work.get("hardware_replaced")
                                or self._work.get("comment"))
                with Collapsible(title="Hardware · comment",
                                 collapsed=not expanded, id="optional"):
                    yield Label("Hardware replaced  (press 6 to add / edit)")
                    yield Static(self._hw_summary_text(), id="hw-list")
                    yield Label("", id="hw-legacy", classes="dim")
                    yield Label("Comment")
                    yield TextArea(self._work.get("comment") or "", id="f_comment")
                with Horizontal(id="form-buttons"):
                    yield Button("Save  (Ctrl+S)", id="save", variant="success")
                    yield Button("Back  (Esc)", id="back")
                yield Label(
                    "1–5 jump to a field · 6 hardware · 7 comment · ↑/↓ or j/k "
                    "move · Enter edit · Tab focus email · Ctrl+T layout · "
                    "Ctrl+S save · Esc back", classes="dim")
            with Vertical(id="email-pane"):
                yield Static(self._email_head(), id="email-head", classes="bar")
                yield ThreadView(id="email")
        yield Footer()

    def on_mount(self):
        self.title = "Entry"
        self.sub_title = "Support ticket"
        self._refresh_fields()
        self.query_one("#email", ThreadView).show(
            self._work.get("front_id"), self._work.get("front_title") or "")
        self.query_one("#fields", OptionList).focus()
        self._refresh_hw_list()
        if self._auto:
            self.call_after_refresh(lambda: self._open_picker(self.FIELDS[0]))

    # -- field list ----------------------------------------------------------
    def _visible(self):
        return list(self.FIELDS)

    def _field_row(self, i, key):
        label = LOOKUP_LABEL[key]
        value = self._work.get(key) or ""
        req = key in required_fields(self._work["kind"])
        shown = value if value else ("— required" if req else "— optional")
        text = Text.assemble((f" {i}.  ", "dim"), (f"{label}: ", "bold"),
                             (shown, "" if value else "dim"))
        return Option(text)

    def _refresh_fields(self, keep=None):
        ol = self.query_one("#fields", OptionList)
        prev = keep if keep is not None else (ol.highlighted or 0)
        ol.clear_options()
        for i, key in enumerate(self._visible(), start=1):
            ol.add_option(self._field_row(i, key))
        if ol.option_count:
            ol.highlighted = min(prev, ol.option_count - 1)

    def _email_head(self):
        if self._work.get("front_id"):
            return as_text(f"✉  {self._work.get('front_title') or ''}"
                           f"   (Tab to focus · j/k scroll)")
        return as_text("✉  No email linked")

    # -- opening pickers -----------------------------------------------------
    @on(OptionList.OptionSelected, "#fields")
    def _row_selected(self, event: OptionList.OptionSelected):
        keys = self._visible()
        if 0 <= event.option_index < len(keys):
            self._open_picker(keys[event.option_index])

    def action_jump(self, n):
        keys = self._visible()
        if 1 <= n <= len(keys):
            self._auto = False
            self.query_one("#fields", OptionList).highlighted = n - 1
            self._open_picker(keys[n - 1])

    def _focus_optional(self, widget_id):
        if self._picking_key is not None:
            return
        self._auto = False
        self.query_one("#optional", Collapsible).collapsed = False
        self.call_after_refresh(lambda: self.query_one(widget_id).focus())

    def action_focus_hardware(self):
        if self._picking_key is not None or self._hw_mode is not None:
            return
        self._auto = False
        self.query_one("#optional", Collapsible).collapsed = False
        self._hw_open_type()

    def action_focus_comment(self):
        self._focus_optional("#f_comment")

    # -- structured hardware add-loop ---------------------------------------
    def _hw_summary_text(self):
        parts = self._work.get("hardware") or []
        if parts:
            return "  ·  ".join(f"{p['name']} ×{p['qty']}" for p in parts)
        return "(none — press 6 to add hardware)"

    def _refresh_hw_list(self):
        self.query_one("#hw-list", Static).update(as_text(self._hw_summary_text()))
        leg = self.query_one("#hw-legacy", Label)
        parts = self._work.get("hardware") or []
        legacy = (self._work.get("hardware_replaced") or "").strip()
        if legacy and not parts and not self._hw_touched:
            leg.update(as_text(f"was recorded as: {legacy}  — press 6 to "
                               f"re-enter as structured parts"))
            leg.display = True
        else:
            leg.display = False

    def _hw_open_type(self):
        self._hw_mode = "type"
        self._hw_pending = None
        self._fp_values = self.app.db.hardware_type_values()
        self._fp_current = None
        self._fp_typed = ""
        self.query_one("#fields", OptionList).display = False
        self.query_one("#field-picker", Vertical).display = True
        self.query_one("#fp-list", OptionList).display = True
        self.query_one("#fp-title", Label).update(
            as_text("Hardware type — search or create · Esc when done"))
        flt = self.query_one("#fp-filter", Input)
        flt.value = ""
        self._fp_populate("")
        flt.focus()

    def _hw_open_qty(self, name):
        self._hw_mode = "qty"
        self._hw_pending = name
        self.query_one("#fp-list", OptionList).display = False
        self.query_one("#fp-title", Label).update(
            as_text(f"Quantity for {name} — number, then Enter"))
        flt = self.query_one("#fp-filter", Input)
        flt.value = "1"
        flt.focus()

    def _hw_type_chosen(self, oid):
        if oid == "__NONE__":
            return
        if oid == "__CLEARHW__":
            self._work["hardware"] = []
            self._hw_touched = True
            self._refresh_hw_list()
            self._hw_open_type()
            return
        name = self._fp_typed if oid == "__CREATE__" else oid
        self._hw_open_qty(name)

    def _hw_qty_submit(self):
        raw = (self.query_one("#fp-filter", Input).value or "").strip() or "1"
        try:
            qty = int(raw)
            if qty <= 0:
                raise ValueError
        except ValueError:
            safe_notify(self.app, "Quantity must be a positive whole number.",
                        severity="warning")
            return
        self._work.setdefault("hardware", []).append(
            {"name": self._hw_pending, "qty": qty})
        self._hw_touched = True
        self._hw_pending = None
        self._dirty = True
        self._refresh_hw_list()
        self._hw_open_type()          # loop: add another (Esc to finish)

    def _hw_finish(self):
        self._hw_mode = None
        self._hw_pending = None
        self.query_one("#field-picker", Vertical).display = False
        self.query_one("#fields", OptionList).display = True
        self.query_one("#fp-list", OptionList).display = True
        self._refresh_hw_list()
        self.query_one("#fields", OptionList).focus()

    def action_cursor_down(self):
        ol = self.query_one("#fields", OptionList)
        if ol.option_count:
            ol.highlighted = min((ol.highlighted or 0) + 1, ol.option_count - 1)

    def action_cursor_up(self):
        ol = self.query_one("#fields", OptionList)
        if ol.option_count:
            ol.highlighted = max((ol.highlighted or 0) - 1, 0)

    def _open_picker(self, key):
        if self._picking_key is not None or self._hw_mode is not None:
            return
        parent_field = FIELD_PARENT.get(key)
        if parent_field and not self._work.get(parent_field):
            safe_notify(self.app,
                        f"Choose a {LOOKUP_LABEL[parent_field].lower()} first.",
                        severity="warning")
            self._auto = False
            return
        if key == "sites":
            values = self.app.db.sites_for_client(
                self.app.db.client_id_for(self._work["clients"]))
            title = f"Site for {self._work['clients']} — search or create"
        elif key == "specific_issues":
            values = self.app.db.specific_issues_for_category(
                self.app.db.category_id_for(self._work["issue_categories"]))
            title = (f"Specific issue for {self._work['issue_categories']} "
                     f"— search or create")
        elif key == "severities":
            values = self.app.db.lookup_values("severities")
            title = "Severity — search or create"
        else:
            values = self.app.db.used_values(key)
            title = f"{LOOKUP_LABEL[key]} — search or create"
        # in-pane: swap the field list for the picker; email pane stays put
        self._picking_key = key
        self._fp_values = values
        self._fp_current = self._work.get(key) or None
        self._fp_typed = ""
        self.query_one("#fields", OptionList).display = False
        self.query_one("#field-picker", Vertical).display = True
        self.query_one("#fp-title", Label).update(as_text(title))
        flt = self.query_one("#fp-filter", Input)
        flt.value = ""
        self._fp_populate("")
        flt.focus()

    def _fp_populate(self, flt):
        self._fp_typed = flt.strip()
        ol = self.query_one("#fp-list", OptionList)
        ol.clear_options()
        low = flt.lower()
        pool = list(self._fp_values)
        if self._fp_current and self._fp_current not in pool:
            pool.insert(0, self._fp_current)
        matches = [v for v in pool if low in v.lower()]
        exact = any(v.lower() == self._fp_typed.lower() for v in pool)
        if self._fp_typed and not exact:
            ol.add_option(Option(as_text(f"➕ Create “{self._fp_typed}”"),
                                 id="__CREATE__"))
        for v in matches:
            ol.add_option(Option(as_text(v), id=v))
        # clear-all goes LAST so the create/match option keeps the default
        # highlight — otherwise Enter on a freshly typed part would wipe the list
        if self._hw_mode == "type" and (self._work.get("hardware") or []):
            ol.add_option(Option(as_text("✗ clear all hardware"),
                                 id="__CLEARHW__"))
        if not ol.option_count:
            ol.add_option(Option(as_text("(no matches — type to create)"),
                                 id="__NONE__"))
        else:
            ol.highlighted = 0

    @on(Input.Changed, "#fp-filter")
    def _fp_filter(self, event: Input.Changed):
        if self._hw_mode == "type" or self._picking_key is not None:
            self._fp_populate(event.value)

    @on(Input.Submitted, "#fp-filter")
    def _fp_submit(self):
        if self._hw_mode == "qty":
            self._hw_qty_submit()
            return
        ol = self.query_one("#fp-list", OptionList)
        if ol.highlighted is None:
            return
        oid = ol.get_option_at_index(ol.highlighted).id
        if self._hw_mode == "type":
            self._hw_type_chosen(oid)
        else:
            self._fp_resolve(oid)

    @on(OptionList.OptionSelected, "#fp-list")
    def _fp_selected(self, event: OptionList.OptionSelected):
        if self._hw_mode == "type":
            self._hw_type_chosen(event.option.id)
        elif self._picking_key is not None:
            self._fp_resolve(event.option.id)

    def _fp_move(self, delta):
        ol = self.query_one("#fp-list", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min((ol.highlighted or 0) + delta,
                                        ol.option_count - 1))

    def _fp_resolve(self, oid):
        if oid == "__NONE__":
            return
        key = self._picking_key
        result = self._fp_typed if oid == "__CREATE__" else oid
        self._close_picker()
        self._field_chosen(key, result)

    def _close_picker(self):
        self.query_one("#field-picker", Vertical).display = False
        self.query_one("#fields", OptionList).display = True
        self._picking_key = None

    def _cancel_pick(self):
        key = self._picking_key
        self._close_picker()
        if self._auto:
            # skip this field but keep guiding through the rest
            self._advance_from(key)
        else:
            self.query_one("#fields", OptionList).focus()

    def on_key(self, event):
        # while any in-pane picker (field OR hardware) is up, keep Esc/arrows
        # on the picker rather than backing out of the form
        if self._picking_key is None and self._hw_mode is None:
            return
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            if self._hw_mode is not None:
                self._hw_finish()
            else:
                self._cancel_pick()
        elif event.key == "down" and self._hw_mode != "qty":
            event.stop()
            event.prevent_default()
            self._fp_move(1)
        elif event.key == "up" and self._hw_mode != "qty":
            event.stop()
            event.prevent_default()
            self._fp_move(-1)

    # -- picker results ------------------------------------------------------
    def _field_chosen(self, key, result):
        if result is None:
            self._auto = False
            self.query_one("#fields", OptionList).focus()
            return
        if key in FIELD_CHILD and result != self._work.get(key):
            self._work[FIELD_CHILD[key]] = ""   # parent changed → reset child
        self._work[key] = result
        self._dirty = True
        keys = self._visible()
        self._refresh_fields(keep=keys.index(key) if key in keys else 0)
        self._advance_from(key)

    def _advance_from(self, key):
        """In auto mode, open the next visible field's picker."""
        keys = self._visible()
        idx = keys.index(key) if key in keys else -1
        ol = self.query_one("#fields", OptionList)
        if self._auto and 0 <= idx < len(keys) - 1:
            nxt = idx + 1
            ol.highlighted = nxt
            self._open_picker(keys[nxt])
        else:
            self._auto = False
            ol.focus()

    # -- email link ----------------------------------------------------------
    def action_link_email(self):
        self.app.push_screen(FrontPicker(self.app.db.all_conversations()),
                             self._link_result)

    def _link_result(self, result):
        if result is None:
            return
        if result == "__CLEAR__":
            self._work["front_id"], self._work["front_title"] = None, None
        else:
            self._work["front_id"], self._work["front_title"] = result
        self._dirty = True
        self.query_one("#front-summary", Static).update(self._front_summary())
        self.query_one("#email-head", Static).update(self._email_head())
        self.query_one("#email", ThreadView).show(
            self._work.get("front_id"), self._work.get("front_title") or "")

    def _front_summary(self):
        if self._work.get("front_id"):
            return as_text(f"Linked: {self._work.get('front_title')}  "
                           f"({self._work['front_id']})")
        return as_text("Not linked to a Front conversation (optional).")

    # -- buttons -------------------------------------------------------------
    @on(Button.Pressed)
    def _button(self, event: Button.Pressed):
        bid = event.button.id or ""
        if bid == "link-front":
            self.action_link_email()
        elif bid == "unlink-front":
            self._work["front_id"], self._work["front_title"] = None, None
            self._dirty = True
            self.query_one("#front-summary", Static).update(self._front_summary())
            self.query_one("#email-head", Static).update(self._email_head())
            self.query_one("#email", ThreadView).show(None, "")
        elif bid == "save":
            self.action_save()
        elif bid == "back":
            self.action_back()

    @on(Input.Changed, "#f_hardware")
    @on(TextArea.Changed, "#f_comment")
    def _mark_dirty(self):
        self._dirty = True

    # -- pane focus / layout -------------------------------------------------
    def action_toggle_pane(self):
        if self._layout != "split":
            return
        email = self.query_one("#email", ThreadView)
        focused = self.focused
        in_email = focused is email or (
            focused is not None and email in focused.ancestors)
        if in_email:
            self.query_one("#fields", OptionList).focus()
        else:
            email.focus()

    def action_toggle_layout(self):
        order = ["split", "form", "email"]
        self._layout = order[(order.index(self._layout) + 1) % len(order)]
        self._apply_layout()
        safe_notify(self.app, {"split": "Split view (form + email)",
                               "form": "Form only",
                               "email": "Email only"}[self._layout])

    def _apply_layout(self):
        form = self.query_one("#form")
        email = self.query_one("#email-pane")
        if self._layout == "split":
            form.styles.display = "block"
            email.styles.display = "block"
            form.styles.width = "45%"
            email.styles.width = "55%"
            self.query_one("#fields", OptionList).focus()
        elif self._layout == "form":
            email.styles.display = "none"
            form.styles.display = "block"
            form.styles.width = "100%"
            self.query_one("#fields", OptionList).focus()
        else:  # email only — for reading a long thread
            form.styles.display = "none"
            email.styles.display = "block"
            email.styles.width = "100%"
            self.query_one("#email", ThreadView).focus()

    # -- save / back ---------------------------------------------------------
    def action_save(self):
        work = dict(self._work)
        work["comment"] = self.query_one("#f_comment", TextArea).text
        if self._hw_touched:
            work["hardware"] = self._work.get("hardware", [])
            work.pop("hardware_replaced", None)   # summary is derived on save
        else:
            # hardware not edited: leave structured rows + legacy text untouched
            work.pop("hardware", None)
        ok, msg = self.app.db.save_entry(work, self._eid)
        if ok:
            self.dismiss(True)
        else:
            safe_notify(self.app, msg, severity="error", title="Not saved")

    def action_back(self):
        if self._dirty:
            self.app.push_screen(
                ConfirmScreen("Discard changes?"),
                lambda ok: self.dismiss(False) if ok else None)
        else:
            self.dismiss(False)


# ===========================================================================
# Entries list
# ===========================================================================
COLUMNS = [
    ("ID", "id", 5), ("Client", "client", 16),
    ("Site", "site", 12), ("Category", "issue_category", 14),
    ("Specific issue", "specific_issue", 22), ("Severity", "severity", 9),
]


class EntriesScreen(Screen):
    AUTO_FOCUS = "#table"

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Menu"),
        Binding("a", "add", "Add entry"),
        Binding("A", "add_alert", "Alert"),
        Binding("e", "edit", "Edit"),
        Binding("d", "delete", "Delete"),
        Binding("v", "thread", "Email"),
        Binding("slash", "focus_filter", "Filter"),
        Binding("r", "refresh", "Reload"),
        Binding("j,down", "row_down", "Down", show=False),
        Binding("k,up", "row_up", "Up", show=False),
    ]

    def __init__(self):
        super().__init__()
        self._all = []
        self._shown = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="stats", classes="bar")
        yield Input(placeholder="filter entries…", id="filter")
        yield DataTable(id="table", zebra_stripes=True, cursor_type="row")
        yield Static(id="detail", classes="detail")
        yield Footer()

    def on_mount(self):
        self.title = "Entries"
        table = self.query_one("#table", DataTable)
        for head, _key, width in COLUMNS:
            table.add_column(head, width=width)
        self.refresh_data()

    def refresh_data(self):
        table = self.query_one("#table", DataTable)
        prev = self._current()
        prev_id = prev["id"] if prev else None
        prev_row = table.cursor_row if table.row_count else 0
        self._all = self.app.db.entries()
        self._apply_filter(self.query_one("#filter", Input).value)
        self._update_stats()
        self._restore_cursor(prev_id, prev_row)

    def _restore_cursor(self, prev_id, prev_row):
        if not self._shown:
            return
        target = None
        if prev_id is not None:
            for i, e in enumerate(self._shown):
                if e["id"] == prev_id:
                    target = i
                    break
        if target is None:
            target = min(prev_row, len(self._shown) - 1)
        self.query_one("#table", DataTable).move_cursor(row=target, animate=False)

    def _apply_filter(self, flt):
        flt = (flt or "").lower().strip()
        keys = ("client", "site", "issue_category", "specific_issue",
                "severity", "hardware_replaced", "front_title", "comment")
        if flt:
            self._shown = [e for e in self._all
                           if any(flt in str(e.get(k) or "").lower() for k in keys)]
        else:
            self._shown = list(self._all)
        table = self.query_one("#table", DataTable)
        table.clear()
        for e in self._shown:
            table.add_row(
                as_text(e["id"]),
                as_text(e["client"] or "—"), as_text(e["site"] or "—"),
                as_text(e["issue_category"] or "—"),
                as_text(e["specific_issue"] or "—"),
                sev_text(e["severity"] or "—"), key=str(e["id"]),
            )
        self._update_detail()

    def _update_stats(self):
        db = self.app.db
        self.query_one("#stats", Static).update(as_text(
            f"{len(self._all)} entries · {db.conversation_count()} Front cached · "
            f"{db.unlinked_count()} unlinked"))

    def _current(self):
        table = self.query_one("#table", DataTable)
        idx = table.cursor_row
        if 0 <= idx < len(self._shown):
            return self._shown[idx]
        return None

    def _update_detail(self):
        e = self._current()
        if not e:
            self.query_one("#detail", Static).update("")
            return
        front = (f"{e['front_title']} ({e['front_id']})"
                 if e["front_id"] else "—")
        self.query_one("#detail", Static).update(as_text(
            f"#{e['id']}  {e['created_at']}"
            f"   Hardware: {e['hardware_replaced'] or '—'}   Front: {front}\n"
            f"Comment: {e['comment'] or '—'}"))

    @on(Input.Changed, "#filter")
    def _filtered(self, event: Input.Changed):
        self._apply_filter(event.value)

    @on(Input.Submitted, "#filter")
    def _filter_done(self):
        self.query_one("#table", DataTable).focus()

    @on(DataTable.RowHighlighted, "#table")
    def _row_moved(self):
        self._update_detail()

    @on(DataTable.RowSelected, "#table")
    def _row_selected(self):
        self.action_edit()

    def action_row_down(self):
        t = self.query_one("#table", DataTable)
        if t.row_count:
            t.move_cursor(row=min(t.cursor_row + 1, t.row_count - 1), animate=False)

    def action_row_up(self):
        t = self.query_one("#table", DataTable)
        if t.row_count:
            t.move_cursor(row=max(t.cursor_row - 1, 0), animate=False)

    def action_focus_filter(self):
        self.query_one("#filter", Input).focus()

    def action_refresh(self):
        self.refresh_data()
        safe_notify(self.app, "Reloaded.")

    def action_add(self):
        self.app.push_screen(EntryForm(blank_work(), None, "New entry"),
                             self._after)

    def action_add_alert(self):
        self.app.push_screen(EntryForm(alert_work(), None, "New alert"),
                             self._after)

    def action_edit(self):
        e = self._current()
        if not e:
            return
        w = work_from_entry(e)
        w["hardware"] = self.app.db.entry_hardware(e["id"])
        self.app.push_screen(
            EntryForm(w, e["id"], f"Edit entry #{e['id']}"),
            self._after)

    def _after(self, saved):
        if saved:
            self.refresh_data()
            safe_notify(self.app, "Saved.")

    def action_delete(self):
        e = self._current()
        if not e:
            return
        self.app.push_screen(
            ConfirmScreen(f"Delete entry #{e['id']}?"),
            lambda ok: self._do_delete(e["id"]) if ok else None)

    def _do_delete(self, eid):
        self.app.db.delete_entry(eid)
        self.refresh_data()
        safe_notify(self.app, f"Deleted entry #{eid}.")

    def action_thread(self):
        e = self._current()
        if e and e["front_id"]:
            self.app.push_screen(ThreadScreen(e["front_id"],
                                              e["front_title"] or ""))
        else:
            safe_notify(self.app, "No Front conversation linked to this entry.",
                        severity="warning")


# ===========================================================================
# Process unlinked conversations
# ===========================================================================
class ProcessScreen(Screen):
    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Menu"),
        Binding("a", "alert", "Log as alert"),
        Binding("v", "thread", "Read email"),
        Binding("j,down", "list_down", "Down", show=False),
        Binding("k,up", "list_up", "Up", show=False),
    ]

    def __init__(self):
        super().__init__()
        self._rows = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static(id="process-count", classes="bar")
        yield OptionList(id="process-list")
        yield Footer()

    def on_mount(self):
        self.title = "New entry from Front"
        self._reload()
        self.query_one("#process-list", OptionList).focus()

    @on(OptionList.OptionSelected, "#process-list")
    def _selected(self):
        self.action_create()

    def _reload(self):
        ol = self.query_one("#process-list", OptionList)
        prev = ol.highlighted if ol.option_count else 0
        self._rows = self.app.db.unlinked_rows()
        ol.clear_options()
        for cid, subject, created in self._rows:
            ol.add_option(Option(as_text(conv_label(subject, cid, created))))
        msg = (f"{len(self._rows)} conversations not yet linked"
               if self._rows else "Nothing to process — Sync from the menu first")
        self.query_one("#process-count", Static).update(
            as_text(f"{msg}   ·   Enter new entry · a alert · v read email"))
        if self._rows:
            ol.highlighted = min(prev if prev is not None else 0,
                                 len(self._rows) - 1)

    def _current(self):
        ol = self.query_one("#process-list", OptionList)
        if ol.highlighted is None or not self._rows:
            return None
        cid, subject, _created = self._rows[ol.highlighted]
        return cid, subject

    def action_list_down(self):
        ol = self.query_one("#process-list", OptionList)
        if ol.option_count:
            ol.highlighted = min((ol.highlighted or 0) + 1, ol.option_count - 1)

    def action_list_up(self):
        ol = self.query_one("#process-list", OptionList)
        if ol.option_count:
            ol.highlighted = max((ol.highlighted or 0) - 1, 0)

    def action_create(self):
        front = self._current()
        if not front:
            return
        work = blank_work()
        work["front_id"], work["front_title"] = front
        self.app.push_screen(
            EntryForm(work, None, "New entry from Front"), self._after)

    def _after(self, saved):
        if saved:
            safe_notify(self.app, "Entry created.")
            self._reload()

    def action_alert(self):
        front = self._current()
        if not front:
            return
        ok, msg = self.app.db.save_entry(alert_work(front))
        safe_notify(self.app, "Logged as alert." if ok else msg,
                    severity="information" if ok else "error")
        if ok:
            self._reload()

    def action_thread(self):
        front = self._current()
        if front:
            self.app.push_screen(ThreadScreen(front[0], front[1]))


# ===========================================================================
# Review — ticketed threads that got new customer activity
# ===========================================================================
class ReviewScreen(Screen):
    """Walk conversations that already have a ticket AND received new inbound
    messages since we last accounted for them. For each: keep as-is, update the
    existing ticket, or open a new ticket on the same thread."""

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", "Menu"),
        Binding("s", "keep", "Keep (reviewed)"),
        Binding("u", "update", "Update ticket"),
        Binding("space", "update", "Update ticket", show=False),
        Binding("n", "new", "New ticket"),
        Binding("v", "thread", "Read full email"),
        Binding("b", "baseline", "Clear never-reviewed"),
        Binding("f", "refresh_front", "Re-sync"),
        Binding("j,down", "list_down", "Down", show=False),
        Binding("k,up", "list_up", "Up", show=False),
    ]

    def __init__(self):
        super().__init__()
        self._rows = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static(id="review-count", classes="bar")
        with Horizontal(id="review-split"):
            with Vertical(id="review-left"):
                yield OptionList(id="review-list")
                yield Static(
                    "s keep · u / Space update · n new ticket · "
                    "v full email · b clear never-reviewed · f re-sync · Esc menu",
                    classes="dim detail")
            with Vertical(id="review-email-pane"):
                yield Static(as_text("✉  select a thread"),
                             id="review-email-head", classes="bar")
                yield ThreadView(id="review-email")
        yield Footer()

    def on_mount(self):
        self.title = "Review threads with new activity"
        self._reload()
        self.query_one("#review-list", OptionList).focus()

    def _describe(self, r):
        extra = "" if r["entry_count"] == 1 else f" · {r['entry_count']} tickets"
        sc = f" · {r['status_category']}" if r.get("status_category") else ""
        if r.get("reviewed_at"):
            when = datetime.fromtimestamp(r["reviewed_at"]).strftime("%Y-%m-%d")
            state = f"last reviewed {when} · new message since"
        else:
            state = "never reviewed"
        return state, sc, extra

    def _reload(self):
        ol = self.query_one("#review-list", OptionList)
        prev = ol.highlighted if ol.option_count else 0
        self._rows = self.app.db.review_candidates()
        ol.clear_options()
        for r in self._rows:
            state, sc, extra = self._describe(r)
            text = Text.assemble(
                (r["subject"] or "(no subject)", "bold"),
                (f"\n     {state}{sc}{extra}", "dim"))
            ol.add_option(Option(text))
        if self._rows:
            n_rev = sum(1 for r in self._rows if r.get("reviewed_at"))
            n_new = len(self._rows) - n_rev
            bits = []
            if n_rev:
                bits.append(f"{n_rev} with new messages")
            if n_new:
                bits.append(f"{n_new} never reviewed")
            msg = f"{len(self._rows)} ticketed thread(s) to review — " + \
                  ", ".join(bits)
            ol.highlighted = min(prev if prev is not None else 0,
                                 len(self._rows) - 1)
            self._preview()
        else:
            msg = ("Nothing to review. Press  f  to re-sync conversation "
                   "activity from Front, or Sync from the menu.")
            self.query_one("#review-email", ThreadView).show(None, "")
            self.query_one("#review-email-head", Static).update(
                as_text("✉  nothing to review"))
        self.query_one("#review-count", Static).update(as_text(msg))

    @on(OptionList.OptionHighlighted, "#review-list")
    def _on_highlight(self):
        self._preview()

    def _email_header_text(self, r, newest_email_ts=None):
        subject = r["subject"] or "(no subject)"
        parts = [f"✉  {subject}"]
        if r.get("reviewed_at"):
            rev = datetime.fromtimestamp(r["reviewed_at"]).strftime("%Y-%m-%d")
            parts.append(f"last reviewed {rev}")
        else:
            parts.append("never reviewed")
        if newest_email_ts:
            when = datetime.fromtimestamp(newest_email_ts).strftime("%Y-%m-%d %H:%M")
            parts.append(f"last email {when}")
        return "   ·   ".join(parts)

    def _preview(self):
        """Show the highlighted thread on the right, marking where the last
        review ended so the new emails below are obvious."""
        r = self._current()
        if not r:
            return
        # last-reviewed comes from the row (no fetch); last-email is added once
        # the thread loads (see _thread_loaded).
        self.query_one("#review-email-head", Static).update(
            as_text(self._email_header_text(r)))
        self.query_one("#review-email", ThreadView).show(
            r["cid"], r["subject"] or "",
            reviewed_after=r.get("reviewed_message_id"))

    @on(ThreadView.Loaded, "#review-email")
    def _thread_loaded(self, event: ThreadView.Loaded):
        """The preview fetch has landed — add the newest message's time to the
        header (free: reuses the messages we just pulled)."""
        r = self._current()
        if not r or event.cid != r["cid"]:
            return
        self.query_one("#review-email-head", Static).update(
            as_text(self._email_header_text(r, event.newest_ts)))

    def _current(self):
        ol = self.query_one("#review-list", OptionList)
        if ol.highlighted is None or not self._rows:
            return None
        return self._rows[ol.highlighted]

    def action_list_down(self):
        ol = self.query_one("#review-list", OptionList)
        if ol.option_count:
            ol.highlighted = min((ol.highlighted or 0) + 1, ol.option_count - 1)

    def action_list_up(self):
        ol = self.query_one("#review-list", OptionList)
        if ol.option_count:
            ol.highlighted = max((ol.highlighted or 0) - 1, 0)

    def action_keep(self):
        r = self._current()
        if not r:
            return
        self.app.db.set_reviewed(r["cid"], r["last_message_id"])
        safe_notify(self.app, "Marked reviewed — no change.")
        self._reload()

    def action_baseline(self):
        n = sum(1 for r in self._rows if r["never_reviewed"])
        if not n:
            safe_notify(self.app, "No never-reviewed threads to clear.")
            return
        self.app.push_screen(
            ConfirmScreen(f"Mark {n} never-reviewed thread(s) as reviewed? "
                          f"(threads with genuinely new messages stay.)"),
            self._do_baseline)

    def _do_baseline(self, ok):
        if ok:
            n = self.app.db.baseline_unreviewed()
            safe_notify(self.app, f"Cleared {n} never-reviewed thread(s).")
            self._reload()

    def action_update(self):
        r = self._current()
        if not r:
            return
        eid = self.app.db.latest_entry_id_for(r["cid"])
        entry = next((e for e in self.app.db.entries() if e["id"] == eid), None)
        if not entry:
            return
        self._pending = r
        w = work_from_entry(entry)
        w["hardware"] = self.app.db.entry_hardware(eid)
        self.app.push_screen(
            EntryForm(w, eid, f"Update ticket #{eid}"), self._after_update)

    def _after_update(self, saved):
        if saved and getattr(self, "_pending", None):
            self.app.db.set_reviewed(self._pending["cid"],
                                     self._pending["last_message_id"])
            safe_notify(self.app, "Ticket updated.")
        self._reload()

    def action_new(self):
        r = self._current()
        if not r:
            return
        work = blank_work()
        work["front_id"] = r["cid"]
        work["front_title"] = r["subject"]
        # issue_since stays NULL: the id-based trigger has no message timestamp.
        # The reviewer can note the split point in the comment if it matters.
        self._pending = r
        self.app.push_screen(
            EntryForm(work, None, "New ticket on this thread"),
            self._after_new)

    def _after_new(self, saved):
        if saved and getattr(self, "_pending", None):
            self.app.db.set_reviewed(self._pending["cid"],
                                     self._pending["last_message_id"])
            safe_notify(self.app, "New ticket created on the same thread.")
        self._reload()

    def action_thread(self):
        r = self._current()
        if r:
            self.app.push_screen(ThreadScreen(r["cid"], r["subject"] or ""))

    def action_refresh_front(self):
        if not self.app.front.enabled:
            safe_notify(self.app, "No API key set — can't refresh from Front.",
                        severity="warning")
            return
        safe_notify(self.app, "Re-syncing conversation activity from Front…")
        self._pull()

    @work(thread=True, exclusive=True)
    def _pull(self):
        """Re-sync the conversation list (refreshes waiting_since etc). This is
        the cheap list endpoint — no per-message fetches."""
        db = Database(self.app.db.path)
        now = datetime.now().isoformat(timespec="seconds")
        try:
            after_ts = datetime.strptime(config.START_DATE, "%Y-%m-%d").timestamp()
        except ValueError:
            after_ts = None
        count = 0
        try:
            for conv in self.app.front.conversations(after_ts):
                db.upsert_conversation(conv, now)
                count += 1
                if count % 50 == 0:
                    db.commit()
            db.commit()
        except Exception as e:  # noqa: BLE001
            self.app.call_from_thread(
                safe_notify, self.app, f"Refresh failed: {e}", severity="error")
            db.close()
            return
        db.close()
        self.app.call_from_thread(self._pull_done, count)

    def _pull_done(self, count):
        self._reload()
        safe_notify(self.app, f"Re-synced {count} conversations.")


# ===========================================================================
# Menu (landing)
# ===========================================================================
class MenuScreen(Screen):
    MENU = [
        ("New entry", "log a support ticket", "add"),
        ("Browse & edit entries", "view, filter, edit everything logged",
         "entries"),
        ("New entry from a Front conversation",
         "turn an unlinked email into an entry", "process"),
        ("Review threads with new activity",
         "ticketed threads that got new customer messages", "review"),
        ("Sync Front conversations", "pull the latest emails from Front", "sync"),
        ("Quit", "", "quit"),
    ]

    BINDINGS = [
        Binding("1", "pick(0)", "1", show=False),
        Binding("2", "pick(1)", "2", show=False),
        Binding("3", "pick(2)", "3", show=False),
        Binding("4", "pick(3)", "4", show=False),
        Binding("5", "pick(4)", "5", show=False),
        Binding("6", "pick(5)", "6", show=False),
        Binding("q", "pick(5)", "Quit", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Issue Tracker", id="menu-title")
        yield Static("Log support tickets and equipment activity, and keep a "
                     "searchable history independent of Front.",
                     id="menu-desc", classes="dim")
        yield OptionList(id="menu-list")
        yield Static(id="menu-sub", classes="dim")
        yield Static("Pick a number, or ↑/↓ then Enter.", id="menu-hint",
                     classes="dim")
        yield Footer()

    def on_mount(self):
        self.title = "Issue Tracker"
        ol = self.query_one("#menu-list", OptionList)
        for i, (label, desc, _action) in enumerate(self.MENU, start=1):
            text = Text.assemble((f"  {i}.  ", "bold"), (label, "bold"))
            if desc:
                text.append(f"\n         {desc}", "dim")
            ol.add_option(Option(text))
        ol.highlighted = 0
        ol.focus()
        self._update_sub()

    def _update_sub(self):
        db = self.app.db
        key = "set" if self.app.front.enabled else "not set (sync/email disabled)"
        self.query_one("#menu-sub", Static).update(as_text(
            f"{db.entry_count()} entries · {db.conversation_count()} conversations "
            f"cached · Front API key {key}"))

    @on(OptionList.OptionSelected, "#menu-list")
    def _selected(self, event: OptionList.OptionSelected):
        self._dispatch(event.option_index)

    def action_pick(self, index):
        self._dispatch(index)

    def _dispatch(self, index):
        action = self.MENU[index][2]
        if action == "add":
            self.app.push_screen(EntryForm(blank_work(), None, "New entry"),
                                 lambda _r: self._update_sub())
        elif action == "entries":
            self.app.push_screen(EntriesScreen(), lambda _r: self._update_sub())
        elif action == "process":
            self.app.push_screen(ProcessScreen(), lambda _r: self._update_sub())
        elif action == "review":
            self.app.push_screen(ReviewScreen(), lambda _r: self._update_sub())
        elif action == "sync":
            self.action_sync()
        elif action == "quit":
            self.app.exit()

    def action_sync(self):
        if not self.app.front.enabled:
            safe_notify(self.app, "No API key set — sync disabled.",
                        severity="warning")
            return
        safe_notify(self.app, "Syncing Front conversations…")
        self._sync()

    @work(thread=True, exclusive=True)
    def _sync(self):
        try:
            after_ts = datetime.strptime(config.START_DATE, "%Y-%m-%d").timestamp()
        except ValueError:
            self.app.call_from_thread(
                safe_notify, self.app,
                f"START_DATE {config.START_DATE!r} is not YYYY-MM-DD",
                severity="error")
            return
        front = self.app.front
        db = Database(self.app.db.path)
        now = datetime.now().isoformat(timespec="seconds")
        count = 0
        try:
            for conv in front.conversations(after_ts):
                db.upsert_conversation(conv, now)
                count += 1
                if count % 50 == 0:
                    db.commit()
            db.commit()
        except Exception as e:  # noqa: BLE001
            self.app.call_from_thread(
                safe_notify, self.app, f"Sync failed: {e}", severity="error")
            db.close()
            return
        db.close()
        self.app.call_from_thread(self._sync_done, count)

    def _sync_done(self, count):
        self._update_sub()
        safe_notify(self.app, f"Synced {count} conversations.")


# ===========================================================================
# App
# ===========================================================================
class TrackerApp(App):
    CSS = """
    Screen { background: $surface; }

    #menu-title { text-style: bold; color: $accent; padding: 1 2 0 2; }
    #menu-desc { padding: 0 2 1 2; }
    #menu-list { height: auto; margin: 0 1; border: tall $panel-darken-2; }
    #menu-sub { padding: 1 2 0 2; }
    #menu-hint { padding: 0 2 1 2; }

    .bar { padding: 0 1; color: $text-muted; background: $boost; height: 1; }
    .detail {
        padding: 0 1; color: $text-muted; height: 2;
        border-top: solid $panel-darken-1;
    }
    #filter { margin: 0 1; border: tall $primary-darken-2; }
    #table { height: 1fr; }

    #ticket { height: 1fr; }
    #form { width: 45%; padding: 0 1; border-right: solid $panel-darken-1; }
    #form:focus-within { border-right: solid $accent; }
    #form-title { text-style: bold; color: $accent; margin-bottom: 1; }
    #fields {
        height: auto; max-height: 60%; border: tall $panel-darken-2;
        margin-bottom: 1;
    }
    #fields:focus { border: tall $accent; }
    #field-picker { display: none; height: auto; margin-bottom: 1; }
    #fp-title { text-style: bold; color: $accent; }
    #fp-filter { border: tall $primary-darken-2; }
    #fp-list { height: auto; max-height: 50%; border: tall $panel-darken-2; }
    #hw-list { padding: 0 0 1 0; color: $text; }
    #hw-legacy { padding: 0 0 1 0; }
    .linkrow { height: auto; margin-top: 1; }
    .linkrow Button { margin-right: 2; }
    #front-summary { color: $text-muted; }
    #form TextArea { height: 5; }
    #form-buttons { height: auto; margin-top: 1; }
    #form-buttons Button { margin-right: 2; }

    #email-pane { width: 55%; padding: 0 0 0 1; }
    #email-pane:focus-within #email-head { color: $accent; text-style: bold; }
    #email { height: 1fr; }
    #email:focus { border-left: tall $accent; }
    .pad { padding: 1 1; }

    #review-split { height: 1fr; }
    #review-left { width: 45%; padding: 0 1; border-right: solid $panel-darken-1; }
    #review-list { height: 1fr; border: tall $panel-darken-2; }
    #review-list:focus { border: tall $accent; }
    #review-email-pane { width: 55%; padding: 0 0 0 1; }
    #review-email { height: 1fr; }
    .review-divider { color: $warning; text-style: bold; padding: 1 0; }

    ConfirmScreen, ValuePicker, FrontPicker { align: center middle; }
    #dialog {
        width: 64; max-width: 90%; height: auto; max-height: 90%;
        padding: 1 2; background: $panel; border: round $accent;
    }
    #dialog-title { text-style: bold; color: $accent; margin-bottom: 1; }
    #dialog Input { width: 100%; }
    #dialog-buttons { height: auto; margin-top: 1; align: right middle; }
    #dialog-buttons Button { margin-left: 2; }
    ValuePicker > #dialog, FrontPicker > #dialog { height: 80%; }
    #vp-list, #picker-list { height: 1fr; border: tall $panel-darken-2; }

    .dim { color: $text-muted; text-style: dim; }
    .error { color: $error; padding: 1 2; }

    .msg { height: auto; margin: 1 0 0 0; padding: 0 1;
           border-left: thick $panel-darken-2; }
    .msg.inbound  { border-left: thick $success; }
    .msg.outbound { border-left: thick $primary; }
    .msg-head { text-style: bold; color: $text; }
    .msg-body { padding: 0 0 1 0; }
    .quoted { margin: 0 0 1 0; }
    """

    BINDINGS = [Binding("ctrl+q", "quit", "Quit")]

    def __init__(self, db_path):
        super().__init__()
        self.db = Database(db_path)
        self.front = FrontClient(config.FRONT_API_KEY, config.FRONT_BASE_URL)

    def on_mount(self):
        try:
            self.theme = "nord"
        except Exception:  # noqa: BLE001
            pass
        self.push_screen(MenuScreen())


def main():
    parser = argparse.ArgumentParser(description="Textual Front issue tracker")
    parser.add_argument("--db", default=config.DB_PATH,
                        help="path to the database")
    args = parser.parse_args()
    TrackerApp(args.db).run()
