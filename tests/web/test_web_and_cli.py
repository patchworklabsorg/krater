"""Everything that the `krater` command does has its place on the website, or a reason why not: each subcommand and
option has a row in docs/compute/web-and-cli.md, and what a row names exists."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from krater.web.app import create_app
from tests.cli_modules import cli_module

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "compute" / "web-and-cli.md"
TEMPLATES = REPO / "krater" / "web" / "templates" / "compute"
#: The command's own help, which every program has.
SKIPPED = {"--help"}


def _of_the_command() -> set[str]:
    """`submit`, `submit --name`, `secrets set`..., and `krater --json` for what stands before a subcommand."""

    def walk(parser: argparse.ArgumentParser, path: str) -> set[str]:
        found = set()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, each in action.choices.items():
                    found |= walk(each, f"{path} {name}".strip())
            elif action.option_strings and action.help != argparse.SUPPRESS:
                name = next(option for option in action.option_strings if option.startswith("--"))
                if name not in SKIPPED:
                    found.add(f"{path or 'krater'} {name}")
        if path and not any(isinstance(action, argparse._SubParsersAction) for action in parser._actions):
            found.add(path)
        return found

    return walk(cli_module("main")._parser(), "")


def _rows() -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| `"):
            continue
        commands, place = line.strip("| ").split(" | ")
        for command in re.findall(r"`([^`]+)`", commands):
            assert command not in rows, f"{command} has two rows"
            rows[command] = place
    return rows


ROWS = _rows()
IN_THE_TERMINAL = {command: place for command, place in ROWS.items() if place.startswith("Terminal only")}
ON_THE_WEBSITE = {command: place for command, place in ROWS.items() if command not in IN_THE_TERMINAL}


def test_each_command_and_option_has_a_row() -> None:
    needed = {
        each
        for each in _of_the_command()
        # The options of a command that is only in the terminal go with it.
        if not (" --" in each and each.split(" --")[0] in IN_THE_TERMINAL)
    }
    missing, gone = needed - set(ROWS), set(ROWS) - _of_the_command()
    assert not missing, f"give {sorted(missing)} a place on the website, and a row in {DOC.name}, or say why not"
    assert not gone, f"the krater command has no {sorted(gone)}"


@pytest.mark.parametrize("command", sorted(IN_THE_TERMINAL))
def test_what_stays_in_the_terminal_has_a_reason(command) -> None:
    assert re.match(r"Terminal only: \w.{20,}", IN_THE_TERMINAL[command])


def test_the_pages_and_fields_exist() -> None:
    routes = {f"{method} {path}" for method, path in _routes(create_app())}
    form = "\n".join(path.read_text(encoding="utf-8") for path in _form_templates())
    for command, place in ON_THE_WEBSITE.items():
        pages, fields = re.findall(r"`((?:GET|POST) [^`]+)`", place), re.findall(r"`field=(\w+)`", place)
        assert pages or fields, f"{command}: name its page or its fields"
        assert set(pages) <= routes, f"{command}: {set(pages) - routes}"
        for field in fields:
            assert f'name="{field}"' in form, f"{command}: the job form has no field {field}"


def _form_templates() -> list[Path]:
    """The job form, and the parts that it includes."""
    form = TEMPLATES / "new.html"
    parts = re.findall(r'include "compute/([^"]+)"', form.read_text(encoding="utf-8"))
    return [form, *(TEMPLATES / part for part in parts)]


def _routes(app) -> set[tuple[str, str]]:
    found = set()
    waiting = list(app.routes)
    while waiting:
        route = waiting.pop()
        waiting += getattr(getattr(route, "original_router", None), "routes", [])
        found |= {(method, route.path) for method in getattr(route, "methods", None) or ()}
    return found
