"""The application form (docs/SPEC.md "The application"): every question, two overridable compute estimators, and
teammates invited as the proposal is saved."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import ComputeSettings, GpuPrice, Project, ProjectMember, ProjectRevision, ProjectStatus
from krater.services import budget, compute_settings
from krater.services import projects as project_service
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.factories import estimate

ANSWERS = {
    "title": "Cave Rover",
    "summary": "A rover that maps caves.",
    "experience": "I build robots.",
    "write_up": "It maps caves with lidar.",
    "affiliation": "contest",
    "affiliation_detail": "Example Robotics Cup",
    "open_source_blocked": "yes",
    "open_source_obstacles": "The cup's rules keep entries private until the final.",
    "compute_use": "Training the mapping model.",
    "training_data": "Lidar scans from the cup's practice caves.",
    "poc_gpu": "A100:1",
    "poc_hours": "40",
    "poc_basis": "on_demand",
    "poc_margin_percent": "0",
    "full_gpu": "A100:1",
    "full_hours": "400",
    "full_basis": "on_demand",
    "full_margin_percent": "0",
}


def _seed_price(session: Session, *, name: str = "A100", median_cents: int = 100) -> None:
    session.add(
        GpuPrice(
            accelerator_name=name,
            accelerator_count=1,
            vram_gib=40.0,
            vcpus_typical=32.0,
            memory_gib_typical=128.0,
            on_demand_min_cents=median_cents,
            on_demand_median_cents=median_cents,
            spot_min_cents=None,
            offer_count=2,
            refreshed_at=datetime(2026, 9, 20, tzinfo=UTC),
        )
    )
    session.flush()


def _create(client: TestClient, **fields) -> object:
    csrf = get_csrf_token(client.get("/projects/new").text)
    return client.post("/projects/new", data={"csrf_token": csrf, **ANSWERS, **fields}, follow_redirects=False)


def _revision(db_session: Session, response) -> ProjectRevision:
    project_id = response.headers["location"].removeprefix("/projects/")
    return db_session.scalar(sa.select(ProjectRevision).where(ProjectRevision.project_id == project_id))


def test_the_form_asks_every_question_and_shows_who_is_applying(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    page = client.get("/projects/new").text

    for question in (
        "Who are you, and what&#39;s your experience in this field?",
        "Applying as a group? Invite your teammates",
        "What is your project, in a sentence normal people would understand?",
        "Now explain it properly.",
        "Are you doing this as part of a contest or with the help of a professor?",
        "Is there anything that would stop you from open-sourcing the project?",
        "How are you going to use the compute?",
        "Proof of concept",
        "Finished product",
    ):
        assert question in page
    # Name, email and Patchwork ID come from Weave, not from questions.
    assert "Mia Member" in page and "mia@example.com" in page and MEMBER_SUB in page
    assert "0 of 300 words" in page and "0 of 500 words" in page


def test_saving_stores_every_answer_and_both_estimates(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, median_cents=100)

    response = _create(client)

    assert response.status_code == 303
    revision = _revision(db_session, response)
    assert (revision.summary, revision.affiliation, revision.affiliation_detail) == (
        "A rover that maps caves.",
        "contest",
        "Example Robotics Cup",
    )
    assert revision.open_source_blocked is True
    assert revision.open_source_obstacles == "The cup's rules keep entries private until the final."
    # With no amount typed, each amount is its estimate: $1.00/h x 40h, and x 400h.
    assert revision.budget_requested_cents == 4_000
    assert revision.budget_estimate["total_cents"] == 4_000
    assert revision.full_budget_cents == 40_000
    assert revision.full_budget_estimate["hours"] == 400


def test_the_team_can_request_a_different_amount_and_reviewers_see_both(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, median_cents=100)

    response = _create(client, poc_budget="90.00")

    revision = _revision(db_session, response)
    assert revision.budget_requested_cents == 9_000
    assert revision.budget_estimate["total_cents"] == 4_000
    detail = client.get(response.headers["location"]).text
    assert "$90.00" in detail and "The requested amount differs a lot from the estimate." in detail


def test_the_team_can_price_a_card_krater_has_no_price_for(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)

    response = _create(
        client,
        poc_gpu="other",
        poc_gpu_other="RTX A4000",
        poc_gpu_count="2",
        poc_rate="0.25",
        full_gpu="other",
        full_gpu_other="RTX A4000",
        full_rate="0.25",
    )

    assert response.status_code == 303
    estimate = _revision(db_session, response).budget_estimate
    assert (estimate["accelerator_name"], estimate["accelerator_count"], estimate["rate_cents"]) == ("RTX A4000", 2, 25)
    assert estimate["rate_source"] == "member" and estimate["market_rate_cents"] is None
    # $0.25 x 2 cards x 40h
    assert estimate["total_cents"] == 2_000
    detail = client.get(response.headers["location"]).text
    assert "the team&#39;s own hourly price; Krater has no price for it" in detail


def test_another_card_needs_its_price(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = _create(client, poc_gpu="other", poc_gpu_other="RTX A4000")

    assert response.status_code == 422
    assert "Give this card&#39;s price per hour." in response.text


def test_the_team_can_ask_for_a_cpu_only_machine(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)

    response = _create(
        client,
        poc_gpu="cpu",
        poc_cpu_cores="16",
        poc_cpu_memory_gb="32",
        poc_rate="0.09",
        poc_basis="on_demand",
        full_gpu="cpu",
        full_cpu_cores="32",
        full_cpu_memory_gb="64",
        full_cpu_instances="10",
        full_rate="0.15",
    )

    assert response.status_code == 303
    revision = _revision(db_session, response)
    estimate = revision.budget_estimate
    assert (estimate["accelerator_name"], estimate["accelerator_count"], estimate["cpu_cores"]) == ("CPU only", 1, 16)
    # Krater's default CPU price comes to 16 cores x $0.05 = $0.80/hr; the team's own price wins.
    assert estimate["rate_source"] == "member" and estimate["market_rate_cents"] == 80
    # $0.09 a machine-hour x 40h, whatever the core count
    assert estimate["total_cents"] == 360
    assert (estimate["memory_gb"], estimate["instances"]) == (32.0, 1)
    full = revision.full_budget_estimate
    assert (full["cpu_cores"], full["memory_gb"], full["instances"]) == (32, 64.0, 10)
    detail = client.get(response.headers["location"]).text
    assert "CPU only, 16 cores, 32 GB RAM × 40h at $0.09/hr (on-demand)" in detail
    # The edit form comes back on "CPU only" with the cores and price filled in.
    project_id = response.headers["location"].removeprefix("/projects/")
    edit = client.get(f"/projects/{project_id}/edit").text
    assert re.search(r'<option value="cpu"\s+selected>', edit)
    assert 'name="poc_cpu_cores" min="1" max="512" step="1" placeholder="4"\n               value="16"' in edit
    assert 'value="0.09"' in edit
    assert 'name="full_cpu_instances"' in edit and 'value="10"' in edit
    # The team prices one instance: the form gives back $0.15, not the ten instances' $1.50.
    assert 'value="0.15"' in edit


def test_a_cpu_only_machine_needs_its_cores(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = _create(client, poc_gpu="cpu", poc_cpu_cores="0")

    assert response.status_code == 422
    assert "Between 1 and 512 cores." in response.text
    assert "Krater has no CPU price" not in response.text  # Krater's default prices it: no price needed


def _set_cpu_price(db_session: Session, microusd: int) -> None:
    compute_settings.org_limits(db_session)  # makes sure the settings row exists
    db_session.get(ComputeSettings, 1).cpu_core_hour_microusd = microusd
    db_session.flush()


def test_a_cpu_only_machine_is_priced_at_krater_s_cpu_price(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _set_cpu_price(db_session, 6_000)
    assert "Priced at Krater's CPU price, $0.006 per core-hour;" in client.get("/projects/new").text

    response = _create(
        client,
        poc_gpu="cpu",
        poc_cpu_cores="16",
        poc_cpu_memory_gb="32",
        full_gpu="cpu",
        full_cpu_cores="16",
        full_cpu_memory_gb="32",
        full_rate="0.5",
    )

    assert response.status_code == 303
    revision = _revision(db_session, response)
    estimate = revision.budget_estimate
    # 16 cores x $0.006 = $0.096 an hour, x 40h = $3.84
    assert (estimate["rate_source"], estimate["rate_microusd"], estimate["total_cents"]) == (
        "krater_cpu_price",
        96_000,
        384,
    )
    # The team's own price keeps Krater's beside it for reviewers.
    assert (revision.full_budget_estimate["rate_cents"], revision.full_budget_estimate["market_rate_cents"]) == (50, 10)
    detail = client.get(response.headers["location"]).text
    assert (
        "CPU only, 16 cores, 32 GB RAM × 40h at $0.096/hr (on-demand) + 0% margin = $3.84 "
        "(Krater&#39;s CPU price, $0.006 per core-hour)" in detail
    )
    assert "Krater&#39;s CPU price comes to $0.10/hr" in detail


def test_the_teams_price_overrides_krater_s_and_keeps_it_for_comparison(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, median_cents=100)

    response = _create(client, poc_rate="0.50")

    estimate = _revision(db_session, response).budget_estimate
    assert (estimate["rate_cents"], estimate["market_rate_cents"], estimate["total_cents"]) == (50, 100, 2_000)


def test_the_no_javascript_estimate_button_fills_its_own_amount(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, median_cents=100)
    csrf = get_csrf_token(client.get("/projects/new").text)

    response = client.post(
        "/projects/new",
        data={"csrf_token": csrf, **ANSWERS, "poc_budget": "1.00", "form_action": "estimate_full"},
    )

    assert response.status_code == 200
    assert re.search(r'name="full_budget"[^>]*value="400.00"', response.text)
    assert 'value="1.00"' in response.text  # the proof of concept's own amount is the team's
    assert db_session.scalar(sa.select(sa.func.count()).select_from(Project)) == 0


def test_teammates_are_invited_as_the_proposal_is_saved(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)

    response = _create(client, teammates=OTHER_MEMBER_SUB.lower())

    assert response.status_code == 303
    revision = _revision(db_session, response)
    member = db_session.scalar(sa.select(ProjectMember).where(ProjectMember.project_id == revision.project_id))
    assert member.user.weave_sub == OTHER_MEMBER_SUB and member.accepted_at is None


def test_an_unknown_teammate_saves_nothing(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)

    response = _create(client, teammates=f"{OTHER_MEMBER_SUB}, PWL0NOSUCHONE")

    assert response.status_code == 422
    assert "No Patchwork member has this Patchwork ID: PWL0NOSUCHONE." in response.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(Project)) == 0


def test_a_teammate_email_asks_for_the_patchwork_id(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)

    response = _create(client, teammates="max@example.com")

    assert response.status_code == 422
    assert "Ask them for their Patchwork ID" in response.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(Project)) == 0


def test_other_links_are_saved_one_per_line_and_shown_again(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    slides, paper = "https://docs.google.com/presentation/d/abc", "https://arxiv.org/abs/2401.00001"

    response = _create(client, links=f"{slides}\n\n  {paper}  \n")

    assert response.status_code == 303
    assert _revision(db_session, response).links == [slides, paper]
    edit = client.get(f"{response.headers['location']}/edit").text
    assert f"{slides}\n{paper}</textarea>" in edit
    assert f'<a href="{paper}">{paper}</a>' in client.get(response.headers["location"]).text


def test_a_bad_other_link_saves_nothing(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    before = db_session.scalar(sa.select(sa.func.count()).select_from(Project))

    response = _create(client, links="https://ok.example.org\njavascript:alert(1)")

    assert response.status_code == 422
    assert "javascript:alert(1): not a full http:// or https:// URL." in response.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(Project)) == before


def test_a_saved_application_reloads_into_the_form_and_submits(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client, poc_rate="0.90")
    project_url = response.headers["location"]

    edit = client.get(f"{project_url}/edit").text
    assert 'value="A rover that maps caves."' in edit
    assert '<option value="A100:1" selected>' in edit
    assert 'value="0.9"' in edit

    detail = client.get(project_url)
    submitted = client.post(
        f"{project_url}/submit",
        data={"csrf_token": get_csrf_token(detail.text), "criteria_read": "yes"},
        follow_redirects=False,
    )
    assert submitted.status_code == 303
    project = project_service.get_project(db_session, project_id=_revision(db_session, response).project_id)
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def _detail_submit_form(page: str) -> tuple[str, str]:
    """The project page's own "Submit for review" form: its action and its inner HTML."""
    match = re.search(r'<form method="post" action="(/projects/[^"]+/submit)"[^>]*>(.*?)</form>', page, re.S)
    assert match, "the project page has no submit form"
    return match.group(1), match.group(2)


def test_the_project_pages_submit_button_asks_for_the_criteria_box(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    project_url = _create(client).headers["location"]

    page = client.get(project_url).text
    action, form = _detail_submit_form(page)

    assert action == f"{project_url}/submit"
    assert re.search(r'<input type="checkbox" name="criteria_read" value="yes" required>', form)
    assert "Ganymede Submission" in form


def test_the_project_pages_submit_form_submits_once_the_box_is_ticked(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client)
    project_url = response.headers["location"]
    page = client.get(project_url).text
    action, _ = _detail_submit_form(page)

    # Without the box (a browser that skips `required`): refused, and the message names the box, not "answers".
    unticked = client.post(action, data={"csrf_token": get_csrf_token(page)})
    assert unticked.status_code == 422
    assert "Read the Ganymede Submission Criteria, then tick the box." in unticked.text
    assert "Some answers are missing" not in unticked.text

    ticked = client.post(
        action, data={"csrf_token": get_csrf_token(page), "criteria_read": "yes"}, follow_redirects=False
    )
    assert ticked.status_code == 303
    project = project_service.get_project(db_session, project_id=_revision(db_session, response).project_id)
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_submitting_an_unfinished_application_marks_whats_missing(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    created = client.post("/projects/new", data={"csrf_token": csrf, "title": "Half done"}, follow_redirects=False)
    project_url = created.headers["location"]

    detail = client.get(project_url)
    response = client.post(
        f"{project_url}/submit", data={"csrf_token": get_csrf_token(detail.text), "criteria_read": "yes"}
    )

    assert response.status_code == 422
    for message in (
        "Describe the project in one sentence.",
        "Tell reviewers who you are and what experience you have.",
        "Say how you&#39;ll use the compute.",
        "Choose the card and hours a proof of concept needs.",
        "Choose the card and hours the finished product needs (a rough guess is fine).",
    ):
        assert message in response.text


def _project(db_session: Session, response) -> Project:
    project = project_service.get_project(db_session, project_id=_revision(db_session, response).project_id)
    db_session.refresh(project)
    return project


def test_save_and_submit_from_the_new_form_sends_the_proposal_at_once(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)

    response = _create(client, form_action="submit", criteria_read="yes")

    assert response.status_code == 303
    project = _project(db_session, response)
    assert project.status is ProjectStatus.PENDING_REVIEW
    assert project.title == "Cave Rover"
    assert "Project submitted for review." in client.get(response.headers["location"]).text


def test_save_and_submit_on_the_edit_form_includes_the_unsaved_edits(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client)
    project_url = response.headers["location"]
    edit = client.get(f"{project_url}/edit").text

    submitted = client.post(
        f"{project_url}/edit",
        data={
            "csrf_token": get_csrf_token(edit),
            **ANSWERS,
            "summary": "A rover that maps flooded caves.",
            "form_action": "submit",
            "criteria_read": "yes",
        },
        follow_redirects=False,
    )

    assert submitted.status_code == 303
    assert submitted.headers["location"] == project_url
    project = _project(db_session, response)
    assert project.status is ProjectStatus.PENDING_REVIEW
    assert project.current_revision.summary == "A rover that maps flooded caves."
    assert project.current_revision.submitted_at is not None


def test_save_and_submit_with_missing_answers_keeps_the_edits_and_marks_whats_missing(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    # Straight from the new form: the draft is made (and kept), and the reply is a redirect, so reloading the page
    # can't post the form again and make a second proposal.
    response = client.post(
        "/projects/new",
        data={"csrf_token": csrf, "title": "Half done", "form_action": "submit", "criteria_read": "yes"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    project_id = response.headers["location"].removeprefix("/projects/").removesuffix("/edit?check=1")
    assert response.headers["location"] == f"/projects/{project_id}/edit?check=1"
    project = project_service.get_project(db_session, project_id=project_id)
    assert project.title == "Half done"
    assert project.status is ProjectStatus.DRAFT

    page = client.get(response.headers["location"]).text
    assert "Your draft is saved, but it isn&#39;t submitted yet." in page
    assert "Some answers are missing or too long." in page
    assert "Describe the project in one sentence." in page
    assert 'value="Half done"' in page
    # The box was ticked; it's only unticked again, so it isn't flagged as one of the problems.
    assert "Read the Ganymede Submission Criteria, then tick the box." not in page


def test_save_and_submit_without_the_criteria_box_saves_but_does_not_submit(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client)
    project_url = response.headers["location"]
    edit = client.get(f"{project_url}/edit").text

    refused = client.post(
        f"{project_url}/edit",
        data={"csrf_token": get_csrf_token(edit), **ANSWERS, "title": "Cave Rover II", "form_action": "submit"},
        follow_redirects=False,
    )

    assert refused.headers["location"] == f"{project_url}/edit?check=1"
    project = _project(db_session, response)
    assert project.status is ProjectStatus.DRAFT
    assert project.title == "Cave Rover II"
    page = client.get(refused.headers["location"]).text
    assert "Read the Ganymede Submission Criteria, then tick the box." in page
    assert "Some answers are missing" not in page


def test_someone_off_the_team_cannot_save_and_submit(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client)
    project_url = response.headers["location"]

    login_as(OTHER_MEMBER_SUB)
    page = client.get("/projects/new").text
    refused = client.post(
        f"{project_url}/edit",
        data={"csrf_token": get_csrf_token(page), **ANSWERS, "form_action": "submit", "criteria_read": "yes"},
        follow_redirects=False,
    )

    assert refused.status_code in (403, 404)
    assert _project(db_session, response).status is ProjectStatus.DRAFT


def test_the_form_says_saving_isnt_submitting_and_enter_saves(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    project_url = _create(client).headers["location"]

    for page in (client.get("/projects/new").text, client.get(f"{project_url}/edit").text):
        assert "Your application goes to reviewers only once you submit it." in page
        assert 'name="criteria_read" value="yes"' in page
        # Enter presses a form's first submit button: past the no-JS "Estimate" buttons, "Save draft" comes before
        # "Save and submit for review", so Enter never sends an application.
        save = page.index('name="form_action" value="save"')
        assert save < page.index('name="form_action" value="submit"')
        # The edit page has no second, separate submit form that would leave unsaved edits behind.
        assert f'action="{project_url}/submit"' not in page


def test_a_draft_says_it_isnt_submitted_on_its_page_and_in_my_projects(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)
    response = _create(client)
    project_url = response.headers["location"]

    detail = client.get(project_url).text
    assert "Draft saved. It isn&#39;t sent to reviewers until you submit it." in detail
    assert "Not submitted yet." in detail
    assert 'href="#your-actions"' in detail
    assert 'id="your-actions"' in detail
    assert "Not submitted yet: it goes to reviewers once you submit it." in client.get("/").text

    client.post(f"{project_url}/submit", data={"csrf_token": get_csrf_token(detail), "criteria_read": "yes"})
    assert "Not submitted yet" not in client.get(project_url).text
    assert "Not submitted yet" not in client.get("/").text


def test_a_price_can_be_a_fraction_of_a_cent(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session)

    response = _create(client, poc_rate="0.0587")

    estimate = _revision(db_session, response).budget_estimate
    # $0.0587 x 40h = $2.348
    assert (estimate["rate_microusd"], estimate["total_cents"]) == (58_700, 235)
    assert "$0.0587/hr" in client.get(response.headers["location"]).text
    assert 'value="0.0587"' in client.get(f"{response.headers['location']}/edit").text

    refused = _create(client, poc_rate="0.05875")
    assert refused.status_code == 422 and "at most four decimal places" in refused.text


def test_an_amendment_adds_its_estimate_to_the_approved_budget(
    client: TestClient, login_as, db_session: Session, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    _seed_price(db_session, median_cents=100)
    # Proof of concept approved at $40; the finished product estimated at $400.
    project = approved_project(
        member,
        reviewer,
        budget_requested_cents=4_000,
        budget_estimate=estimate(4_000, name="A100", hours=40.0),
        full_budget_cents=40_000,
        full_budget_estimate=estimate(40_000, name="A100", hours=400.0),
    )
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}")
    client.post(f"/projects/{project.id}/amend", data={"csrf_token": get_csrf_token(page.text)})

    # The amendment starts from the finished product's estimate, on top of the $40 approved.
    edit = client.get(f"/projects/{project.id}/edit").text
    assert re.search(r'name="poc_budget"[^>]*value="440.00"', edit)
    assert 'data-base-cents="4000"' in edit

    # Estimating 100 more hours at $1/h fills in the new total: $40 + $100.
    posted = {
        "csrf_token": get_csrf_token(edit),
        **ANSWERS,
        "poc_hours": "100",
        "poc_budget": "999",
        "form_action": "estimate_poc",
    }
    response = client.post(f"/projects/{project.id}/edit", data=posted)
    assert re.search(r'name="poc_budget"[^>]*value="140.00"', response.text)

    saved = client.post(
        f"/projects/{project.id}/edit",
        data={**posted, "poc_budget": "140.00", "form_action": "save"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    detail = client.get(f"/projects/{project.id}").text
    assert "adds $100.00 to the $40.00 approved now" in detail
    assert "differs a lot" not in detail

    client.post(f"/projects/{project.id}/submit", data={"csrf_token": get_csrf_token(detail), "criteria_read": "yes"})
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")
    client.post(f"/projects/{project.id}/review", data={"csrf_token": get_csrf_token(page.text), "decision": "approve"})
    db_session.expire_all()
    assert budget.ceiling_cents(db_session, project_service.get_project(db_session, project_id=project.id)) == 14_000


def test_a_draft_saves_with_an_unfinished_estimate_and_says_so(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    page = client.get(f"/projects/{project.id}/edit")
    form = {"csrf_token": get_csrf_token(page.text), "title": "Rover", "experience": "Robots.", "poc_hours": "10"}

    saved = client.post(f"/projects/{project.id}/edit", data=form)

    assert "Draft saved" in saved.text
    assert "The proof of concept estimate isn&#39;t finished" in saved.text
    db_session.refresh(project.current_revision)
    assert project.current_revision.experience == "Robots."

    refused = client.post(f"/projects/{project.id}/edit", data={**form, "form_action": "submit"})
    assert refused.status_code == 422
    assert "Not saved yet" in refused.text and "Choose a GPU type." in refused.text


def test_an_estimate_whose_card_left_the_price_list_is_kept(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    """The card disappearing from Krater's prices must not stop a team saving, or lose the estimate it had."""
    project = create_project(login_as(MEMBER_SUB))
    draft = project.current_revision
    estimate = draft.budget_estimate
    assert estimate, "the factory's draft has an estimate, and this database has no prices"
    db_session.commit()
    page = client.get(f"/projects/{project.id}/edit").text
    assert "(no current price)" in page
    fields = {
        name: re.search(rf'name="poc_{name}"[^>]*?value="([^"]*)"', page, re.S)[1]
        for name in ("hours", "margin_percent", "gpu_count")
    }
    card = f"{estimate['accelerator_name']}:{estimate['accelerator_count']}"

    saved = client.post(
        f"/projects/{project.id}/edit",
        data={
            "csrf_token": get_csrf_token(page),
            "title": "New title",
            "poc_gpu": card,
            "poc_basis": estimate["basis"],
            "poc_budget": "100",
            **{f"poc_{name}": value for name, value in fields.items()},
        },
    )

    assert "Draft saved" in saved.text and "estimate isn&#39;t finished" not in saved.text
    db_session.refresh(project)
    db_session.refresh(draft)
    assert (project.title, draft.budget_estimate) == ("New title", estimate)
