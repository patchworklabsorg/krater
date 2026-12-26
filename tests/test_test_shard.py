"""CI splits the suite over machines with scripts/test_shard.py: no test file may get lost."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _shard(index: int, total: int) -> list[str]:
    command = [sys.executable, "scripts/test_shard.py", str(index), str(total)]
    return subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True).stdout.split()


def test_each_test_file_runs_on_exactly_one_machine() -> None:
    given = [name for index in range(1, 5) for name in _shard(index, 4)]
    assert len(given) == len(set(given))
    files = {*ROOT.glob("tests/**/test_*.py"), *ROOT.glob("tests/**/*_test.py")}
    assert set(given) == {path.relative_to(ROOT).as_posix() for path in files}
