"""The funder packet's PDF (`krater.web.funder_export`). Members wrote most of the text in it, so markup in a title
must not run, and a character the PDF font lacks must not break the file."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime

from krater.models import ProjectStatus
from krater.services.funder_packet import FIELD_KEYS, GpuEstimate, Packet, PacketRow
from krater.web import funder_export


def _row(**fields) -> PacketRow:
    values = {
        "project_id": uuid.uuid4(),
        "title": "Rover",
        "summary": "Maps caves.",
        "compute_use": "Training a mapping model.",
        "training_data": "A public cave survey.",
        "status": ProjectStatus.APPROVED,
        "gpu": GpuEstimate(count=2, name="A100", hours=40.0, interruptible=False),
        "team_names": ["Ada Lead", "Bea"],
        "unnamed": 0,
        "team_size": 2,
        "all_us_residents": True,
    }
    return PacketRow(**{**values, **fields})


def _packet(*rows: PacketRow) -> Packet:
    return Packet(
        funder="ospool",
        generated_at=datetime(2026, 10, 25, 12, tzinfo=UTC),
        rows=list(rows),
    )


def test_each_project_says_whether_its_team_is_all_verified_us_residents() -> None:
    assert funder_export.residency_text(_row()) == "Every team member is a verified US resident"
    assert (
        funder_export.residency_text(_row(all_us_residents=False)) == "Not every team member is a verified US resident"
    )


def test_unnamed_members_are_counted_not_named() -> None:
    assert funder_export.team_text(_row(team_names=["Ada Lead"], unnamed=2)) == "Ada Lead and 2 members not named"
    assert funder_export.team_text(_row(team_names=[], unnamed=1)) == "1 member not named"


def test_the_pdf_is_a_pdf_even_with_markup_and_characters_the_font_lacks() -> None:
    row = _row(title="<b>Rover</b> & co", summary="Caves 洞窟 🚀\nSecond line", gpu=None)

    pdf = funder_export.to_pdf(_packet(row, _row(title="Second")))

    assert pdf.startswith(b"%PDF-")
    assert b"%%EOF" in pdf[-1024:]


def test_the_file_name_says_who_and_when() -> None:
    assert funder_export.filename(_packet()) == "ganymede-ospool-2026-10-25.pdf"


def test_the_pdf_prints_only_the_packets_fields_in_order() -> None:
    row = _row(write_up="It maps caves with lidar.", full_gpu=GpuEstimate(4, "A100", 120.0, False))
    packet = dataclasses.replace(_packet(row), fields=("write_up", "gpu", "full_estimate"))

    assert funder_export.row_fields(packet, row) == [
        ("Write-up", "It maps caves with lidar."),
        ("Proof-of-concept compute", "2× A100 for 40 hours (80 GPU-hours), on-demand"),
        ("Finished-project compute", "4× A100 for 120 hours (480 GPU-hours), on-demand"),
    ]
    assert funder_export.to_pdf(packet).startswith(b"%PDF-")


def test_the_usual_fields_are_the_ones_sent_before() -> None:
    row = _row()

    labels = [label for label, _text in funder_export.row_fields(_packet(row), row)]

    assert labels == [
        "Summary",
        "Compute use",
        "Training data",
        "Status",
        "Proof-of-concept compute",
        "Team",
        "US residency",
    ]


def test_a_title_only_pdf_still_builds() -> None:
    packet = dataclasses.replace(_packet(_row(), _row(title="Second")), fields=())

    assert funder_export.to_pdf(packet).startswith(b"%PDF-")


def _markup(flowables) -> list[str]:
    return [flowable.text for flowable in flowables if hasattr(flowable, "text")]


def test_an_answer_longer_than_a_page_runs_onto_the_next_pages() -> None:
    # A table cell can't split across pages, so this used to stop the whole export.
    long = "We tried several baselines and wrote down what we learned. " * 400
    row = _row(summary=long, write_up=long, compute_use="Short.\n" * 200)
    packet = dataclasses.replace(_packet(row, _row(title="Second")), fields=("summary", "write_up", "compute_use"))

    pdf = funder_export.to_pdf(packet)

    assert pdf.startswith(b"%PDF-")
    assert pdf.count(b"/Type /Page\n") > 4


def test_windows_line_breaks_print_as_line_breaks_not_question_marks() -> None:
    # A browser sends a textarea's line breaks as CRLF, and the PDF font has no glyph for CR.
    funder_export._register_fonts()
    assert funder_export._printable("First\r\nSecond\rThird") == "First<br/>Second<br/>Third"


def test_a_plain_answer_keeps_its_paragraphs_and_line_breaks() -> None:
    funder_export._register_fonts()

    paragraphs = funder_export._markdown_flowables("One\r\nline two\r\n\r\n  \r\nNext <b>&", funder_export._Styles())

    assert _markup(paragraphs) == ["One<br/>line two", "Next &lt;b&gt;&amp;"]


def test_markdown_in_any_answer_is_formatted_not_printed_raw() -> None:
    # Members write Markdown in the summary and compute use too, not only in the write-up.
    row = _row(summary="## Goal\n\nWe map **caves**.\n\n- lidar\n- ROS")
    packet = dataclasses.replace(_packet(row), fields=("summary",))

    pdf = funder_export.to_pdf(packet)

    assert pdf.startswith(b"%PDF-")
    markup = _markup(funder_export._markdown_flowables(row.summary, funder_export._Styles()))
    assert markup == ["Goal", "We map <b>caves</b>.", "lidar", "ROS"]


def test_emoji_are_left_out_and_accents_the_font_lacks_are_dropped() -> None:
    funder_export._register_fonts()

    assert funder_export._clean("Rocket \U0001f680️ done ✓ ő") == "Rocket  done  o"
    assert funder_export._clean("Caves 洞") == "Caves ?"


def test_the_write_up_is_formatted_from_markdown_not_printed_raw() -> None:
    funder_export._register_fonts()
    write_up = (
        "## Plan\r\n\r\nWe use **lidar** and `ROS`.\r\n\r\n- map caves\r\n- [docs](https://example.org/docs)\r\n\r\n"
        "1. Build\r\n2. Test\r\n\r\n> Quoted\r\n\r\n![A cave map](/gallery-images/x.png) <script>x</script>"
    )

    markup = _markup(funder_export._markdown_flowables(write_up, funder_export._Styles()))

    assert markup[:2] == ["Plan", 'We use <b>lidar</b> and <font face="Courier">ROS</font>.']
    assert "map caves" in markup
    assert '<a href="https://example.org/docs" color="#6c3ec1"><u>docs</u></a> (https://example.org/docs)' in markup
    assert "Quoted" in markup
    assert "[Image: A cave map] &lt;script&gt;x&lt;/script&gt;" in markup
    joined = " ".join(markup)
    for raw in ("##", "**", "`", "](", "\r", "<img", "<script"):
        assert raw not in joined


def test_only_web_and_mail_links_become_links() -> None:
    funder_export._register_fonts()

    markup = _markup(
        funder_export._markdown_flowables(
            '[a](ftp://x.org/f) [b](mailto:a@example.org) [c](https://x.org/"q)', funder_export._Styles()
        )
    )

    assert markup == [
        'a <a href="mailto:a@example.org" color="#6c3ec1"><u>b</u></a> (mailto:a@example.org) '
        '<a href="https://x.org/%22q" color="#6c3ec1"><u>c</u></a> (https://x.org/%22q)'
    ]


def test_code_uses_only_characters_the_code_font_has() -> None:
    funder_export._register_fonts()

    assert funder_export._mono("if a ≤ b: x → łé") == "if a <= b: x -> ?é"


def test_footnotes_and_list_items_keep_their_text() -> None:
    funder_export._register_fonts()

    markup = _markup(
        funder_export._markdown_flowables(
            "- > quoted item\n- plain\n\nSee the note.[^1]\n\n[^1]: The note.", funder_export._Styles()
        )
    )

    assert markup == ["quoted item", "plain", "See the note.[1]", "[1] The note."]


def test_a_list_item_that_starts_with_code_or_is_empty_keeps_its_marker() -> None:
    funder_export._register_fonts()

    def markup(text: str) -> list[str]:
        return _markup(funder_export._markdown_flowables(text, funder_export._Styles()))

    assert markup("1. ```\n   pip install x\n   ```\n2. Run it") == ["1.", "Run it"]
    assert markup("-\n- plain") == ["•", "plain"]
    row = _row(write_up="1. ```\n   pip install x\n   ```\n2. Run it")
    assert funder_export.to_pdf(_packet(row)).startswith(b"%PDF-")


def test_the_reviewers_notes_for_ospool_print_only_when_a_project_has_them() -> None:
    with_notes = _row(ospool_notes="A careful team.")
    without = _row(title="Second")
    packet = _packet(with_notes, without)

    assert funder_export.row_fields(packet, with_notes)[-1] == ("Notes from Patchwork reviewers", "A careful team.")
    assert "Notes from Patchwork reviewers" not in [label for label, _ in funder_export.row_fields(packet, without)]
    assert funder_export.to_pdf(packet).startswith(b"%PDF-")


def test_an_image_on_another_site_is_a_link_not_fetched() -> None:
    funder_export._register_fonts()

    markup = _markup(
        funder_export._markdown_flowables(
            "![Loss curve](https://example.org/loss.png) ![](http://x.org/a.png) ![Local](/projects/x/images/y.png)",
            funder_export._Styles(),
        )
    )

    assert markup == [
        '[<a href="https://example.org/loss.png" color="#6c3ec1"><u>Image: Loss curve</u></a>] '
        "(https://example.org/loss.png) "
        '[<a href="http://x.org/a.png" color="#6c3ec1"><u>Image</u></a>] (http://x.org/a.png) [Image: Local]'
    ]


def test_the_pdf_shows_no_dollar_amounts_for_the_compute_asked_for() -> None:
    row = _row(full_gpu=GpuEstimate(4, "A100", 120.0, False))
    packet = dataclasses.replace(_packet(row), fields=FIELD_KEYS)

    texts = [text for _label, text in funder_export.row_fields(packet, row)]

    assert not any("$" in text for text in texts)
