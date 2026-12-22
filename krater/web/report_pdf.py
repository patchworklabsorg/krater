"""A partner's monthly report as a PDF, attached to its email (`krater.services.partner_reports` writes it). It says
what the email says, in the look of the funder packet (`krater.web.funder_export`)."""

from __future__ import annotations

import io

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.platypus import CondPageBreak, Flowable, Paragraph, SimpleDocTemplate, Spacer

from krater.web import funder_export as packet

_LINK = "#6c3ec1"


def _flowables(block: dict, styles) -> list[Flowable]:
    kind = block["type"]
    if kind == "heading":
        return [CondPageBreak(1.5 * inch), Spacer(1, 0.12 * inch), _text(block["text"], styles.heading)]
    if kind == "text":
        return [_text(block["text"], styles.body)]
    if kind == "quote":
        return [_text(block["text"], styles.quote), _text(block["by"], styles.note)]
    if kind == "facts":
        # A long value (a project's summary) can't split across pages inside a table, so it goes under its label.
        if any(len(item["value"]) > 90 for item in block["items"]):
            return [
                part
                for item in block["items"]
                for part in (_text(item["label"], styles.answer_label), _text(item["value"], styles.body))
            ]
        table = packet._facts_table([(item["label"], item["value"]) for item in block["items"]], styles)
        return [table, Spacer(1, 0.12 * inch)]
    if kind == "list":
        style = styles.indented(styles.body, 14, bulletIndent=2)
        return [Paragraph(packet._printable(item), style, bulletText="•") for item in block["items"]]
    if kind == "link":  # the public gallery: nothing else in a partner's report is theirs to open
        href = packet._attr(block["url"])
        return [Paragraph(f'<a href="{href}" color="{_LINK}">{packet._printable(block["text"])}</a>', styles.body)]
    return []


def _text(text: str, style) -> Paragraph:
    return Paragraph(packet._printable(text), style)


def to_pdf(subject: str, blocks: list) -> bytes:
    packet._register_fonts()
    styles = packet._Styles()
    story: list[Flowable] = [_text(subject, styles.title), Spacer(1, 0.15 * inch)]
    for block in blocks:
        story.extend(_flowables(block, styles))

    def footer(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont(packet._FONT, 8)
        canvas.setFillColor(packet._INK)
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
        title=subject,
        author="Patchwork Labs",
        invariant=1,  # the same report is the same file, however often it is drawn
    )
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()


__all__ = ["to_pdf"]
