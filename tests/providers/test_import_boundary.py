"""Only a provider's own package knows that provider: Krater Compute reads the neutral shapes in `krater.providers`."""

from __future__ import annotations

import ast
from pathlib import Path

KRATER = Path(__file__).resolve().parents[2] / "krater"

#: Provider packages, and the one file outside each that may import it: the registration in `krater.providers`.
PROVIDER_PACKAGES = ("krater.vast", "krater.lambda_cloud", "krater.azure", "krater.ospool", "krater.partner")
REGISTRATION = KRATER / "providers" / "__init__.py"
#: Modules of a provider package that aren't the compute provider: OSG's usage accounting, which the OSPool grants
#: import reads (`krater.services.ospool_grants`); partner compute's agent API, its machines' loans to staging, tokens,
#: room for jobs and which can run one, sites file, agreement to shells and notional rate, which the portal serves and
#: its pages read; which of its machines has a model, which runners ask.
NOT_A_PROVIDER = (
    "krater.ospool.accounting",
    "krater.partner.agent",
    "krater.partner.fit",
    "krater.partner.loans",
    "krater.partner.machine_tokens",
    "krater.partner.model_sharing",
    "krater.partner.notional",
    "krater.partner.room",
    "krater.partner.shells",
    "krater.partner.sites",
)


def _imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module))
            if node.module == "krater":  # `from krater import vast`
                found += [(node.lineno, f"krater.{alias.name}") for alias in node.names]
    return found


def _forbidden(module: str, path: Path) -> str | None:
    if module in NOT_A_PROVIDER:
        return None
    for package in PROVIDER_PACKAGES:
        if module != package and not module.startswith(package + "."):
            continue
        own = KRATER / package.removeprefix("krater.")
        if path == REGISTRATION or own in path.parents:
            return None
        return package
    return None


def test_only_a_providers_own_package_imports_it() -> None:
    offenders = []
    for path in sorted(KRATER.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, module in _imports(tree):
            if _forbidden(module, path):
                offenders.append(f"{path.relative_to(KRATER.parent)}:{lineno} imports {module}")
    assert offenders == []


def test_the_check_catches_each_form_of_import(tmp_path: Path) -> None:
    source = "import krater.vast\nfrom krater.vast.types import Offer\nfrom krater import vast\n"
    tree = ast.parse(source)
    elsewhere = KRATER / "compute" / "scheduler.py"
    caught = [module for _, module in _imports(tree) if _forbidden(module, elsewhere)]
    assert caught == ["krater.vast", "krater.vast.types", "krater.vast"]
    inside = KRATER / "vast" / "client.py"
    assert [module for _, module in _imports(tree) if _forbidden(module, inside)] == []
