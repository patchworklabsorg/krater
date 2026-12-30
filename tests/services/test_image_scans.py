"""Allowing an image whose vulnerabilities block it (`krater.services.image_scans`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import image_scan
from krater.compute.image_scanner import FakeScanner, Findings
from krater.config import get_settings
from krater.models import AuditEvent, ImageScan, ProjectMember
from krater.models.image_scan import BLOCKED_PRIVATE_KEY, BLOCKED_VULNERABILITY
from krater.services import image_scans
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from tests.compute.conftest import _current_weave as _current_weave
from tests.compute.conftest import project as project
from tests.compute.scan_tools import FIXABLE, KEY, UNFIXABLE

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
DIGEST = "sha256:" + "d" * 64


@pytest.fixture(autouse=True)
def fixable_blocks(monkeypatch) -> None:
    """By default they only warn, and nothing needs an override."""
    monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", True)


@pytest.fixture
def blocked(db_session, project) -> ImageScan:
    scan = ImageScan(
        project_id=project.id, digest=DIGEST, created_at=NOW, scanned_at=NOW, scanner="Fake 1",
        secrets=[], vulnerabilities=[FIXABLE, UNFIXABLE], allowed=[], blocked_later_at=NOW,
    )  # fmt: skip
    image_scan.judge(scan)
    db_session.add(scan)
    db_session.flush()
    assert scan.blocked == BLOCKED_VULNERABILITY
    return scan


def _allow(db_session, actor, scan, *, seen=None, reason="The job uses no part of it."):
    seen = scan.scanned_at.isoformat() if seen is None else seen
    return image_scans.allow(db_session, actor, scan.id, seen=seen, reason=reason, now=NOW)


def test_an_admin_allows_what_the_scan_found_and_it_is_audited(db_session, admin, blocked) -> None:
    _allow(db_session, admin, blocked)
    assert blocked.blocked is None and image_scan.refusal(blocked) is None
    assert blocked.blocked_later_at is None  # the alert ends
    assert (blocked.allowed_by_id, blocked.allowed_at) == (admin.user.id, NOW)
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == image_scans.AUDIT_ALLOWED)).one()
    assert event.reason == "The job uses no part of it."
    assert event.payload["digest"] == DIGEST and event.payload["vulnerabilities"] == ["CVE-1 torch"]


def test_a_vulnerability_found_later_blocks_again_and_an_allowed_one_doesnt(db_session, admin, blocked) -> None:
    _allow(db_session, admin, blocked)
    scans = image_scan.ImageScans(db_session, FakeScanner(), None, None, None, clock=lambda: NOW + timedelta(days=7))

    class Image:
        project_id, source_digest = blocked.project_id, DIGEST

    assert scans._record(Image, Findings([], [FIXABLE], "Fake 2")).blocked is None
    new = FIXABLE | {"id": "CVE-9"}
    scan = scans._record(Image, Findings([], [FIXABLE, new], "Fake 3"))
    assert scan.blocked == BLOCKED_VULNERABILITY and scan.blocked_later_at is not None
    assert "CVE-9" in image_scan.refusal(scan) and "CVE-1)" not in image_scan.refusal(scan)


def test_nobody_allows_a_private_key(db_session, admin, blocked) -> None:
    blocked.secrets = [{"type": "private-key", "title": "Asymmetric Private Key", "path": "/k"}]
    image_scan.judge(blocked)
    db_session.flush()
    with pytest.raises(InvalidState):
        _allow(db_session, admin, blocked)
    assert blocked.blocked == BLOCKED_PRIVATE_KEY

    # Nor one that comes after the vulnerabilities were allowed.
    blocked.allowed = ["CVE-1 torch"]
    image_scan.judge(blocked)
    assert blocked.blocked == BLOCKED_PRIVATE_KEY


def test_who_may_allow(db_session, member, admin, blocked, project) -> None:
    with pytest.raises(NotAllowed):
        _allow(db_session, member, blocked)
    with pytest.raises(NotAllowed):
        image_scans.list_scans(db_session, member)
    assert [can for _, _, can in image_scans.list_scans(db_session, admin)[0]] == [True]
    db_session.add(ProjectMember(project_id=project.id, user_id=admin.user.id, invited_by_id=member.user.id))
    db_session.flush()
    db_session.expire_all()
    with pytest.raises(InvalidState, match="isn't on the project's team"):
        _allow(db_session, admin, blocked)
    assert [can for _, _, can in image_scans.list_scans(db_session, admin)[0]] == [False]


def test_every_blocked_scan_is_on_some_page(db_session, admin, blocked, project, monkeypatch) -> None:
    monkeypatch.setattr(image_scans, "PAGE_SIZE", 2)
    for number in range(4):
        why = BLOCKED_PRIVATE_KEY if number < 2 else None
        at = NOW + timedelta(hours=number + 1)
        db_session.add(ImageScan(project_id=project.id, digest=f"sha256:{number}", created_at=at, blocked=why))
    db_session.flush()
    pages = [image_scans.list_scans(db_session, admin, page=page) for page in (1, 2, 3, 4)]
    assert [more for _, more in pages] == [True, True, False, False]
    digests = [[scan.digest for scan, _, _ in listed] for listed, _ in pages]
    assert digests == [["sha256:1", "sha256:0"], [DIGEST, "sha256:3"], ["sha256:2"], []]


def test_a_page_shows_what_stops_jobs_first_and_counts_the_rest(blocked, monkeypatch) -> None:
    monkeypatch.setattr(image_scan, "LISTED_BLOCKING", 2)
    monkeypatch.setattr(image_scan, "LISTED_OTHERS", 2)
    headers = FIXABLE | {"package": "linux-libc-dev"}
    allowed = FIXABLE | {"id": "CVE-0"}
    stopping = [FIXABLE | {"id": f"CVE-1{n}"} for n in range(3)]
    blocked.vulnerabilities = [UNFIXABLE, headers, allowed, *stopping]
    blocked.allowed = ["CVE-0 torch"]
    key = {"type": "private-key", "title": "Key", "path": "/k"}
    blocked.secrets = [key | {"type": "sample-private-key", "path": "/app/tests/k"}, key]
    blocked.left_out = 7
    page = image_scan.for_page(blocked)
    assert [(each["id"], stops) for each, stops in page["rows"]] == [
        ("CVE-10", "yes"), ("CVE-11", "yes"), ("CVE-0", "allowed"), ("CVE-2", "no"),
    ]  # fmt: skip
    assert (page["stopping"], page["more_rows"], page["more_stopping"], page["left_out"]) == (3, 2, 1, 7)
    assert [each["path"] for each in page["private_keys"]] == ["/k"]
    assert [each["path"] for each in page["secrets"]] == ["/app/tests/k"]


def test_what_only_warns_is_listed_first_if_it_has_a_fix_and_needs_no_override(
    db_session, admin, blocked, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", False)
    monkeypatch.setattr(image_scan, "LISTED_FIXABLE", 3)
    monkeypatch.setattr(image_scan, "LISTED_OTHERS", 2)
    headers = FIXABLE | {"id": "CVE-3", "package": "linux-libc-dev"}
    blocked.vulnerabilities = [UNFIXABLE, headers, UNFIXABLE, *(FIXABLE | {"id": f"CVE-1{n}"} for n in range(4))]
    blocked.allowed = ["CVE-10 torch"]  # from when they blocked
    page = image_scan.for_page(blocked)
    assert [(each["id"], stops) for each, stops in page["rows"]] == [
        ("CVE-10", "no"), ("CVE-11", "no"), ("CVE-12", "no"), ("CVE-2", "no"), ("CVE-3", "no"),
    ]  # fmt: skip
    assert (page["blocked"], page["stopping"], page["with_fix"], page["more_rows"]) == (None, 0, 4, 2)
    assert blocked.blocked == BLOCKED_VULNERABILITY  # as its scan left it
    assert [can for _, _, can in image_scans.list_scans(db_session, admin)[0]] == [False]
    with pytest.raises(InvalidState, match="blocked for its vulnerabilities"):
        _allow(db_session, admin, blocked)


def test_it_needs_a_reason_the_newest_scan_and_a_blocked_image(db_session, admin, blocked) -> None:
    for reason in ("", "  ", KEY.decode()):
        with pytest.raises(ValidationFailed):
            _allow(db_session, admin, blocked, reason=reason)
    with pytest.raises(InvalidState, match="scanned again"):
        _allow(db_session, admin, blocked, seen=(NOW - timedelta(days=7)).isoformat())
    with pytest.raises(NotFound):
        image_scans.allow(db_session, admin, uuid.uuid4(), seen="", reason="x", now=NOW)
    _allow(db_session, admin, blocked)
    with pytest.raises(InvalidState):
        _allow(db_session, admin, blocked)
