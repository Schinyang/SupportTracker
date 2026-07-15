"""
Pure helpers for turning Front message payloads into readable text — no UI and
no network, so they're trivial to unit-test and reuse.
"""

import html as _html
import os
import re
import shutil
from datetime import datetime
from html.parser import HTMLParser


# --------------------------------------------------------------------------
# HTML -> plain text
# --------------------------------------------------------------------------
class _TextExtractor(HTMLParser):
    _BREAK_AFTER = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1
        elif tag in self._BREAK_AFTER:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(s):
    if not s:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(s)
        text = "".join(parser.parts)
    except Exception:  # noqa: BLE001 - crude fallback
        text = re.sub(r"<[^>]+>", " ", s)
    text = _html.unescape(text)
    out, blank = [], False
    for ln in text.splitlines():
        ln = ln.rstrip()
        if ln == "":
            if not blank:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    return "\n".join(out).strip()


# --------------------------------------------------------------------------
# Quoted-reply trimming
# --------------------------------------------------------------------------
_QUOTE_LINE = re.compile(r"^\s*>")


def strip_quoted(text):
    """Split a message body into (visible_new_text, quoted_tail)."""
    lines = text.split("\n")
    cut = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if _QUOTE_LINE.match(ln):
            cut = i; break
        if re.match(r"^\s*On\b.*\bwrote:\s*$", ln):
            cut = i; break
        if re.match(r"^\s*-{2,}\s*Original Message\s*-{2,}", ln, re.IGNORECASE):
            cut = i; break
        if re.match(r"^_{10,}\s*$", s):
            cut = i; break
        if re.match(r"^\s*From:\s", ln):
            window = " ".join(lines[i:i + 5]).lower()
            if "sent:" in window or "subject:" in window or "to:" in window:
                cut = i; break
        if s == "--":
            cut = i; break
    if cut is None:
        return text.rstrip(), ""
    visible = "\n".join(lines[:cut]).rstrip()
    hidden = "\n".join(lines[cut:]).strip()
    if not visible.strip():
        visible = "(no new text — message is only quoted history)"
    return visible, hidden


# --------------------------------------------------------------------------
# Message field formatting
# --------------------------------------------------------------------------
def msg_sender(m):
    a = m.get("author") or {}
    name = " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x).strip()
    if name:
        return name
    if a.get("email"):
        return a["email"]
    for r in (m.get("recipients") or []):
        if r.get("role") == "from" and r.get("handle"):
            return r["handle"]
    return "(unknown sender)"


def msg_body(m):
    body = (m.get("text") or "").strip()
    if not body:
        body = html_to_text(m.get("body") or "")
    return body.strip() or "(no text content)"


def msg_header(m):
    inbound = bool(m.get("is_inbound"))
    arrow = "▼ IN " if inbound else "▲ OUT"
    when = ""
    ts = m.get("created_at")
    if ts:
        try:
            when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError, TypeError):
            pass
    head = f"{arrow}  {msg_sender(m)}"
    return head + (f"  ·  {when}" if when else "")


def thread_plaintext(msgs):
    """Full thread as plain text for an external editor/pager."""
    out = []
    for m in msgs:
        out.append(msg_header(m).replace("▼ IN ", "INBOUND  ")
                   .replace("▲ OUT", "OUTBOUND"))
        out.append("-" * 60)
        out.append(msg_body(m))
        out.append("")
        out.append("=" * 60)
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------
# Misc display helpers
# --------------------------------------------------------------------------
def fmt_when(created):
    if not created:
        return ""
    try:
        return datetime.fromtimestamp(created).strftime("%Y-%m-%d")
    except (ValueError, OSError, TypeError):
        return ""


def conv_label(subject, cid, created):
    label = f"{subject}  ·  {cid}"
    when = fmt_when(created)
    return label + (f"  ({when})" if when else "")


def pick_editor():
    """A command list for an external viewer; honours $VISUAL/$EDITOR else nvim/vim/less."""
    for env in ("VISUAL", "EDITOR"):
        val = os.environ.get(env)
        if val:
            parts = val.split()
            exe = shutil.which(parts[0])
            if exe:
                return [exe] + parts[1:]
    for name, args in (("nvim", ["-R"]), ("vim", ["-R"]), ("less", ["-R"])):
        exe = shutil.which(name)
        if exe:
            return [exe] + args
    return None
