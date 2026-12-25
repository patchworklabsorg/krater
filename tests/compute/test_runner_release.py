"""Partner machines run what these routes serve, so only code with an owner (.github/CODEOWNERS) may decide that."""

from __future__ import annotations

import pytest
from fastapi import APIRouter
from starlette.routing import Match

from krater.config import Settings
from krater.web.app import create_app
from krater.web.routers import partner_agent, runner


def test_the_served_program_is_the_one_that_the_dockerfile_built() -> None:
    default = Settings.model_fields["compute_runner_binary_path"].default

    assert default == "/app/runner/dist/krater-runner-linux-amd64"


@pytest.mark.parametrize(
    ("method", "path", "router"),
    [
        ("GET", "/runner/v1/krater-runner", runner.router),
        ("GET", "/runner/v1/agent", runner.router),
        ("POST", "/partner/v1/poll", partner_agent.router),
    ],
)
def test_no_other_route_answers_for_the_program(method: str, path: str, router: APIRouter) -> None:
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    first = next(r for r in create_app().router.routes if r.matches(scope)[0] is Match.FULL)

    assert getattr(first, "original_router", None) is router
