"""The files of one part of the tests, for GitHub, where the parts run side by side: ``python tests/parts.py 1 3``.

Every file is in exactly one part (tests/test_parts.py). A new file needs no entry here: it counts by its size.
"""

import sys
from pathlib import Path
from typing import Dict, List

TESTS = Path(__file__).resolve().parent
# Seconds on GitHub, only of the slow files and only to give every part about the same time.
SECONDS: Dict[str, float] = {}
BYTES_PER_SECOND = 12_000


def files() -> List[str]:
    """What ``pytest tests/`` finds, in its order."""
    return sorted({path.relative_to(TESTS).as_posix() for pattern in ("test_*.py", "*_test.py") for path in TESTS.rglob(pattern)})


def part(number: int, of: int) -> List[str]:
    """Part ``number`` (from 1): the slowest file goes first, each to the part that has the least so far."""
    if not 1 <= number <= of:
        raise ValueError(f"there is no part {number} of {of}")
    seconds = {name: SECONDS.get(name, (TESTS / name).stat().st_size / BYTES_PER_SECOND) for name in files()}
    parts, sums = [[] for _ in range(of)], [0.0] * of
    for name in sorted(seconds, key=lambda name: (-seconds[name], name)):
        least = sums.index(min(sums))
        parts[least].append(name)
        sums[least] += seconds[name]
    return sorted(parts[number - 1])


if __name__ == "__main__":
    print("\n".join(f"tests/{name}" for name in part(int(sys.argv[1]), int(sys.argv[2]))))
