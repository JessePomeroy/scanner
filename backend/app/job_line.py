"""First-come, first-served waiting line for this backend's object jobs.

Only the job at the front asks for the shared admission, so the order boxes were
submitted in is the order jobs start in. The line lives in memory; its order comes
from each job's queued checkpoint, so a restarted backend rebuilds the same line.
"""
from __future__ import annotations

from bisect import insort
from time import monotonic

from app.heavy_work import admission_freed

# When the box was submitted (nanoseconds), then the scan ID to settle a tie.
Turn = tuple[int, str]


class JobLine:
    def __init__(self) -> None:
        self._waiting: list[Turn] = []

    def join(self, turn: Turn) -> None:
        with admission_freed:
            insort(self._waiting, turn)

    def leave(self, turn: Turn) -> None:
        """Let the next job forward. Every job that joined must leave, however it ends."""
        with admission_freed:
            self._waiting.remove(turn)
            admission_freed.notify_all()

    def is_first(self, turn: Turn) -> bool:
        with admission_freed:
            return self._waiting[0] == turn

    def wait_until_first(self, turn: Turn, deadline: float) -> bool:
        """Sleep until every earlier job has left; False if the deadline comes first."""
        with admission_freed:
            return admission_freed.wait_for(
                lambda: self._waiting[0] == turn, max(0.0, deadline - monotonic())
            )
