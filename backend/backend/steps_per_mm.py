"""Reading the printer's steps/mm back, and comparing them with the profile's.

Marlin keeps an M92 in RAM until it is powered off (EEPROM is disabled on
the Printess boards), so one wrong M92 lasts until a power cycle. After every
M92 Octaris sends, and when a profile is selected, it sends a bare `M92`,
which Marlin answers with the values it uses:

    echo:; Steps per unit:
    echo:  M92 X3200.00 Y3200.00 Z3200.00 A3200.00 ...
    ok

M503 lists the same `M92 ...` line among its other settings; both are read.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from backend.printer import steps_text

# The query sent to read the steps/mm back
READ_COMMAND = "M92"
# Marlin reports two decimals
TOLERANCE = 0.01

# "M92" as a word, after the start, "echo:" or a space, then its letter/number words
_M92_LINE = re.compile(r"(?:^|[\s:])M92((?:\s+[A-Z][-+]?\d+(?:\.\d*)?)+)")
_WORD = re.compile(r"([A-Z])([-+]?\d+(?:\.\d*)?)")


@dataclass(frozen=True)
class Mismatch:
    axis: str
    # None: the printer didn't report this axis
    reported: float | None
    expected: float

    def __str__(self) -> str:
        expected = steps_text(self.expected)
        if self.reported is None:
            return f"{self.axis} not reported (expected {expected})"
        return f"{self.axis} {steps_text(self.reported)} (expected {expected})"


def parse_steps_per_mm(reply: str) -> dict[str, float] | None:
    """The steps/mm per axis in a reply to `M92` or `M503`, e.g.
    {"X": 3200.0, "U": 800.0}; None if it has no M92 line. A per-extruder
    line (`M92 T1 E95.00`) is skipped: Octaris drives no E axis."""
    found: dict[str, float] = {}
    for line in reply.splitlines():
        match = _M92_LINE.search(line.strip())
        if match is None:
            continue
        words = {letter: float(value) for letter, value in _WORD.findall(match.group(1))}
        if "T" in words:
            continue
        found.update(words)
    return found or None


def mismatches(expected: Mapping[str, float], reported: Mapping[str, float]) -> list[Mismatch]:
    """The axes of `expected` the printer reports another value for (or
    none at all), in `expected`'s order."""
    result = []
    for axis, want in expected.items():
        have = reported.get(axis)
        if have is None or abs(have - want) > TOLERANCE:
            result.append(Mismatch(axis, have, want))
    return result


def describe(found: list[Mismatch]) -> str:
    """ "U 800 (expected 3200), D not reported (expected 3200)"."""
    return ", ".join(str(m) for m in found)
