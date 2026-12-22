"""The application form (`projects/new.html`, `projects/edit.html`): reading what was posted, and filling the form
back in from a draft.

The questions are in docs/SPEC.md "The application". Two of them are compute estimates, each its own estimator
(`krater.web.estimator_form`, prefixes `poc` and `full`) with an amount the team can override: the proof of concept's
amount is what approval funds (`budget_requested_cents`); the finished product's is for reviewers' information.
Nothing is required while drafting; `krater.services.projects.application_errors` checks the whole application on
submit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import Project, ProjectRevision
from krater.services import private_keys
from krater.services import projects as project_service
from krater.services.errors import ValidationFailed
from krater.web import estimator_form
from krater.web.money import InvalidDollarAmount, cents_to_input, parse_dollars

#: The plain answers, by form field name.
ANSWERS = (
    "title",
    "repo_url",
    "links",
    "summary",
    "experience",
    "write_up",
    "affiliation",
    "affiliation_detail",
    "open_source_obstacles",
    "compute_use",
    "training_data",
)
#: The checkboxes: an unticked one isn't posted, so its absence is the answer no. (The Submission Criteria box is on
#: the submit form, not here: `projects.submit` takes it.)
CHECKBOXES = ("open_source_blocked",)
#: Estimator prefix -> the draft fields it fills (estimate, amount).
SECTIONS = {"poc": ("budget_estimate", "budget_requested_cents"), "full": ("full_budget_estimate", "full_budget_cents")}


@dataclass
class Posted:
    """A parsed form: `values` to show it again, `errors` by field, and `changes` for `projects.update_draft`."""

    values: dict[str, str]
    errors: dict[str, str] = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    summaries: dict[str, str | None] = field(default_factory=dict)
    #: What an unfinished estimate (no card yet, or no hours) still needs, apart from `errors`: a draft saves without
    #: it (nothing is required while drafting), while submitting and estimating need it (`require_estimates`).

    estimate_errors: dict[str, str] = field(default_factory=dict)

    def require_estimates(self) -> None:
        self.errors |= self.estimate_errors


def _estimator_keys() -> list[str]:
    return [f"{prefix}_{name}" for prefix in SECTIONS for name in estimator_form.FIELDS]


def blank_values(settings: Settings) -> dict[str, str]:
    values = {name: "" for name in ANSWERS}
    values["affiliation"] = "none"
    for name in CHECKBOXES:
        values[name] = ""  # the checkboxes start unticked
    for prefix in SECTIONS:
        values |= estimator_form.default_estimator_values(settings, prefix)
        values[f"{prefix}_budget"] = ""
    values["teammates"] = ""
    return values


def values_from_draft(project: Project, draft: ProjectRevision, settings: Settings) -> dict[str, str]:
    values = blank_values(settings)
    values |= {
        "title": project.title,
        "repo_url": project.repo_url or "",
        "links": "\n".join(draft.links),
        "summary": draft.summary,
        "experience": draft.experience,
        "write_up": draft.write_up,
        "affiliation": draft.affiliation,
        "affiliation_detail": draft.affiliation_detail,
        "open_source_blocked": "yes" if draft.open_source_blocked else "",
        "open_source_obstacles": draft.open_source_obstacles,
        "compute_use": draft.compute_use,
        "training_data": draft.training_data,
    }
    for prefix, (estimate_field, amount_field) in SECTIONS.items():
        values |= estimator_form.values_from_estimate(getattr(draft, estimate_field), settings, prefix)
        amount = getattr(draft, amount_field)
        values[f"{prefix}_budget"] = cents_to_input(amount) if amount else ""
    return values


def summaries_from_draft(draft: ProjectRevision) -> dict[str, str | None]:
    return {
        prefix: estimator_form.summary_text_from_dict(estimate)
        if (estimate := getattr(draft, estimate_field))
        else None
        for prefix, (estimate_field, _amount) in SECTIONS.items()
    }


def parse(
    session: Session,
    form: Mapping[str, str],
    settings: Settings,
    *,
    fill: str | None = None,
    base_cents: int = 0,
    draft: ProjectRevision | None = None,
) -> Posted:
    """Read the posted application. `fill` names an estimator (`poc`, `full`) whose amount should be replaced by its
    estimate: the no-JavaScript "Estimate" button.

    `base_cents` is the budget approved so far, for an amendment: its first estimate is the extra compute the next
    stage needs, while its amount is the project's new total, so a filled-in amount is `base_cents` plus the
    estimate. The total can still be typed lower (an amendment may cut the budget).

    `draft` is the revision being edited. An estimate the team left as it was stays as it was when Krater can't work
    it out again: its card may have left the price list since."""
    keys = [
        *ANSWERS,
        *CHECKBOXES,
        *_estimator_keys(),
        *(f"{prefix}_budget" for prefix in SECTIONS),
        "teammates",
    ]
    values = blank_values(settings) | {key: str(form[key]) for key in keys if key in form}
    posted = Posted(values=values)
    changes = posted.changes

    for name in ANSWERS:
        if name not in ("title", "repo_url", "links"):
            changes[name] = values[name]
    if "links" in form:  # a form loaded before the field existed leaves the draft's links as they are
        changes["links"] = link_lines(values["links"])
    changes["title"] = values["title"]
    changes["repo_url"] = values["repo_url"]  # "" clears it; update_draft takes None as "unchanged"
    for name in CHECKBOXES:
        changes[name] = values[name] == "yes"
    if values["affiliation"] not in project_service.AFFILIATIONS:
        posted.errors["affiliation"] = "Choose one of the answers."
    if len(values["summary"]) > project_service.SUMMARY_MAX_CHARS:
        posted.errors["summary"] = f"Keep it to one sentence: {project_service.SUMMARY_MAX_CHARS} characters at most."
    posted.errors |= project_service.link_errors(repo_url=values["repo_url"])
    posted.errors |= links_errors(values["links"])
    posted.errors |= private_keys.errors({name: values[name] for name in ANSWERS}, refused=posted.errors)

    for prefix, (estimate_field, amount_field) in SECTIONS.items():
        estimate = None
        stored = None if draft is None else getattr(draft, estimate_field)
        kept = None
        if not estimator_form.is_blank(values, prefix):
            try:
                estimate = estimator_form.parse_prefixed(session, values, prefix)
            except ValidationFailed as exc:
                before = estimator_form.values_from_estimate(stored, settings, prefix)
                if stored and all(values[key] == value for key, value in before.items()):
                    kept = stored
                elif values[f"{prefix}_gpu"].strip() and values[f"{prefix}_hours"].strip():
                    posted.errors |= exc.errors
                else:
                    posted.estimate_errors |= exc.errors
        posted.summaries[prefix] = (
            estimator_form.summary_text(estimate)
            if estimate
            else estimator_form.summary_text_from_dict(kept)
            if kept
            else None
        )
        if estimate is not None and (fill == prefix or not values[f"{prefix}_budget"].strip()):
            base = base_cents if prefix == "poc" else 0
            values[f"{prefix}_budget"] = cents_to_input(base + estimate.total_cents)

        amount = None
        raw = values[f"{prefix}_budget"].strip()
        if raw:
            try:
                amount = parse_dollars(raw)
            except InvalidDollarAmount as exc:
                posted.errors[f"{prefix}_budget"] = str(exc)
        changes[estimate_field] = estimate.as_dict() if estimate is not None else kept

        changes[amount_field] = amount if prefix == "full" else (amount or 0)
    return posted


def link_lines(raw: str) -> list[str]:
    """The "Other links" box: one link per line, blank lines dropped."""
    return [line.strip() for line in raw.splitlines() if line.strip()]


def links_errors(raw: str) -> dict[str, str]:
    """What `projects.update_draft` would refuse in the "Other links" box, keyed `links`."""
    try:
        project_service.clean_links(link_lines(raw))
    except ValidationFailed as exc:
        return exc.errors
    return {}


def teammate_entries(raw: str) -> list[str]:
    """The Patchwork IDs or emails typed into "Invite teammates", one per comma or line."""
    return [entry.strip() for entry in raw.replace("\n", ",").split(",") if entry.strip()]


__all__ = [
    "ANSWERS",
    "CHECKBOXES",
    "SECTIONS",
    "Posted",
    "blank_values",
    "link_lines",
    "links_errors",
    "parse",
    "summaries_from_draft",
    "teammate_entries",
    "values_from_draft",
]
