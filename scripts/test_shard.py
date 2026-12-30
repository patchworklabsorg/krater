"""Print the test files of one of several CI machines: `python scripts/test_shard.py 1 4`.

The largest files go first, each to the machine with the fewest bytes so far. File size stands in for run time, so there
is no list of times to keep. Every file goes to exactly one machine, so a new test file needs no change here.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def shard(files: dict[str, int], index: int, total: int) -> list[str]:
    """The files of machine `index`, from 1 to `total`. `files` is each file's size."""
    machines: list[tuple[int, list[str]]] = [(0, []) for _ in range(total)]
    for name in sorted(files, key=lambda name: (-files[name], name)):
        smallest = min(range(total), key=lambda i: machines[i][0])
        size, names = machines[smallest]
        machines[smallest] = (size + files[name], [*names, name])
    return sorted(machines[index - 1][1])


def main() -> None:
    index, total = int(sys.argv[1]), int(sys.argv[2])
    if not 1 <= index <= total:
        sys.exit("usage: test_shard.py INDEX TOTAL, with INDEX from 1 to TOTAL")
    # As `testpaths` and pytest's own rule for the names of test files.
    found = {*ROOT.glob("tests/**/test_*.py"), *ROOT.glob("tests/**/*_test.py")}
    names = shard({path.relative_to(ROOT).as_posix(): path.stat().st_size for path in found}, index, total)
    if not names:
        sys.exit("no test files for this machine")
    print("\n".join(names))


if __name__ == "__main__":
    main()
