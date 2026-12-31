"""First-come, first-served waiting line for this backend's object jobs.

Only the job at the front asks for the shared admission, so jobs start in the
order their boxes were submitted. Every change of that order is saved, so a
restarted backend rebuilds the same line without trusting any clock.
"""
from __future__ import annotations

from collections.abc import Callable
import logging
from threading import Lock
from time import monotonic

from app.heavy_work import NextTurn, admission_freed, refuse_new_tools

# The server's own logger, so these reach the service log.
_log = logging.getLogger("uvicorn.error")

# Two polls: long enough for another backend's front job to notice a free computer.
GIVE_WAY_SECONDS = 10.0


class JobLine:
    def __init__(self, save: Callable[[list[str]], None] = lambda order: None) -> None:
        # The running job keeps its place at the front until it ends.
        self._waiting: list[str] = []
        self._save = save
        self._saving = Lock()
        self._next_turn = NextTurn()
        self._give_way_until: float | None = None
        # Set once the backend is stopping. Jobs still in line then stay queued on
        # disk for the next start. A plain flag, so a signal handler can set it.
        self.closed = False
        # Held while a job runs, so a stopping backend can wait for it to end.
        self.running = Lock()

    def open(self) -> None:
        with admission_freed:
            self._waiting.clear()
            self.closed = False

    def close(self) -> None:
        """Freeze the line and let the running job start nothing more. Signal-handler safe."""
        self.closed = True
        refuse_new_tools()

    def join(self, *scan_ids: str) -> None:
        """Take the last places, in this order. A job already in line keeps its place."""
        with self._saving:
            with admission_freed:
                self._waiting += [scan_id for scan_id in scan_ids if scan_id not in self._waiting]
                order = list(self._waiting)
            try:
                self._save(order)
            except OSError as error:
                # Only the order after a restart depends on this; file times stand in.
                _log.warning("The waiting order could not be saved: %s", error)

    def leave(self, scan_id: str) -> None:
        """Let the next job forward. Every job that joined must leave, however it ends."""
        if self.is_first(scan_id):
            self.admitted()
        with admission_freed:
            if scan_id in self._waiting and not self.closed:
                self._waiting.remove(scan_id)
            admission_freed.notify_all()

    def is_empty(self) -> bool:
        with admission_freed:
            return not self._waiting

    def is_first(self, scan_id: str) -> bool:
        with admission_freed:
            return self._waiting[:1] == [scan_id] or scan_id not in self._waiting

    def may_ask(self, scan_id: str) -> bool:
        """First in line, and not giving way to another backend on this computer.

        A finished job hands over at once, so without this the longest line here
        would keep every other backend waiting until it is empty.
        """
        if not self.is_first(scan_id):
            return False
        if self._next_turn.claim():
            return True
        # Someone else's front job was here first. Let it go, but not for ever: it
        # may be suspended, and then it must not hold up this line.
        if self._give_way_until is None:
            self._give_way_until = monotonic() + GIVE_WAY_SECONDS
        return monotonic() >= self._give_way_until

    def admitted(self) -> None:
        """The front job stopped waiting; another backend may line up for the next turn."""
        self._next_turn.release()
        self._give_way_until = None

    def wait_until_first(self, scan_id: str, deadline: float) -> bool:
        """Sleep until every earlier job has left or the line closes; False at the deadline."""
        with admission_freed:
            return admission_freed.wait_for(
                lambda: self.closed or self.is_first(scan_id), max(0.0, deadline - monotonic())
            )
