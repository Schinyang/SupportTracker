#!/usr/bin/env python3
"""
Generate a weekly support report from the tracker database (read-only) as a
professional Word document you can attach to an email.

Examples:
  python3 report.py                          # last 7 days -> support_report_*.docx
  python3 report.py --days 30
  python3 report.py --since 2025-06-01 --until 2025-06-30
  python3 report.py --out board_update.docx
  python3 report.py --top 15                 # longer ranking lists
  python3 report.py --text                   # quick preview in the terminal

Requires python-docx for the Word output:  pip install python-docx
(The --text preview needs no extra packages.)

Alerts / anything with severity "Invalid" are excluded from every insight and
summarised on their own at the bottom.
"""

import argparse
from collections import Counter
from datetime import datetime

import report_common as rc

SEV_ORDER = ["Critical", "High", "Medium", "Low"]
SEV_TINT = {"Critical": "F4CCCC", "High": "FCE5CD",
            "Medium": "FFF2CC", "Low": "D9EAD3"}


def pct(n, total):
    return f"{(100 * n / total):.0f}%" if total else "0%"


# --------------------------------------------------------------------------
# compute all the numbers once; renderers consume this
# --------------------------------------------------------------------------
def compute(entries, prev_issue_count, start, end, top):
    issues = [e for e in entries if e["severity"] != rc.INVALID]
    alerts = [e for e in entries if e["severity"] == rc.INVALID]
    n = len(issues)
    span_days = max(1, round((end - start).total_seconds() / 86400))

    sev = Counter(e["severity"] for e in issues)
    serious_rows = [e for e in issues if e["severity"] in ("Critical", "High")]
    hw = [e for e in issues if (e["hardware_replaced"] or "").strip()]
    by_day = Counter(e["event_dt"].date()
                     for e in issues if e.get("event_dt"))
    busiest = by_day.most_common(1)[0] if by_day else None

    delta = n - prev_issue_count
    if prev_issue_count:
        arrow = "up" if delta > 0 else "down" if delta < 0 else "no change"
        trend = f"{delta:+d} ({pct(abs(delta), prev_issue_count)} {arrow}) " \
                f"vs previous {span_days} days ({prev_issue_count})"
    else:
        trend = "no prior-period data to compare"

    def top_list(counter, k=top):
        return counter.most_common(k), len(counter)

    hotspots = Counter((e["client"], e["site"]) for e in issues)
    repeats = [(f"{s} ({c})", k) for (c, s), k in hotspots.most_common() if k > 1]

    return {
        "start": start, "end": end, "span_days": span_days,
        "generated": datetime.now(), "n": n, "trend": trend,
        "serious_count": len(serious_rows),
        "alerts": alerts,
        "distinct": (len({e["client"] for e in issues}),
                     len({(e["client"], e["site"]) for e in issues}),
                     len({e["category"] for e in issues}),
                     len({e["specific"] for e in issues})),
        "hw_count": len(hw), "busiest": busiest,
        "sev": sev,
        "serious_rows": sorted(serious_rows,
                               key=lambda r: (r["severity"] != "Critical",
                                              r["event_at"] or 0)),
        "serious_by_specific": top_list(Counter(e["specific"] for e in serious_rows)),
        "serious_by_site": top_list(
            Counter(f"{e['site']} ({e['client']})" for e in serious_rows)),
        "serious_by_category": top_list(Counter(e["category"] for e in serious_rows)),
        "top_specific": top_list(
            Counter(f"{e['specific']} — {e['category']}" for e in issues)),
        "top_category": top_list(Counter(e["category"] for e in issues)),
        "top_site": top_list(Counter(f"{e['site']} ({e['client']})" for e in issues)),
        "top_client": top_list(Counter(e["client"] for e in issues)),
        "hotspots": repeats[:top],
        "hw_tally": Counter((e["hardware_replaced"] or "").strip()
                            for e in hw).most_common(top),
        "recurring": [(k, v) for k, v in
                      Counter(e["specific"] for e in issues).most_common()
                      if v > 1][:top],
        "top": top,
    }


# --------------------------------------------------------------------------
# text preview (no dependencies)
# --------------------------------------------------------------------------
def render_text(d):
    n = d["n"]

    def bar(x, mx, w=22):
        return "▇" * max(1, round(x / mx * w)) if mx and x else ""

    def rank(pairs_total, total, width=40):
        pairs, extra_total = pairs_total
        if not pairs:
            return ["  (none)"]
        mx = pairs[0][1]
        out = []
        for name, c in pairs:
            nm = name if len(name) <= width else name[:width - 1] + "…"
            out.append(f"  {nm:<{width}} {bar(c, mx):<22} {c:>3} ({pct(c, total)})")
        if extra_total - len(pairs) > 0:
            out.append(f"  … and {extra_total - len(pairs)} more")
        return out

    L = [f"# Support Report",
         f"_{d['start']:%Y-%m-%d %H:%M} → {d['end']:%Y-%m-%d %H:%M} "
         f"(~{d['span_days']} days, by issue date)_",
         f"_Generated {d['generated']:%Y-%m-%d %H:%M}_"]
    if d.get("client"):
        L.append(f"_Client: {d['client']}_")
    L.append("")
    if n == 0 and not d["alerts"]:
        return "\n".join(L + ["No entries were logged in this period."])
    cl, si, ca, sp = d["distinct"]
    L += ["## Overview",
          f"- Issues logged: {n}  ({d['trend']})",
          f"- High / Critical: {d['serious_count']} ({pct(d['serious_count'], n)})",
          f"- Alerts ignored (Invalid): {len(d['alerts'])}",
          f"- Distinct clients: {cl} · sites: {si} · categories: {ca} · "
          f"specific issues: {sp}",
          f"- Hardware replacements: {d['hw_count']}"]
    if d["busiest"]:
        L.append(f"- Busiest day: {d['busiest'][0]:%Y-%m-%d} "
                 f"({d['busiest'][1]} issues)")
    L.append("")
    L.append("## Severity breakdown")
    mx = max([d["sev"].get(s, 0) for s in SEV_ORDER] + [0])
    for s in SEV_ORDER:
        c = d["sev"].get(s, 0)
        L.append(f"  {s:<9} {bar(c, mx):<22} {c:>3} ({pct(c, n)})")
    L.append("")
    L.append(f"## High & Critical issues — {len(d['serious_rows'])}")
    for e in d["serious_rows"]:
        when = e.get("event_dt") or d["start"]
        L.append(f"  [{e['severity']:<8}] {when:%Y-%m-%d}  {e['client']} · "
                 f"{e['site']} · {e['category']} → {e['specific']}")
    if d["serious_rows"]:
        L.append("  Most frequent among these:")
        L += ["  " + x for x in rank(d["serious_by_specific"], d["serious_count"])]
    L.append("")
    L.append("## Most frequent issues")
    L.append(" Specific issue:")
    L += rank(d["top_specific"], n, width=44)
    L.append(" Category:")
    L += rank(d["top_category"], n)
    L.append("")
    L.append("## Most common sites & clients")
    L.append(" Sites:")
    L += rank(d["top_site"], n)
    L.append(" Clients:")
    L += rank(d["top_client"], n)
    if d["hotspots"]:
        L.append(" Repeat hotspots (same site >1):")
        for name, k in d["hotspots"]:
            L.append(f"  {name:<40} {k:>3}")
    L.append("")
    L.append(f"## Hardware replacements — {d['hw_count']}")
    for name, k in d["hw_tally"]:
        L.append(f"  {name:<50} {k:>3}")
    if not d["hw_tally"]:
        L.append("  (none recorded)")
    L.append("")
    L.append("## Recurring specific issues")
    for name, k in d["recurring"]:
        L.append(f"  {name:<44} {k:>3}×")
    if not d["recurring"]:
        L.append("  (none recurred)")
    L.append("")
    L.append(f"## Alerts ignored (Invalid) — {len(d['alerts'])}")
    for e in d["alerts"]:
        when = e.get("event_dt") or d["start"]
        label = e["front_title"] or f"{e['category']} → {e['specific']}"
        L.append(f"  {when:%Y-%m-%d}  {e['client']} · {e['site']}  —  {label}")
    if not d["alerts"]:
        L.append("  (none)")
    return "\n".join(L)


# --------------------------------------------------------------------------
# Word (.docx) output
# --------------------------------------------------------------------------
def render_docx(d, path):
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Mm, Pt, RGBColor
    except ImportError:
        raise SystemExit(
            "Word output needs python-docx. Install it with:\n"
            "    pip install python-docx\n"
            "or preview in the terminal instead with:  python3 report.py --text")

    def shade(cell, hexcolor):
        tcpr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), hexcolor)
        tcpr.append(shd)

    def cell_text(cell, text, bold=False, size=None):
        cell.text = ""
        run = cell.paragraphs[0].add_run("" if text is None else str(text))
        run.bold = bold
        if size:
            run.font.size = Pt(size)

    def table(headers, rows, widths_mm, tints=None):
        t = doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        t.autofit = False
        for i, h in enumerate(headers):
            cell_text(t.rows[0].cells[i], h, bold=True)
            shade(t.rows[0].cells[i], "D9E2F3")
        for r_i, row in enumerate(rows):
            cells = t.add_row().cells
            for i, val in enumerate(row):
                cell_text(cells[i], val, size=9.5)
            if tints and tints[r_i]:
                shade(cells[0], tints[r_i])
        for row in t.rows:
            for i, w in enumerate(widths_mm):
                row.cells[i].width = Mm(w)
        return t

    def rank_rows(pairs_total, total):
        pairs, count = pairs_total
        rows = [[name, c, pct(c, total)] for name, c in pairs]
        if count - len(pairs) > 0:
            rows.append([f"… and {count - len(pairs)} more", "", ""])
        return rows or [["(none)", "", ""]]

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)     # A4
    for m in ("left_margin", "right_margin"):
        setattr(sec, m, Mm(18))

    doc.add_heading("Support Report", level=0)
    sub = doc.add_paragraph()
    r = sub.add_run(f"{d['start']:%d %b %Y} to {d['end']:%d %b %Y}   "
                    f"(~{d['span_days']} days, by issue date)")
    r.italic = True
    g = doc.add_paragraph().add_run(f"Generated {d['generated']:%d %b %Y %H:%M}")
    g.italic = True
    g.font.size = Pt(9)
    g.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
    if d.get("client"):
        cl = doc.add_paragraph().add_run(f"Client: {d['client']}")
        cl.bold = True

    n = d["n"]
    if n == 0 and not d["alerts"]:
        doc.add_paragraph("No entries were logged in this period.")
        doc.save(path)
        return

    # Overview
    doc.add_heading("Overview", level=1)
    cl, si, ca, sp = d["distinct"]
    bd = f"{d['busiest'][0]:%d %b %Y} ({d['busiest'][1]})" if d["busiest"] else "—"
    ov = [("Issues logged", f"{n}   ({d['trend']})"),
          ("High / Critical", f"{d['serious_count']}  ({pct(d['serious_count'], n)} of issues)"),
          ("Alerts ignored (Invalid)", f"{len(d['alerts'])}   — see final section"),
          ("Distinct clients / sites", f"{cl} / {si}"),
          ("Distinct categories / specific issues", f"{ca} / {sp}"),
          ("Hardware replacements", str(d["hw_count"])),
          ("Busiest day", bd)]
    t = table(["Metric", "Value"], ov, [60, 112])
    for row in t.rows[1:]:
        row.cells[0].paragraphs[0].runs[0].bold = True

    # Severity
    doc.add_heading("Severity breakdown", level=1)
    srows, tints = [], []
    for s in SEV_ORDER:
        c = d["sev"].get(s, 0)
        srows.append([s, c, pct(c, n)])
        tints.append(SEV_TINT.get(s))
    table(["Severity", "Count", "Share"], srows, [60, 40, 72], tints=tints)

    # High & Critical
    doc.add_heading(f"High & Critical issues — {len(d['serious_rows'])}", level=1)
    if d["serious_rows"]:
        rows, tints = [], []
        for e in d["serious_rows"]:
            when = e.get("event_dt") or d["start"]
            rows.append([f"{when:%d %b}", e["severity"], e["client"], e["site"],
                         f"{e['category']} — {e['specific']}"])
            tints.append(SEV_TINT.get(e["severity"]))
        table(["Date", "Severity", "Client", "Site", "Issue"],
              rows, [16, 22, 34, 30, 70], tints=tints)
        doc.add_heading("Most frequent among High & Critical", level=2)
        table(["Specific issue", "Count", "Share"],
              rank_rows(d["serious_by_specific"], d["serious_count"]), [110, 30, 32])
        doc.add_heading("Where serious issues cluster", level=2)
        table(["Site", "Count", "Share"],
              rank_rows(d["serious_by_site"], d["serious_count"]), [110, 30, 32])
        table(["Category", "Count", "Share"],
              rank_rows(d["serious_by_category"], d["serious_count"]), [110, 30, 32])
    else:
        doc.add_paragraph("None in this period.")

    # Most frequent
    doc.add_heading("Most frequent issues", level=1)
    doc.add_heading("Specific issue", level=2)
    table(["Specific issue — category", "Count", "Share"],
          rank_rows(d["top_specific"], n), [110, 30, 32])
    doc.add_heading("Issue category", level=2)
    table(["Category", "Count", "Share"], rank_rows(d["top_category"], n),
          [110, 30, 32])

    # Sites & clients
    doc.add_heading("Most common sites & clients", level=1)
    doc.add_heading("Sites", level=2)
    table(["Site (client)", "Count", "Share"], rank_rows(d["top_site"], n),
          [110, 30, 32])
    doc.add_heading("Clients", level=2)
    table(["Client", "Count", "Share"], rank_rows(d["top_client"], n),
          [110, 30, 32])
    if d["hotspots"]:
        doc.add_heading("Repeat hotspots (same site more than once)", level=2)
        table(["Site (client)", "Count"], [[nm, k] for nm, k in d["hotspots"]],
              [140, 32])

    # Hardware
    doc.add_heading(f"Hardware replacements — {d['hw_count']}", level=1)
    if d["hw_tally"]:
        table(["Item", "Count"], [[nm, k] for nm, k in d["hw_tally"]], [140, 32])
    else:
        doc.add_paragraph("None recorded.")

    # Recurring
    doc.add_heading("Recurring specific issues", level=1)
    if d["recurring"]:
        table(["Specific issue", "Times"], [[nm, k] for nm, k in d["recurring"]],
              [140, 32])
    else:
        doc.add_paragraph("No specific issue recurred in this period.")

    # Alerts (bottom)
    doc.add_heading(f"Alerts ignored (severity = Invalid) — {len(d['alerts'])}",
                    level=1)
    if d["alerts"]:
        rows = []
        for e in d["alerts"]:
            when = e.get("event_dt") or d["start"]
            rows.append([f"{when:%d %b}", e["client"], e["site"],
                         e["front_title"] or f"{e['category']} — {e['specific']}"])
        table(["Date", "Client", "Site", "Reference"], rows, [16, 40, 30, 86])
    else:
        doc.add_paragraph("None.")

    doc.save(path)


def main():
    parser = argparse.ArgumentParser(description="Weekly support report (Word)")
    rc.add_common_args(parser)
    parser.add_argument("--top", type=int, default=10,
                        help="rows per ranking (default: 10)")
    parser.add_argument("--out", metavar="FILE",
                        help="output .docx path (default: auto-named)")
    parser.add_argument("--client", metavar="NAME",
                        help="restrict the report to a single client (exact name)")
    parser.add_argument("--text", action="store_true",
                        help="print a plain-text preview instead of writing Word")
    args = parser.parse_args()

    start, end = rc.resolve_period(args)
    conn = rc.connect_ro(args.db)
    entries = rc.load_entries(conn, start, end, client=args.client)
    span = end - start
    prev = rc.load_entries(conn, start - span, start, client=args.client)
    conn.close()
    prev_issue_count = sum(1 for e in prev if e["severity"] != rc.INVALID)

    data = compute(entries, prev_issue_count, start, end, args.top)
    data["client"] = args.client

    if args.text:
        print(render_text(data))
        return

    out = args.out or f"support_report_{start:%Y%m%d}_{end:%Y%m%d}.docx"
    render_docx(data, out)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
