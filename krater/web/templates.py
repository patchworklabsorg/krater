"""The single Jinja2Templates instance the web app renders from."""

from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

from krater.config import get_settings
from krater.services import compute_requests, funding_holds, provider_settings, saved_files, submit_checks
from krater.services.actor import GROUP_ADMIN, GROUP_REVIEWER
from krater.services.budget import format_cents
from krater.web import command_bar
from krater.web.csrf import register_csrf_template_global
from krater.web.estimator_form import summary_text_from_dict
from krater.web.flash import register_flash_template_global
from krater.web.money import format_per_tb, format_rate
from krater.web.textfmt import clock, day, duration, format_size, markdown, minutes_ago, nl2br, when

TEMPLATES_DIR = Path(__file__).parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
register_csrf_template_global(templates)
register_flash_template_global(templates)
templates.env.filters["dollars"] = format_cents
templates.env.filters["rate"] = format_rate
templates.env.filters["per_tb"] = format_per_tb
templates.env.filters["filesize"] = format_size
templates.env.filters["nl2br"] = nl2br
templates.env.filters["minutes_ago"] = minutes_ago
templates.env.filters["duration"] = duration
templates.env.filters["longest_runtime"] = provider_settings.runtime_text
templates.env.filters["when"] = when
templates.env.filters["clock"] = clock
templates.env.filters["day"] = day

templates.env.filters["markdown"] = markdown
templates.env.filters["estimate_summary"] = summary_text_from_dict
templates.env.filters["ask_text"] = compute_requests.ask_text


#: Session key remembering the last answer, for pages that never load the user (the gallery, pricing, error pages).
NAV_ADMIN_KEY = "nav_admin"
NAV_REVIEWER_KEY = "nav_reviewer"


def _nav_has_role(request, role: str, key: str) -> bool:
    """Whether the navigation bar shows `role`'s link. Display only, from the roles Weave last gave
    (`users.roles_cached`); the page behind the link checks Weave fresh. False on a page with no signed-in user.

    A page that loaded the user (`krater.web.deps.current_user`) answers from it and remembers the answer in the
    signed session cookie, as sign-in does the name; a page that didn't uses the remembered answer."""
    session = request.session if "session" in request.scope else {}
    if not session.get("user_id"):
        return False
    user = getattr(request.state, "nav_user", None)
    if user is None:
        return bool(session.get(key))
    has_role = role in (user.roles_cached or [])
    if bool(session.get(key)) != has_role:
        session[key] = has_role
    return has_role


def nav_is_admin(request) -> bool:
    return _nav_has_role(request, GROUP_ADMIN, NAV_ADMIN_KEY)


def nav_is_reviewer(request) -> bool:
    return _nav_has_role(request, GROUP_REVIEWER, NAV_REVIEWER_KEY)


templates.env.globals["nav_is_admin"] = nav_is_admin
templates.env.globals["nav_is_reviewer"] = nav_is_reviewer

# Read at render time, not import time, so a test can change the setting.
templates.env.globals["is_staging"] = lambda: get_settings().staging
templates.env.globals["funding_hold_label"] = lambda hold: funding_holds.LABELS[hold].lower()
templates.env.globals["unsaved_files"] = saved_files.whole_warning
templates.env.globals["unsaved_files_of_machine"] = saved_files.warning
templates.env.globals["submit_not_final"] = submit_checks.not_final
templates.env.globals["submission_criteria_url"] = lambda: get_settings().submission_criteria_url
# The apps the ⌘K command bar may ask, for the environment this deployment runs in. The server picks it, so the
# browser never chooses its own peers (see krater.web.command_bar).
templates.env.globals["command_bar_registry"] = lambda: command_bar.page_json(get_settings())
# Who the bar keeps its recent picks for. A digest of the Krater user id, so one person's picks are
# never read by the next person at this browser (see krater.web.command_bar.person_key).
templates.env.globals["command_bar_person"] = command_bar.person_key
