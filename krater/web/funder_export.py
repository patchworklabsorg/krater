"""The funder packet's PDF, to send as is (`krater.services.funder_packet` decides what is in it). Members wrote most
of the text, so the PDF escapes reportlab's markup and leaves out characters its font can't draw.

Each project is its title, then its fields in the packet's order: short facts (status, amounts, team ...) in a small
table, and the answers members wrote as paragraphs that flow across pages. An answer is never put in a table cell:
reportlab can't split a cell across pages, so one long answer would stop the whole export. Every answer is read as
Markdown: the write-up is Markdown in the portal, and members write it in their other answers too, which would
otherwise reach a funder as raw `##` and `**`. Plain text reads the same either way, line breaks included."""

from __future__ import annotations

import io
import re
import unicodedata
from pathlib import Path
from xml.sax.saxutils import escape

import reportlab
from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from mdit_py_plugins.footnote import footnote_plugin
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    HRFlowable,
    KeepTogether,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from krater.services.funder_packet import FIELDS, Packet, PacketRow

FUNDER_NAMES = {"ospool": "OSPool"}

# Vera ships with reportlab and covers Latin-1 and common punctuation. A TrueType font, unlike the PDF base fonts, lets
# `_clean` know exactly which characters it can draw.
_FONT, _FONT_BOLD = "KraterVera", "KraterVera-Bold"
_FONT_ITALIC, _FONT_BOLD_ITALIC = "KraterVera-Italic", "KraterVera-BoldItalic"
_MONO = "Courier"
_FONT_DIR = Path(reportlab.__file__).parent / "fonts"
_INK = colors.HexColor("#2a2050")
_GRAPE_HEX = "#6c3ec1"
_GRAPE = colors.HexColor(_GRAPE_HEX)
_HAIRLINE = colors.HexColor("#c7b7e2")
_QUOTE = colors.HexColor("#5a4f7a")

RESIDENTS_TEXT = "Every team member is a verified US resident"
NOT_RESIDENTS_TEXT = "Not every team member is a verified US resident"


def filename(packet: Packet) -> str:
    return f"ganymede-{packet.funder}-{packet.generated_at:%Y-%m-%d}.pdf"


def residency_text(row: PacketRow) -> str:
    return RESIDENTS_TEXT if row.all_us_residents else NOT_RESIDENTS_TEXT


def team_text(row: PacketRow) -> str:
    names = ", ".join(row.team_names)
    if row.unnamed:
        others = f"{row.unnamed} member{'s' if row.unnamed != 1 else ''} not named"
        names = f"{names} and {others}" if names else others.capitalize()
    return names


def full_estimate_text(row: PacketRow) -> str:
    return row.full_gpu.text if row.full_gpu else "None given"


#: Each field's text in the PDF, by `funder_packet.FIELDS` key.
_VALUES = {
    "summary": lambda row: row.summary,
    "write_up": lambda row: row.write_up,
    "experience": lambda row: row.experience,
    "affiliation": lambda row: row.affiliation,
    "open_source": lambda row: row.open_source,
    "repo_url": lambda row: row.repo_url or "None given",
    "compute_use": lambda row: row.compute_use,
    "training_data": lambda row: row.training_data or "Not answered",
    "status": lambda row: row.status_label,
    "gpu": lambda row: row.gpu.text if row.gpu else "None given",
    "full_estimate": full_estimate_text,
    "team": team_text,
    "residency": residency_text,
    "ospool_usage": lambda row: row.ospool_usage,
    "ospool_notes": lambda row: row.ospool_notes,
}
#: Fields left out of a project's entry when it has nothing for them, rather than printed blank.
_ONLY_WHEN_SET = frozenset({"ospool_usage", "ospool_notes"})
#: Fields Krater writes, a line or two long, printed in the facts table. The rest are members' answers.
_FACTS = frozenset({"repo_url", "status", "gpu", "full_estimate", "team", "residency", "ospool_usage"})


def _entries(packet: Packet, row: PacketRow) -> list[tuple[str, str, str]]:
    labels = {field.key: field.label for field in FIELDS}
    values = [(key, _VALUES[key](row)) for key in packet.fields]
    return [(key, labels[key], text) for key, text in values if text or key not in _ONLY_WHEN_SET]


def row_fields(packet: Packet, row: PacketRow) -> list[tuple[str, str]]:
    """What the PDF prints about `row`: (label, text) for each of the packet's fields, in order."""
    return [(label, text) for _key, label, text in _entries(packet, row)]


def _register_fonts() -> None:
    if _FONT not in pdfmetrics.getRegisteredFontNames():
        for name, file in (
            (_FONT, "Vera.ttf"),
            (_FONT_BOLD, "VeraBd.ttf"),
            (_FONT_ITALIC, "VeraIt.ttf"),
            (_FONT_BOLD_ITALIC, "VeraBI.ttf"),
        ):
            pdfmetrics.registerFont(TTFont(name, str(_FONT_DIR / file)))
        # So `<b>` and `<i>` in a paragraph pick Vera's bold and italic faces.
        pdfmetrics.registerFontFamily(
            _FONT, normal=_FONT, bold=_FONT_BOLD, italic=_FONT_ITALIC, boldItalic=_FONT_BOLD_ITALIC
        )


#: Characters dropped rather than shown as "?": emoji and other pictographs, and the invisible joiners, variation
#: selectors and combining marks that come with them. A funder would read a "?" as a typo.
_DROPPED_CATEGORIES = frozenset({"So", "Cf", "Mn", "Me", "Cs", "Co", "Cn"})
#: Arrows members type that the font lacks, spelled the way they'd type them without.
_SUBSTITUTES = {"\u2192": "->", "\u2190": "<-", "\u2194": "<->", "\u21d2": "=>", "\u21d0": "<=", "\u27f6": "->"}


def _clean(text: str) -> str:
    """`text` with Unix line breaks (a browser sends a textarea's as CRLF, and the font has no glyph for CR), and
    only characters the font can draw: an accented letter it lacks loses its accent, a symbol is dropped, and
    anything else becomes "?"."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    charmap = pdfmetrics.getFont(_FONT).face.charToGlyph
    out = []
    for ch in text:
        if ch == "\n" or ord(ch) in charmap:
            out.append(ch)
        elif ch in _SUBSTITUTES:
            out.append(_SUBSTITUTES[ch])
        elif unicodedata.category(ch) in _DROPPED_CATEGORIES:
            continue
        else:
            base = "".join(
                c for c in unicodedata.normalize("NFKD", ch) if ord(c) in charmap and not unicodedata.combining(c)
            )
            out.append(base or "?")
    return "".join(out)


_MONO_SUBSTITUTES = {"\u2264": "<=", "\u2265": ">=", "\u2260": "!="}


def _mono(text: str) -> str:
    """`_clean`, then only what the monospace font draws: Courier is a PDF base font, which has the Windows-1252
    characters and no others."""
    out = []
    for ch in _clean(text):
        if ch in _MONO_SUBSTITUTES:
            out.append(_MONO_SUBSTITUTES[ch])
            continue
        try:
            ch.encode("cp1252")
            out.append(ch)
        except UnicodeEncodeError:
            out.append("".join(c for c in unicodedata.normalize("NFKD", ch) if c.isascii()) or "?")
    return "".join(out)


def _printable(text: str) -> str:
    """`text` cleaned (`_clean`) and escaped for a reportlab `Paragraph`, with line breaks kept."""
    return escape(_clean(text)).replace("\n", "<br/>")


def _attr(value: str) -> str:
    return escape(_clean(value), {'"': "&quot;"})


class _Styles:
    def __init__(self) -> None:
        self.body = ParagraphStyle("body", fontName=_FONT, fontSize=9.5, leading=13.5, textColor=_INK, spaceAfter=5)
        self.label = ParagraphStyle("label", parent=self.body, fontName=_FONT_BOLD, spaceAfter=0)
        self.answer_label = ParagraphStyle(
            "answer_label", parent=self.body, fontName=_FONT_BOLD, spaceBefore=8, spaceAfter=3, keepWithNext=1
        )
        self.title = ParagraphStyle("title", parent=self.body, fontName=_FONT_BOLD, fontSize=18, leading=23)
        self.heading = ParagraphStyle(
            "heading",
            parent=self.body,
            fontName=_FONT_BOLD,
            fontSize=13,
            leading=17,
            textColor=_GRAPE,
            spaceAfter=6,
            keepWithNext=1,
        )
        self.md_heading = ParagraphStyle(
            "md_heading", parent=self.body, fontName=_FONT_BOLD, spaceBefore=4, spaceAfter=3, keepWithNext=1
        )
        self.note = ParagraphStyle("note", parent=self.body, fontSize=8.5, leading=11.5)
        self.quote = ParagraphStyle("quote", parent=self.body, fontName=_FONT_ITALIC, textColor=_QUOTE)
        self.code = ParagraphStyle("code", parent=self.body, fontName=_MONO, fontSize=8, leading=10.5)

    def indented(self, style: ParagraphStyle, indent: float, **changes) -> ParagraphStyle:
        return ParagraphStyle(f"{style.name}_{indent:g}", parent=style, leftIndent=style.leftIndent + indent, **changes)


# Answers parsed as the portal parses the write-up (`krater.web.textfmt`): CommonMark plus GitHub's tables,
# strikethrough and bare links, footnotes, raw HTML off, a single line break kept. Task lists stay as the "[ ]" the
# member typed.
_markdown = (
    MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": True})
    .enable(["table", "strikethrough", "linkify"])
    .use(footnote_plugin)
)
_LINK_SCHEMES = ("http://", "https://", "mailto:")
_INDENT = 14
#: Characters a code line may hold before it wraps: the column is about 7 inches of 8-point Courier.
_CODE_LINE = 100


def _inline_text(node: SyntaxTreeNode) -> str:
    """The node's text, without markup."""
    if node.type == "text" or node.type == "code_inline":
        return node.content
    if node.type in ("softbreak", "hardbreak"):
        return " "
    return "".join(_inline_text(child) for child in node.children)


def _inline(node: SyntaxTreeNode) -> str:
    """Reportlab paragraph markup for an inline node. Every piece of the member's text is escaped; the only tags are
    the ones made here, and never `<img>` (reportlab would load the file)."""
    kind = node.type
    if kind == "text":
        return _printable(node.content)
    if kind in ("softbreak", "hardbreak"):
        return "<br/>"
    if kind == "code_inline":
        return f'<font face="{_MONO}">{escape(_mono(node.content))}</font>'
    inner = "".join(_inline(child) for child in node.children)
    if kind == "strong":
        return f"<b>{inner}</b>"
    if kind == "em":
        return f"<i>{inner}</i>"
    if kind == "s":
        return f"<strike>{inner}</strike>"
    if kind == "footnote_ref":
        return f"[{node.meta['id'] + 1}]"
    if kind == "footnote_anchor":  # the web page's link back to the reference
        return ""
    if kind == "image":
        # A proposal can't hold images Krater hosts (only a final write-up can), so an image is one on another site.
        # Krater doesn't fetch it, as the team picks the address: the PDF links to it instead.
        alt = _inline_text(node).strip()
        label = f"Image: {_printable(alt)}" if alt else "Image"
        src = str(node.attrs.get("src", ""))
        if not src.lower().startswith(("http://", "https://")):
            return f"[{label}]"
        return f'[<a href="{_attr(src)}" color="{_GRAPE_HEX}"><u>{label}</u></a>] ({_printable(src)})'
    if kind == "link":
        href = str(node.attrs.get("href", ""))
        if not href.lower().startswith(_LINK_SCHEMES):
            return inner
        text = _inline_text(node).strip()
        link = f'<a href="{_attr(href)}" color="{_GRAPE_HEX}"><u>{inner}</u></a>'
        # A printed copy loses the link, so show where it goes unless the text already says.
        bare = re.sub(r"^(https?://|mailto:)", "", href).rstrip("/")
        if text.rstrip("/") not in (href.rstrip("/"), bare):
            link += f" ({_printable(href)})"
        return link
    return inner or _printable(node.content)


def _paragraph_markup(node: SyntaxTreeNode) -> str:
    return "".join(_inline(child) for child in node.children)


def _markdown_blocks(
    nodes: list[SyntaxTreeNode], styles: _Styles, indent: float = 0, *, quote: bool = False
) -> list[Flowable]:
    body = styles.indented(styles.quote if quote else styles.body, indent)
    out: list[Flowable] = []
    for node in nodes:
        kind = node.type
        if kind == "paragraph":
            out.append(Paragraph(_paragraph_markup(node), body))
        elif kind == "heading":
            out.append(Paragraph(_paragraph_markup(node), styles.indented(styles.md_heading, indent)))
        elif kind in ("bullet_list", "ordered_list"):
            start = int(node.attrs.get("start", 1)) if kind == "ordered_list" else 1
            for number, item in enumerate(node.children, start):
                marker = f"{number}." if kind == "ordered_list" else "•"
                parts = _markdown_blocks(item.children, styles, indent + _INDENT, quote=quote)
                if parts and isinstance(parts[0], Paragraph):
                    first = parts[0]
                    style = ParagraphStyle(f"{first.style.name}_item", parent=first.style, bulletIndent=indent)
                    parts[0] = Paragraph(first.text, style, bulletText=marker)
                else:
                    # Nothing to hang the marker on (a code block, or an empty item): it gets a line of its own.
                    style = styles.indented(styles.body, indent, spaceAfter=0, keepWithNext=1)
                    parts.insert(0, Paragraph(marker, style))
                out.extend(parts)
        elif kind == "blockquote":
            out.extend(_markdown_blocks(node.children, styles, indent + _INDENT, quote=True))
        elif kind in ("fence", "code_block"):
            code = _mono(node.content).rstrip("\n")
            style = styles.indented(styles.code, indent, spaceAfter=5)
            out.append(Preformatted(code, style, maxLineLength=_CODE_LINE, newLineChars=""))
        elif kind == "footnote":
            parts = _markdown_blocks(node.children, styles, indent, quote=quote)
            if parts and isinstance(parts[0], Paragraph):
                parts[0] = Paragraph(f"[{node.meta['id'] + 1}] {parts[0].text}", parts[0].style)
            out.extend(parts)
        elif kind == "hr":
            out.append(HRFlowable(width="100%", thickness=0.5, color=_HAIRLINE, spaceBefore=2, spaceAfter=6))
        elif kind == "table":
            # A row per line, cells joined: a member's table is rarely wide, and a table cell can't split.
            for section in node.children:
                for row in section.children:
                    cells = [_paragraph_markup(cell.children[0]) if cell.children else "" for cell in row.children]
                    line = " · ".join(cells)
                    out.append(Paragraph(f"<b>{line}</b>" if section.type == "thead" else line, body))
        elif node.children:
            out.extend(_markdown_blocks(node.children, styles, indent, quote=quote))
        elif node.content:
            out.append(Paragraph(_printable(node.content), body))
    return out


def _markdown_flowables(text: str, styles: _Styles) -> list[Flowable]:
    tree = SyntaxTreeNode(_markdown.parse(text.replace("\r\n", "\n").replace("\r", "\n")))
    return _markdown_blocks(tree.children, styles)


def _facts_table(facts: list[tuple[str, str]], styles: _Styles) -> Table:
    table = Table(
        [
            [Paragraph(_printable(name), styles.label), Paragraph(_printable(value), styles.body)]
            for name, value in facts
        ],
        colWidths=[2.15 * inch, 4.85 * inch],
        hAlign="LEFT",
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, -2), 0.25, _HAIRLINE),
                ("BOX", (0, 0), (-1, -1), 0.5, _HAIRLINE),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return table


def _project(packet: Packet, row: PacketRow, styles: _Styles) -> list[Flowable]:
    """The project's title, its facts in one table kept on the title's page, then its answers, each part in the
    packet's field order."""
    entries = _entries(packet, row)
    facts = [(label, text or "None given") for key, label, text in entries if key in _FACTS]
    head: list[Flowable] = [Paragraph(_printable(row.title or "Untitled"), styles.heading)]
    if facts:
        head.append(_facts_table(facts, styles))
    # Start a project on a new page rather than leave its title and an inch of it at the bottom of one.
    out: list[Flowable] = [CondPageBreak(2 * inch), KeepTogether(head)]
    for key, label, text in entries:
        if key in _FACTS:
            continue
        out.append(Paragraph(_printable(label), styles.answer_label))
        answer = _markdown_flowables(text, styles)
        out.extend(answer or [Paragraph("None given", styles.body)])
    out.append(Spacer(1, 0.15 * inch))
    out.append(HRFlowable(width="100%", thickness=0.75, color=_HAIRLINE, spaceBefore=0, spaceAfter=0.2 * inch))
    return out


def to_pdf(packet: Packet) -> bytes:
    _register_fonts()
    funder = FUNDER_NAMES.get(packet.funder, packet.funder)
    styles = _Styles()

    story: list[Flowable] = [
        Paragraph(_printable(f"Project Ganymede proposals for {funder}"), styles.title),
        Paragraph(
            _printable(
                f"Prepared by Patchwork Labs on {packet.generated_at:%B} {packet.generated_at.day}, "
                f"{packet.generated_at:%Y}. {len(packet.rows)} project{'s' if len(packet.rows) != 1 else ''}. "
                "US residency is as Weave reported it when this file was made."
            ),
            styles.note,
        ),
        Spacer(1, 0.2 * inch),
    ]
    for row in packet.rows:
        story.extend(_project(packet, row, styles))

    def footer(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont(_FONT, 8)
        canvas.setFillColor(_INK)
        canvas.drawString(0.75 * inch, 0.5 * inch, f"Project Ganymede, Patchwork Labs. Page {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out,
        pagesize=letter,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
        title=f"Project Ganymede proposals for {funder}",
        author="Patchwork Labs",
    )
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()


__all__ = [
    "NOT_RESIDENTS_TEXT",
    "RESIDENTS_TEXT",
    "filename",
    "full_estimate_text",
    "residency_text",
    "row_fields",
    "team_text",
    "to_pdf",
]
