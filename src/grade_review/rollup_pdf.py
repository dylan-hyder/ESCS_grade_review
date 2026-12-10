"""Render a Rollup as a one-page PDF (layout follows the Dept Head approval prototype)."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Flowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

from .grading import LETTERS
from .rollup import Rollup, fmt_change, fmt_gpa, fmt_pct

# Single-hue palette (one series per chart, so no categorical set is needed).
INK = colors.HexColor("#1f2937")        # primary text
MUTED = colors.HexColor("#5b6472")      # secondary text, axis labels (>= 4.5:1 on white)
ACCENT = colors.HexColor("#2f5f98")     # data marks, section kickers
ACCENT_DARK = colors.HexColor("#1d3f6b")  # current-term emphasis
TRACK = colors.HexColor("#e8edf3")      # bar track
GRID = colors.HexColor("#e3e7ec")       # recessive gridlines
TILE = colors.HexColor("#e9eef5")       # stat tile background
RULE = colors.HexColor("#d5dbe3")
WARN_INK = colors.HexColor("#8a4b00")   # status: warning (text-safe amber)
WARN_BG = colors.HexColor("#fff6e5")
GOOD_INK = colors.HexColor("#1e6b3a")   # status: approved
BAD_INK = colors.HexColor("#a12c2c")    # status: returned

PAGE_W, PAGE_H = letter
MARGIN = 0.6 * inch
CONTENT_W = PAGE_W - 2 * MARGIN

_styles = {
    "kicker": ParagraphStyle("kicker", fontName="Helvetica-Bold", fontSize=8.5, textColor=ACCENT, leading=11),
    "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=17, textColor=INK, leading=21),
    "meta": ParagraphStyle("meta", fontName="Helvetica", fontSize=8.5, textColor=MUTED, leading=11),
    "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=10, textColor=INK, leading=13, spaceBefore=10, spaceAfter=5),
    "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9, textColor=INK, leading=12, alignment=TA_LEFT),
    "small": ParagraphStyle("small", fontName="Helvetica", fontSize=7.5, textColor=MUTED, leading=10),
    "tile_label": ParagraphStyle("tl", fontName="Helvetica", fontSize=8, textColor=MUTED, leading=10),
    "tile_value": ParagraphStyle("tv", fontName="Helvetica-Bold", fontSize=15, textColor=INK, leading=18),
    "route": ParagraphStyle("route", fontName="Helvetica", fontSize=8.5, textColor=INK, leading=10.5),
    "warn": ParagraphStyle("warn", fontName="Helvetica", fontSize=8.5, textColor=WARN_INK, leading=11),
}


def _p(text: str, style: str) -> Paragraph:
    return Paragraph(text, _styles[style])


def _rule() -> Table:
    t = Table([[""]], colWidths=[CONTENT_W], rowHeights=[1])
    t.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, -1), 0.75, RULE)]))
    return t


def _tiles(items: list[tuple[str, str]], gap: float = 6) -> Table:
    w = (CONTENT_W - gap * (len(items) - 1)) / len(items)
    labels, values, widths = [], [], []
    style = [
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, 0), 7),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 0),
        ("TOPPADDING", (0, 1), (-1, 1), 0),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]
    for i, (label, value) in enumerate(items):
        col = len(widths)
        labels.append(_p(escape(label), "tile_label"))
        values.append(_p(escape(value), "tile_value"))
        widths.append(w)
        style.append(("BACKGROUND", (col, 0), (col, 1), TILE))
        if i < len(items) - 1:          # white gutter column between tiles
            labels.append("")
            values.append("")
            widths.append(gap)
    t = Table([labels, values], colWidths=widths)
    t.setStyle(TableStyle(style))
    return t


class DistributionChart(Flowable):
    """Horizontal bars: share of students per letter grade, with count, this term's percent
    and (to its right) the previous offering's percent from the CAR."""

    ROW_H = 15
    HEADER_H = 14

    def __init__(self, distribution: dict[str, int], n: int, width: float, term_label: str = "",
                 prior: dict[str, float | None] | None = None, prior_label: str = ""):
        super().__init__()
        self.dist, self.n, self.width = distribution, n, width
        self.term_label = term_label
        self.prior = prior or {}
        self.prior_label = prior_label

    def wrap(self, *_):
        return self.width, self.HEADER_H + self.ROW_H * len(LETTERS)

    def draw(self):
        c = self.canv
        label_w, count_w, pct_w, prior_w = 34, 48, 66, 72
        bar_x = label_w
        bar_w = self.width - label_w - count_w - pct_w - prior_w - 12
        pct_x = self.width - prior_w          # right edge of this term's percent
        count_x = pct_x - pct_w
        top = self.HEADER_H + self.ROW_H * len(LETTERS)

        c.setFont("Helvetica-Bold", 7.5)
        c.setFillColor(MUTED)
        c.drawString(0, top - 9, "Grade")
        c.drawRightString(count_x, top - 9, "Count")
        c.drawRightString(pct_x, top - 9, f"{self.term_label} Percent".strip())
        c.drawRightString(self.width, top - 9, f"{self.prior_label or 'Prior'} Percent")

        for i, letter in enumerate(LETTERS):
            count = self.dist.get(letter, 0)
            share = count / self.n if self.n else 0
            y = top - self.HEADER_H - (i + 1) * self.ROW_H + 4
            c.setFont("Helvetica-Bold", 9)
            c.setFillColor(INK)
            c.drawString(0, y, letter)
            c.setFillColor(TRACK)
            c.roundRect(bar_x, y - 0.5, bar_w, 8, 4, stroke=0, fill=1)
            if count:
                c.setFillColor(ACCENT)
                c.roundRect(bar_x, y - 0.5, max(bar_w * share, 8), 8, 4, stroke=0, fill=1)
            c.setFont("Helvetica", 9)
            c.setFillColor(INK)
            c.drawRightString(count_x, y, str(count))
            c.drawRightString(pct_x, y, f"{share * 100:.1f}%")
            prior = self.prior.get(letter)
            c.setFillColor(MUTED)
            c.drawRightString(self.width, y, "—" if prior is None else f"{prior * 100:.1f}%")


class TrendChart(Flowable):
    """GPA by offering; the current term is the last, emphasized point."""

    def __init__(self, points: list[tuple[str, float, bool]], width: float, height: float = 125):
        super().__init__()
        self.points, self.width, self.height = points, width, height

    def wrap(self, *_):
        return self.width, self.height

    def draw(self):
        c = self.canv
        values = [v for _, v, _ in self.points]
        lo = max(0.0, math.floor((min(values) - 0.15) * 2) / 2)
        hi = min(4.0, math.ceil((max(values) + 0.15) * 2) / 2)
        if hi - lo < 0.5:
            hi = min(4.0, lo + 0.5)

        axis_w, bottom, top_pad = 28, 20, 18
        plot_w = self.width - axis_w - 20
        plot_h = self.height - bottom - top_pad

        def ypos(v):
            return bottom + (v - lo) / (hi - lo) * plot_h

        def xpos(i):
            return axis_w + 10 + (plot_w * i / max(1, len(self.points) - 1))

        # recessive grid + y labels
        c.setLineWidth(0.6)
        tick = lo
        while tick <= hi + 1e-9:
            y = ypos(tick)
            c.setStrokeColor(GRID)
            c.line(axis_w, y, self.width, y)
            c.setFont("Helvetica", 7.5)
            c.setFillColor(MUTED)
            c.drawRightString(axis_w - 5, y - 2.5, f"{tick:g}")
            tick += 0.5

        # line
        c.setStrokeColor(ACCENT)
        c.setLineWidth(2)
        c.setLineJoin(1)
        path = c.beginPath()
        for i, (_, v, _) in enumerate(self.points):
            (path.moveTo if i == 0 else path.lineTo)(xpos(i), ypos(v))
        c.drawPath(path, stroke=1, fill=0)

        # markers (white ring keeps them distinct from the line), labels
        for i, (label, v, current) in enumerate(self.points):
            x, y = xpos(i), ypos(v)
            c.setStrokeColor(colors.white)
            c.setLineWidth(2)
            c.setFillColor(ACCENT_DARK if current else ACCENT)
            c.circle(x, y, 5 if current else 4, stroke=1, fill=1)
            c.setFillColor(INK)
            c.setFont("Helvetica-Bold" if current else "Helvetica", 8)
            c.drawCentredString(x, y + 9, f"{v:.3f}")
            c.setFillColor(INK if current else MUTED)
            c.setFont("Helvetica-Bold" if current else "Helvetica", 8)
            c.drawCentredString(x, 5, label)


def _history_block(r: Rollup) -> list:
    s = r.summary
    out = [_p("HISTORICAL GPA TREND", "h2")]
    if not r.history or s.avg_gpa is None:
        out.append(_p("No historical data available. Attach the most recent CAR for this course to include the trend.", "body"))
        return out
    prev = r.previous
    out.append(_tiles([
        ("Current", fmt_gpa(s.avg_gpa)),
        (f"Previous recorded ({prev.term.short})", fmt_gpa(prev.gpa)),
        (f"Prior {len(r.history)} offerings (mean)", fmt_gpa(r.prior_mean)),
    ]))
    out.append(Spacer(1, 8))
    points = [(p.term.short, p.gpa, False) for p in r.history] + [(f"{r.term.short} (current)", s.avg_gpa, True)]
    out.append(TrendChart(points, CONTENT_W))
    out.append(Spacer(1, 4))
    out.append(_p(f"<b>Change vs. previous recorded offering: {fmt_change(r.gpa_change)} GPA points</b>", "body"))
    return out


@dataclass
class RoutingLine:
    """One approval on the roll-up's routing block: who signs, and where it stands."""
    role: str                 # "Course Director", "XO", "Dept Head"
    status: str = "Pending"   # "Pending", "Approved" or "Returned"
    at: str = ""              # when, already formatted for display
    by: str = ""              # who made the decision


DEFAULT_ROUTING = (RoutingLine("Course Director"), RoutingLine("XO"), RoutingLine("Dept Head"))


def _routing_block(routing) -> KeepTogether:
    ink = {"Approved": GOOD_INK, "Returned": BAD_INK}
    rows = [[_p("<b>ROUTING STATUS</b>", "kicker")] + [_p(h, "small") for h in ("Status", "Date / time", "By")]]
    for line in routing:
        color = (ink.get(line.status) or MUTED).hexval().replace("0x", "#")
        rows.append([_p(f"<b>{escape(line.role)}</b>", "route"),
                     _p(f"<font color='{color}'><b>{escape(line.status)}</b></font>", "route"),
                     _p(escape(line.at) or "—", "route"),
                     _p(escape(line.by) or "—", "route")])
    t = Table(rows, colWidths=[CONTENT_W * w for w in (0.22, 0.16, 0.27, 0.35)])
    t.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (-1, 0), 0.75, RULE),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, RULE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
    ]))
    return KeepTogether([t])


def render_pdf(r: Rollup, routing=DEFAULT_ROUTING) -> bytes:
    s = r.summary
    buf = io.BytesIO()
    generated = r.generated_at.strftime("%d %b %Y %H:%M")

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.4 * inch, f"{r.title}  ·  generated {generated}  ·  contains student grade data (FERPA)")
        canvas.drawRightString(PAGE_W - MARGIN, 0.4 * inch, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        buf, pagesize=letter, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=0.55 * inch,
        bottomMargin=0.65 * inch, title=f"Grade review {r.title}", author="grade-review",
    )

    meta = [f"Course Director: {escape(r.course_director or 'not assigned')}",
            f"Submission version: {r.submission_version}"]

    story: list = [
        _p("GRADE REVIEW ROLL-UP", "kicker"),
        _p(escape(f"{r.course_code} | {r.term.short} Final") +
           (f"<font size=11 color='#5b6472'>  {escape(r.course_name)}</font>" if r.course_name else ""), "title"),
        Spacer(1, 2),
        _p("  |  ".join(meta), "meta"),
        Spacer(1, 6),
        _rule(),
    ]

    if r.warnings:
        rows = [[_p("<b>(!) Review notes</b>", "warn")]] + [[_p("• " + escape(w), "warn")] for w in r.warnings]
        t = Table(rows, colWidths=[CONTENT_W])
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), WARN_BG),
            ("LINEBEFORE", (0, 0), (0, -1), 3, WARN_INK),
            ("LEFTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        story += [Spacer(1, 8), t]

    story += [
        _p("COURSE SNAPSHOT", "h2"),
        _tiles([
            ("Students", str(s.n)),
            ("Course mean", fmt_pct(s.mean)),
            ("Average GPA", fmt_gpa(s.avg_gpa)),
            ("Std. deviation", "—" if s.std is None else f"{s.std:.2f} pp"),
            ("D/F rate", fmt_pct(None if s.df_rate is None else s.df_rate * 100)),
        ]),
        _p("LETTER GRADE DISTRIBUTION", "h2"),
        DistributionChart(s.distribution, s.n, CONTENT_W, term_label=r.term.short,
                          prior={k: r.prior_share(k) for k in LETTERS},
                          prior_label=r.prior_term.short if r.prior_term else ""),
    ]
    other = ", ".join(f"{k}: {v}" for k, v in sorted(s.other_grades.items())) or "none"
    prior_note = (f" {r.prior_term.short} Percent is the previous offering's breakout from the attached CAR."
                  if r.prior_term else " No previous-offering breakout: attach that offering's CAR to fill it in.")
    story.append(_p(f"Other grades (IC / IU etc.): {escape(other)}.{prior_note}", "small"))
    story.append(Spacer(1, 4))
    story.append(_rule())
    story += _history_block(r)
    story.append(Spacer(1, 6))
    story.append(_rule())
    story.append(_p("COURSE DIRECTOR COMMENTS", "h2"))
    story.append(_p(escape(r.comments) if r.comments else "No comments provided.", "body"))
    story.append(Spacer(1, 6))

    columns = " and ".join(f"'{c}'" for c in r.grade_columns) or "n/a"
    shells = "; ".join(r.grade_sources) or "n/a"
    sources = escape(f"Grades: Blackboard columns {columns} from {shells}.")
    if r.car_term:
        sources += f" History: Course Assessment Report ({r.car_term.long})."
    story.append(_p(sources + " Std. deviation is the sample standard deviation of final percentages.", "small"))
    story.append(Spacer(1, 6))
    story.append(_routing_block(routing))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
