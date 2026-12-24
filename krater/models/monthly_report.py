"""Monthly reports by email (docs/SPEC.md "Monthly reports"): one row per person and report, the partners' reports an
admin approves, and the partners' addresses.

Krater writes the reports and Weave sends them. A row names its reader by Patchwork ID, and a guardian's report by the
member it is about: Krater never learns whether a member has a guardian on file, or who that is."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.enums import pg_enum
from krater.models.mixins import CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class MonthlyReportKind(enum.StrEnum):
    MEMBER = "member"
    GUARDIAN = "guardian"  # about a member under 18, for the parents or guardians Weave has on file
    REVIEWER = "reviewer"
    ADMIN = "admin"
    PARTNER = "partner"


class MonthlyReportState(enum.StrEnum):
    WAITING = "waiting"  # written, and Weave hasn't taken it yet
    SENT = "sent"  # Weave took it
    SKIPPED = "skipped"  # Weave has nobody to send it to, or they unsubscribed
    NOTHING = "nothing"  # no report this month: the member wasn't active, or a guardian's report doesn't apply
    FAILED = "failed"  # Weave refused what Krater wrote; an admin must look


class ReportAudience(enum.StrEnum):
    """Who an admin can send a month's reports to by hand. A partner's report isn't here: approving it sends it."""

    MEMBER = "member"
    GUARDIAN = "guardian"
    STAFF = "staff"  # reviewers and admins


class PartnerReportState(enum.StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"


class MonthlyReport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "monthly_reports"
    __table_args__ = (
        # Nobody gets the same report twice, whatever runs at once.
        sa.UniqueConstraint("month", "kind", "recipient", name="uq_monthly_reports_month_kind_recipient"),
        sa.Index("ix_monthly_reports_state_created_at", "state", "created_at"),
        sa.Index("ix_monthly_reports_recipient", "recipient"),
    )

    #: The first day of the month the report is about.
    month: Mapped[date] = mapped_column(sa.Date, nullable=False)
    kind: Mapped[MonthlyReportKind] = mapped_column(
        pg_enum(MonthlyReportKind, name="monthly_report_kind"), nullable=False
    )
    #: A Patchwork ID, or for a partner `PartnerContact.id`. A guardian's report has the member's Patchwork ID.
    recipient: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    state: Mapped[MonthlyReportState] = mapped_column(
        pg_enum(MonthlyReportState, name="monthly_report_state"), nullable=False
    )
    subject: Mapped[str] = mapped_column(sa.String(200), nullable=False, default="", server_default="")
    #: What it says, as Weave takes it (`krater.services.report_blocks`). Never a member's name: Krater stores none.
    blocks: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    partner_report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("partner_reports.id"), nullable=True, index=True
    )
    #: Why it was skipped or failed.
    detail: Mapped[str] = mapped_column(sa.String(500), nullable=False, default="", server_default="")
    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    @property
    def reference(self) -> str:
        """Weave sends one email per reference, however often Krater asks."""
        return f"{self.month:%Y-%m}/{self.kind.value}/{self.recipient}"

    def __repr__(self) -> str:
        return f"<MonthlyReport {self.month} {self.kind.value} {self.state.value}>"


class ReportSend(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """An admin sent one month's reports to one audience by hand (`monthly_reports.send_by_hand`). The worker writes
    and sends them while it is open. The reason is in the audit log."""

    __tablename__ = "monthly_report_sends"
    __table_args__ = (
        sa.Index(
            "uq_monthly_report_sends_open",
            "month",
            "audience",
            unique=True,
            postgresql_where=sa.text("finished_at IS NULL"),
        ),
    )

    month: Mapped[date] = mapped_column(sa.Date, nullable=False)
    audience: Mapped[ReportAudience] = mapped_column(pg_enum(ReportAudience, name="report_audience"), nullable=False)
    requested_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    #: When the last one went, or an admin stopped it.
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    stopped: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())


class PartnerContact(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Someone at a group that lends compute, who gets its monthly report. Not a member: they have no Patchwork
    account, so Krater keeps the address an admin typed, and nothing else about them."""

    __tablename__ = "partner_contacts"
    __table_args__ = (sa.UniqueConstraint("source", "email", name="uq_partner_contacts_source_email"),)

    #: Whose compute: a site's `PTN-` code, or `ospool` (`krater.services.partner_reports`).
    source: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    email: Mapped[str] = mapped_column(sa.String(254), nullable=False)
    added_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)


class PartnerReport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One group's report for one month. An admin chooses the projects it names, reads it, then approves it. What it
    says is written when the admin saves it, so what goes out is what they read."""

    __tablename__ = "partner_reports"
    __table_args__ = (sa.UniqueConstraint("month", "source", name="uq_partner_reports_month_source"),)

    month: Mapped[date] = mapped_column(sa.Date, nullable=False)
    source: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    state: Mapped[PartnerReportState] = mapped_column(
        pg_enum(PartnerReportState, name="partner_report_state"), nullable=False, default=PartnerReportState.DRAFT
    )
    project_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    note: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    subject: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    blocks: Mapped[list] = mapped_column(JSONB, nullable=False)
    saved_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
