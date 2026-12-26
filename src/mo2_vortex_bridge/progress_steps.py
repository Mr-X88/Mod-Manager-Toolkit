"""Gives every operation behind a progress bar its own number."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from typing import Iterable

# What a transfer into Vortex still does after the last mod, in this order.
FINISH_STEPS = (
    "archive_check", "fomod_write", "overwrite_check", "mod_rules", "file_commit", "staging_rules", "database",
)


class StepNumbers:
    """Number the operations of a plan in the order in which they really run.

    Planned operations that turn out not to be needed are left out: the numbers
    stay consecutive and the total shrinks. A number never goes back; reports of
    an unknown or an earlier operation belong to the one that is running.
    """

    def __init__(self, plan: Iterable[str]) -> None:
        self.plan = tuple(plan)
        self.index = -1
        self.number = 0

    def position(self, step: str) -> tuple[int, int]:
        """Return the number of ``step`` and the total after it has started."""
        index = self.plan.index(step) if step in self.plan else -1
        if index > self.index:
            self.index = index
            self.number += 1
        number = max(1, self.number)
        return number, number + max(0, len(self.plan) - 1 - max(0, self.index))


class SeenSteps:
    """Number operations whose plan is unknown, for example those of Reliquary."""

    def __init__(self) -> None:
        self.run = 0
        self.numbers: dict[tuple[int, str], int] = {}

    def start_run(self) -> None:
        """Another program run repeats its operations: they get new numbers."""
        self.run += 1

    def number(self, step: str) -> int:
        return self.numbers.setdefault((self.run, step), len(self.numbers) + 1)
