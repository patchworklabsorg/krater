"""ProjectRevision: an immutable snapshot of a project as submitted for review."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import RevisionKind, RevisionOutcome, pg_enum
from krater.models.mixins import CreatedAtMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project
    from krater.models.project_update import ProjectUpdate
    from krater.models.review import Review


class ProjectRevision(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "project_revisions"
    __table_args__ = (sa.UniqueConstraint("project_id", "number", name="uq_project_revisions_project_id_number"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    kind: Mapped[RevisionKind] = mapped_column(pg_enum(RevisionKind, name="revision_kind"), nullable=False)
    # The application's answers (docs/SPEC.md "The application"). `write_up` is the full explanation: what the
    # project is, what it builds on or departs from, and why it matters. Word limits are checked on submit.
    summary: Mapped[str] = mapped_column(sa.String(300), nullable=False, default="", server_default="")
    experience: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    write_up: Mapped[str] = mapped_column(sa.Text, nullable=False)
    # `none`, `contest`, `professor` or `both` (krater.services.projects.AFFILIATIONS), with the contest's or
    # professor's name and any link in `affiliation_detail`.
    affiliation: Mapped[str] = mapped_column(sa.String(16), nullable=False, default="none", server_default="none")
    affiliation_detail: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    compute_use: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    # Whether anything would stop the team open-sourcing the project (the gallery shows open-source work only), and
    # if so what: a contest's or school's rules, data or a model they may not share, a license. The form's checkbox
    # starts at no; `open_source_obstacles` is asked, and kept, only while it's yes.
    open_source_blocked: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default="false")
    open_source_obstacles: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    # Other links the team wants reviewers to see and Krater to archive: slides, a paper, a video. Absolute http(s)
    # URLs only (`krater.services.projects.clean_links`), at most `projects.MAX_LINKS`. Carried to the next draft.
    links: Mapped[list[str]] = mapped_column(ARRAY(sa.String), nullable=False, default=list, server_default="{}")
    # Where the training data comes from: the Submission Criteria ask applicants to name their data sources.
    training_data: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    # When the applicant ticked "I've read the Ganymede Submission Criteria" on this revision. Not carried to the
    # next draft: every submission confirms it again.
    criteria_read_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    # What approval funds: the proof of concept for a proposal, the new total for an amendment.
    budget_requested_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # What the approval granted, when an approver chose another amount than the request, less or more (same meaning:
    # the proof of concept, or the amendment's new total). Null means the full request, which is every revision
    # approved in full and every one from before approvers could choose. Read it through `approved_budget_cents`.
    budget_approved_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)

    # The estimate behind `budget_requested_cents`: the card, hours and rental the team chose, priced by the server
    # (`krater.services.pricing.estimate_cost`), or at the hourly price the team typed in instead (`rate_source`
    # `member`, with Krater's own `market_rate_cents` beside it when it has one). The team may still request a
    # different amount; the project page shows reviewers both. Null on revisions from before the application form.
    budget_estimate: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # The finished product's rough cost, for reviewers to see where the project is heading. Information only:
    # approval never funds it (that takes an amendment later), so it never feeds the budget ledger.
    full_budget_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    full_budget_estimate: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # An admin's change to what `budget_estimate` and `full_budget_estimate` ask for (`ASK_KEYS`: the GPU, how many,
    # or CPU only with its cores, RAM and instances; the hours), made with a reason in the audit log
    # (`krater.services.compute_requests`), such as when a partner asks for other hours and the team agrees. Only the
    # keys the admin changed; null keeps the team's own ask. The estimates stay as the team made them, so their dollar
    # totals don't change. Read them through `poc_ask` and `full_ask`.
    estimate_adjusted: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    full_estimate_adjusted: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Completion-only fields; left empty/null for `proposal` and `amendment` revisions.
    demo_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    # The primary image: at most one key, which the gallery shows on its list and at the top of the page
    # (`krater.services.screenshots`). The images the write-up shows inline are `image_keys`.
    screenshot_keys: Mapped[list[str]] = mapped_column(
        ARRAY(sa.String), nullable=False, default=list, server_default="{}"
    )
    image_keys: Mapped[list[str]] = mapped_column(ARRAY(sa.String), nullable=False, default=list, server_default="{}")
    tags: Mapped[list[str]] = mapped_column(ARRAY(sa.String), nullable=False, default=list, server_default="{}")

    # When the team last saved this revision while it was a draft (`projects.update_draft`). Null when it never did, and
    # on revisions from before this was recorded: read it through `krater.services.drafts.last_edited`.
    edited_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # What Stash last said about the repository link while this was a draft: `{"url", "result", "bot", "at"}`. Only a
    # clear answer is kept, for a page that mustn't ask Stash itself (`krater.services.repo_access.remember`).
    repo_check: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Null until the revision is actually submitted for review (vs. a draft edited in place).
    submitted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    # The review message posted for this revision (see `krater.services.slack_notify`), so a later
    # decision can take its buttons away and show the outcome there too. Both null until it's posted.
    slack_message_channel_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    slack_message_ts: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    # When the review message is in the reviewers-only channel: the notice in the team's channel (the project's
    # `slack_channel_id`) that says it's in review, which the decision updates. Null when the review message is in
    # the team channel itself (every revision from before reviewer channels).
    slack_team_message_ts: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)

    outcome: Mapped[RevisionOutcome] = mapped_column(
        pg_enum(RevisionOutcome, name="revision_outcome"),
        nullable=False,
        default=RevisionOutcome.PENDING,
        server_default=RevisionOutcome.PENDING.value,
    )
    # When it was approved or rejected. Null while it's pending, and on decisions from before this was recorded.
    decided_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When the decision was posted as a message of its own in the reviewers' and the team's channel, or found to have
    # nowhere to go there (`krater.services.slack_notify.notify_decision`). Null: not yet.
    slack_review_decision_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    slack_team_decision_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship(foreign_keys=[project_id], back_populates="revisions")
    reviews: Mapped[list[Review]] = relationship(back_populates="revision")
    # The top-up request that opened this amendment, if one did (`krater.services.project_updates`).
    topup: Mapped[ProjectUpdate | None] = relationship(
        "ProjectUpdate", foreign_keys="ProjectUpdate.revision_id", viewonly=True, uselist=False
    )

    @property
    def approved_budget_cents(self) -> int:
        """What approving this revision funds: the amount the approvers chose, else the full request."""
        if self.budget_approved_cents is not None:
            return self.budget_approved_cents
        return self.budget_requested_cents

    @property
    def poc_ask(self) -> dict | None:
        """What the proof of concept asks for (`ASK_KEYS`): the team's estimate with an admin's change on top; `None`
        without an estimate."""
        return merged_ask(self.budget_estimate, self.estimate_adjusted)

    @property
    def full_ask(self) -> dict | None:
        """What the finished product asks for, as `poc_ask`."""
        return merged_ask(self.full_budget_estimate, self.full_estimate_adjusted)

    @property
    def granted_less(self) -> bool:
        """Whether the approvers granted less than this revision asked for."""
        return self.budget_approved_cents is not None and self.budget_approved_cents < self.budget_requested_cents

    @property
    def granted_more(self) -> bool:
        """Whether the approvers granted more than this revision asked for."""
        return self.budget_approved_cents is not None and self.budget_approved_cents > self.budget_requested_cents

    @property
    def granted_other_amount(self) -> bool:
        """Whether the approvers granted another amount than this revision asked for, less or more."""
        return self.granted_less or self.granted_more

    def __repr__(self) -> str:
        return f"<ProjectRevision project_id={self.project_id} number={self.number} kind={self.kind.value}>"


#: What a team chooses in an estimate, as opposed to the prices Krater works out: an admin may change these. A
#: CPU-only estimate (`cpu_cores` set) asks for `instances` of `cpu_cores` cores and `memory_gb` GB of RAM each.
#: One for partner compute (`provider` "partner") asks for `machines` machines at once, each with `accelerator_count`
#: GPUs.
ASK_KEYS = (
    "accelerator_name",
    "accelerator_count",
    "cpu_cores",
    "memory_gb",
    "instances",
    "provider",
    "machines",
    "hours",
)


def team_ask(estimate: dict | None) -> dict | None:
    """The `ASK_KEYS` of a stored estimate, as the team chose them; `None` without an estimate. A CPU-only estimate
    from before instances were asked is one instance, so saving it again isn't a change."""
    if not estimate:
        return None
    ask = {key: estimate.get(key) for key in ASK_KEYS}
    if ask["cpu_cores"]:
        ask["instances"] = ask["instances"] or 1
    return ask


def merged_ask(estimate: dict | None, adjusted: dict | None) -> dict | None:
    ask = team_ask(estimate)
    if ask is None:
        return None
    return {**ask, **(adjusted or {})}
