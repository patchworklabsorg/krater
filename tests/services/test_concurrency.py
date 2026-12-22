"""A real concurrency test for the two-reviewers-approve-at-once race (finding: concurrent approvals
double-apply budget). It uses two threads and two independent `Session`s against the real test
database, since it needs both threads to see each other's *committed* work -- something the rest of
the suite's SAVEPOINT-per-test `db_session` fixture (see `tests/conftest.py`) can't do, as a nested
SAVEPOINT's writes aren't visible to a second connection until the outer transaction (which the fixture
never commits) does. So this test manages its own committed rows against the shared `engine` fixture,
and cleans them up itself in a `finally` block. Adapted from the reviewer's `race.py` reproduction.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from krater.models import (
    AuditEvent,
    BudgetEntry,
    ComputeEvent,
    ComputeJob,
    ComputeJobState,
    ImageImport,
    Project,
    ProjectRevision,
    ProjectStatus,
    QuiltOutbox,
    Review,
    ReviewDecision,
    ReviewSource,
    User,
)
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING
from krater.services import compute_watch, projects
from krater.services.actor import Actor
from krater.services.errors import DomainError
from krater.storage.fake import FakeObjectStore
from tests.factories import new_project
from tests.services.test_compute_watch import _job

_MEMBER = frozenset({"ganymede:member"})
_REVIEWER = frozenset({"ganymede:member", "ganymede:reviewer"})


def _make_user(session: Session, tag: str) -> User:
    unique = uuid.uuid4().hex
    user = User(weave_sub=f"RACE-{tag}-{unique}")
    session.add(user)
    session.flush()
    return user


def _cleanup(engine: Engine, *, project_id: uuid.UUID, user_ids: list[uuid.UUID]) -> None:
    with Session(engine) as session:
        session.execute(
            sa.update(Project)
            .where(Project.id == project_id)
            .values(current_revision_id=None, approved_revision_id=None)
        )
        session.execute(
            sa.delete(Review).where(
                Review.revision_id.in_(sa.select(ProjectRevision.id).where(ProjectRevision.project_id == project_id))
            )
        )
        session.execute(sa.delete(BudgetEntry).where(BudgetEntry.project_id == project_id))
        session.execute(sa.delete(QuiltOutbox).where(QuiltOutbox.external_id == str(project_id)))
        session.execute(sa.delete(ProjectRevision).where(ProjectRevision.project_id == project_id))
        session.execute(sa.delete(Project).where(Project.id == project_id))
        session.execute(sa.delete(User).where(User.id.in_(user_ids)))
        session.commit()


def test_two_concurrent_approvals_do_not_double_apply_the_budget(engine: Engine, weave) -> None:
    """Two reviewers approve the same revision at (as close to) the same instant. Without a lock on the
    project row, both threads can each read the revision as still-`pending`, each independently see the
    (default, 1-approval) policy as satisfied by their own review, and each run `_apply_approve` --
    writing two `initial_approval` `BudgetEntry` rows and granting the budget twice. With the lock, the
    second thread blocks until the first commits, then re-reads and finds the revision already decided.
    """
    with Session(engine) as setup:
        submitter = _make_user(setup, "sub")
        reviewer_a = _make_user(setup, "r1")
        reviewer_b = _make_user(setup, "r2")
        weave.put_user(submitter.weave_sub, roles=["member"], minor=False)
        project = new_project(
            setup, Actor(submitter, _MEMBER), title="Race", write_up="w", budget_requested_cents=10_000
        )
        projects.submit(setup, Actor(submitter, _MEMBER), project=project, criteria_read=True)
        setup.commit()
        project_id = project.id
        revision_id = project.current_revision_id
        user_ids = [submitter.id, reviewer_a.id, reviewer_b.id]

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(reviewer_id: uuid.UUID) -> None:
        with Session(engine) as session:
            revision = session.get(ProjectRevision, revision_id)
            reviewer = session.get(User, reviewer_id)
            actor = Actor(reviewer, _REVIEWER)
            barrier.wait()  # both threads start their `record_review` call at the same time
            try:
                projects.record_review(
                    session,
                    actor,
                    revision=revision,
                    decision=ReviewDecision.APPROVE,
                    source=ReviewSource.WEB,
                    weave_client=weave,
                )
                session.commit()
                with lock:
                    outcomes.append("approved")
            except DomainError:
                session.rollback()
                with lock:
                    outcomes.append("rejected")

    threads = [threading.Thread(target=worker, args=(rid,)) for rid in (reviewer_a.id, reviewer_b.id)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Exactly one of the two approvals must have gone through; the other must have lost the race
        # against the lock and been rejected by the (re-validated, post-lock) state check.
        assert sorted(outcomes) == ["approved", "rejected"]

        with Session(engine) as check:
            reloaded = check.get(Project, project_id)
            assert reloaded.status is ProjectStatus.APPROVED

            entries = check.scalars(sa.select(BudgetEntry).where(BudgetEntry.project_id == project_id)).all()
            initial_approvals = [e for e in entries if e.kind.value == "initial_approval"]
            assert len(initial_approvals) == 1, [e.amount_cents for e in initial_approvals]
            assert initial_approvals[0].amount_cents == 10_000

            reviews = check.scalars(sa.select(Review).where(Review.revision_id == revision_id)).all()
            assert len(reviews) == 1
    finally:
        _cleanup(engine, project_id=project_id, user_ids=user_ids)


def test_deleting_a_finished_projects_images_does_not_deadlock_with_an_import_that_ends(engine: Engine) -> None:
    """The import holds its image's lock when it updates the jobs that wait for it (`image_import.run_one`). The
    deletion cancels those jobs and then takes the image's lock, so it may not hold both."""
    now = datetime.now(UTC)
    with Session(engine) as setup:
        user = _make_user(setup, "del")
        project = Project(submitter_id=user.id, title="Race", status=ProjectStatus.COMPLETED, files_delete_on=now)
        setup.add(project)
        setup.flush()
        image = ImageImport(
            project_id=project.id,
            source_digest="sha256:" + "d" * 64,
            source_image="a/b:1",
            state=IMPORT_PENDING,
            attempts=1,
            created_at=now,
        )
        setup.add(image)
        setup.flush()
        job = _job(setup, project, Actor(user, _MEMBER))
        job.state, job.image_import_id = ComputeJobState.QUEUED, image.id
        setup.commit()
        project_id, image_id, job_id, user_id = project.id, image.id, job.id, user.id

    outcome: list[object] = []

    def delete() -> None:
        store = FakeObjectStore()
        with Session(engine, autoflush=False, expire_on_commit=False) as session:
            try:
                outcome.append(compute_watch.delete_due_files(session, store, store, now=now))
            except sa.exc.OperationalError as exc:
                outcome.append(exc)

    deletion = threading.Thread(target=delete)
    try:
        with Session(engine) as importer:
            importer.get(ImageImport, image_id, with_for_update=True)
            deletion.start()
            _wait_for_a_blocked_query(engine)
            importer.execute(sa.update(ComputeJob).where(ComputeJob.id == job_id).values(queued_at=now))
            importer.commit()
        deletion.join(timeout=30)

        assert outcome == [[project_id]]
        with Session(engine) as check:
            assert check.get(ComputeJob, job_id).state is ComputeJobState.CANCELLED
            assert check.get(ImageImport, image_id).state == IMPORT_FAILED
    finally:
        deletion.join(timeout=30)
        with Session(engine) as session:
            session.execute(sa.delete(AuditEvent).where(AuditEvent.project_id == project_id))
            session.execute(sa.delete(ComputeEvent).where(ComputeEvent.job_id == job_id))
            session.execute(sa.delete(ComputeJob).where(ComputeJob.id == job_id))
            session.execute(sa.delete(ImageImport).where(ImageImport.id == image_id))
            session.commit()
        _cleanup(engine, project_id=project_id, user_ids=[user_id])


def _wait_for_a_blocked_query(engine: Engine) -> None:
    """Until another connection to this database waits for a lock."""
    waiting = sa.text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with engine.connect() as connection:
            if connection.scalar(waiting):
                return
        time.sleep(0.02)
    raise AssertionError("the deletion never waited for the import")
