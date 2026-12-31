"""Fail-fast, per-user admission for local reconstruction and Blender work.

Keep the lock inode: never unlink it, and never explicitly unlock an inherited
descriptor. Native workers inherit the open file description, so even a killed
Python supervisor cannot admit another job until its native worker exits.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import asyncio
from datetime import datetime, timezone
import fcntl
from functools import wraps
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
from time import monotonic, sleep
import weakref
from typing import Callable, Iterator, ParamSpec, TypeVar


class HeavyWorkBusy(RuntimeError):
    """Admission denied; nothing has been queued or started."""


class HeavyWorkUnavailable(HeavyWorkBusy):
    """Admission cannot be checked safely; use the same fail-closed lifecycle.

    Unlike plain contention this will not clear by waiting, so queues must not
    retry it.
    """


_current: ContextVar[tuple[Reservation, tuple[int, int, int | None]] | None] = ContextVar(
    'scanner_heavy_work_fd', default=None
)
# Notified when this process gives up an admission. Other processes cannot notify
# it, and a surviving native child may still hold the lock, so waiters also poll.
admission_freed = threading.Condition()
_freed_count = 0
# Workflows running in this process now.
_active: list[Reservation] = []
# Written into the admission record so a restarted service can recognise its own.
_service: str | None = None
P = ParamSpec('P')
T = TypeVar('T')


def _identity() -> tuple[int, int, int | None]:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return os.getpid(), threading.get_ident(), id(task) if task is not None else None


def lock_path() -> Path:
    """All launchers use this same inode; override only for tests/deployment."""
    return Path(os.environ.get('SCANNER_HEAVY_LOCK', str(
        Path.home() / '.local/state/scanner/heavy-work.lock'
    ))).absolute()


def _current_worker_unit() -> str | None:
    """Derive our unit from kernel membership, never from a user-supplied name."""
    try:
        groups = Path('/proc/self/cgroup').read_text().splitlines()
    except OSError:
        return None
    for group in groups:
        path = group.split(':', 2)[-1]
        for part in reversed(path.split('/')):
            if re.fullmatch(r'scanner-(?:reconstruct|blender)-[A-Za-z0-9_-]+\.service', part):
                return part
    return None


def check_legacy_workers(*, excluding: str | None = None) -> None:
    """Read-only migration check for old user units that predate this lock.

    On hosts without a user systemd manager the flock still protects all new
    launchers. An available but unreadable manager is not treated as idle.
    """
    if not Path(f'/run/user/{os.getuid()}/systemd/private').exists():
        return
    own_unit = _current_worker_unit()
    if excluding is not None and excluding != own_unit:
        raise HeavyWorkUnavailable('Worker service identity does not match this process cgroup.')
    if shutil.which('systemctl') is None:
        raise HeavyWorkUnavailable('Cannot inspect legacy Scanner workers: systemctl is unavailable.')
    try:
        result = subprocess.run(
            ['systemctl', '--user', 'list-units', 'scanner-reconstruct-*.service',
             'scanner-blender-*.service', '--state=active,activating,reloading,deactivating',
             '--plain', '--no-legend', '--no-pager'],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HeavyWorkBusy(f'Cannot inspect legacy Scanner workers: {error}') from error
    if result.returncode:
        raise HeavyWorkBusy('Cannot inspect legacy Scanner workers; check the user service manager.')
    units = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
    competing = [unit for unit in units if unit != own_unit]
    if competing:
        raise HeavyWorkBusy('Another Scanner worker is active: ' + ', '.join(competing)
                            + '. Wait for it to finish, then retry manually.')


class Reservation:
    """One-shot admission transferable from an HTTP route to its worker thread."""
    def __init__(self, fd: int):
        self._fd = fd
        self._close = weakref.finalize(self, os.close, fd)
        self._mutex = threading.Lock()
        self._started = False
        self.refuses_tools = False

    def close(self) -> None:
        # close, never LOCK_UN: native children may still own this description.
        global _freed_count
        self._close()
        with admission_freed:
            _freed_count += 1
            admission_freed.notify_all()

    def share(self) -> Reservation:
        """A second admission on the same lock, for a thread doing another part of the
        same job. The next job is admitted when both are closed."""
        return Reservation(os.dup(self._fd))

    @contextmanager
    def activate(self) -> Iterator[None]:
        with self._mutex:
            if self._started or not self._close.alive:
                raise HeavyWorkBusy('This Scanner admission reservation was already consumed.')
            self._started = True
        token = _current.set((self, _identity()))
        _active.append(self)
        try:
            yield
        finally:
            _active.remove(self)
            _current.reset(token)
            self.close()

    def run(self, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        with self.activate():
            return function(*args, **kwargs)


def freed_count() -> int:
    """Read before asking for admission, then pass to wait_for_admission."""
    with admission_freed:
        return _freed_count


def wait_for_admission(seen: int, timeout: float) -> None:
    """Return after timeout, or at once if admission was given up since ``seen``."""
    with admission_freed:
        admission_freed.wait_for(lambda: _freed_count != seen, timeout)


def reserve_heavy_work(label: str, *, excluding_unit: str | None = None) -> Reservation:
    """Claim now, before irreversible review approval or scheduling a worker."""
    try:
        return _reserve_heavy_work(label, excluding_unit=excluding_unit)
    except OSError as error:
        raise HeavyWorkUnavailable(f'Scanner admission is unavailable: {error}') from error


def _reserve_heavy_work(label: str, *, excluding_unit: str | None) -> Reservation:
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise HeavyWorkUnavailable('Shared Scanner admission file must be a regular file owned by this user.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            try:
                owner = json.loads(os.pread(fd, 8192, 0))
                detail = f"{owner['label']} (supervisor PID {owner['pid']}, started {owner['started_at']})"
            except (ValueError, KeyError, TypeError):
                detail = 'another Scanner workflow or its surviving native child'
            raise HeavyWorkBusy(f'Scanner is busy: {detail}. Wait for it to finish, then retry manually.') from error
        check_legacy_workers(excluding=excluding_unit)
        owner = json.dumps({'label': label, 'pid': os.getpid(),
                            'started_at': datetime.now(timezone.utc).isoformat(),
                            'unit': excluding_unit, 'service': _service}).encode()
        os.ftruncate(fd, 0)
        os.pwrite(fd, owner, 0)
        return Reservation(fd)
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def heavy_work(label: str, *, excluding_unit: str | None = None) -> Iterator[None]:
    """Own a whole synchronous workflow; nested stages reuse its admission."""
    inherited = _current.get()
    if inherited is not None and inherited[1] == _identity():
        yield
        return
    reservation = reserve_heavy_work(label, excluding_unit=excluding_unit)
    with reservation.activate():
        yield


def guarded(label: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Admit a standalone pipeline, or reuse its enclosing job's admission."""
    def decorate(function: Callable[P, T]) -> Callable[P, T]:
        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            with heavy_work(label):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def native_kwargs() -> dict[str, tuple[int, ...]]:
    """Pass these kwargs to every native child inside a heavy workflow."""
    lease = _current.get()
    if lease is None:
        return {}
    if lease[1] != _identity():
        raise HeavyWorkBusy('Native work needs its own workflow admission, not an inherited task context.')
    if lease[0].refuses_tools:
        raise HeavyWorkBusy('Scanner is stopping; no further step was started.')
    return {'pass_fds': (lease[0]._fd,)}


def refuse_new_tools() -> None:
    """Make each running workflow end at its next native stage instead of starting it.

    The stop signal ends the current tool, which a workflow may answer by trying a
    slower one. Only sets flags, so a signal handler can call it.
    """
    for reservation in list(_active):
        reservation.refuses_tools = True


class NextTurn:
    """A second lock naming whose front job goes next when several backends wait.

    A courtesy between waiting lines only: never needed to be admitted, and never
    inherited by native tools.
    """
    def __init__(self) -> None:
        self._fd: int | None = None
        # Two threads claiming at once would mistake each other for another backend.
        self._mutex = threading.Lock()

    def claim(self) -> bool:
        """False while another backend's front job holds it."""
        with self._mutex:
            return self._fd is not None or self._claim()

    def _claim(self) -> bool:
        path = lock_path()
        try:
            fd = os.open(path.with_name(path.name + '.next'),
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            return not isinstance(error, BlockingIOError)
        self._fd = fd
        return True

    def release(self) -> None:
        with self._mutex:
            if self._fd is not None:
                # Unlock, not just close: a process being started right now holds a copy.
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
                self._fd = None


def end_running_tools() -> list[int]:
    """End the native tools of this process's own workflows; return their PIDs."""
    return _end_tools(os.getpid())


def end_abandoned_tools(service: str) -> list[int]:
    """End tools that a killed run of this same service left behind; return their PIDs.

    Their job is already lost, and until they exit nothing else can start. Tools of
    any other launcher, or of a supervisor that may still be alive, are left alone.
    """
    global _service
    _service = service
    try:
        with lock_path().open('rb') as record:
            owner = json.loads(record.read(8192))
        supervisor = owner['pid'] if owner.get('service') == service else None
    except (OSError, ValueError, AttributeError, KeyError):
        return []
    # A live process with that number, even an unrelated one, leaves room for doubt.
    if type(supervisor) is not int or supervisor < 1 or Path(f'/proc/{supervisor}').exists():
        return []
    ended = _end_tools(supervisor)
    if ended:
        # The server's own logger, so this reaches the service log.
        logging.getLogger('uvicorn.error').warning(
            'Ended %d reconstruction tool(s) left running by a stopped backend.', len(ended))
    return ended


def _end_tools(supervisor: int, grace_seconds: float = 3.0) -> list[int]:
    signalled: dict[int, int] = {}
    for number in (signal.SIGTERM, signal.SIGKILL):
        deadline = monotonic() + grace_seconds
        while tools := _tools_of(supervisor):
            if monotonic() >= deadline:
                break
            for pid in tools:
                if signalled.get(pid) != number:
                    _signal_tool(pid, supervisor, number)
                    signalled[pid] = number
            sleep(0.02)
        else:
            break
    return list(signalled)


def _tools_of(supervisor: int) -> list[int]:
    """Other processes holding the admission that ``supervisor`` took."""
    try:
        info = lock_path().stat()
        processes = [int(name) for name in os.listdir('/proc') if name.isdigit()]
    except OSError:
        return []
    return [pid for pid in processes
            if pid not in (supervisor, os.getpid()) and _holds_admission(pid, supervisor, info)]


def _holds_admission(pid: int, supervisor: int, info: os.stat_result) -> bool:
    """Ask the kernel whether a process shares the lock that ``supervisor`` took.

    A flock belongs to one opened file, and /proc shows who took it. Another process
    can only have that same opened file by inheriting it, so this identifies a tool
    the supervisor started, whatever it is called.
    """
    try:
        for fd in os.listdir(f'/proc/{pid}/fd'):
            # Compare the name first: following every descriptor could hang on a dead mount.
            if os.path.basename(os.readlink(f'/proc/{pid}/fd/{fd}')) != lock_path().name:
                continue
            opened = os.stat(f'/proc/{pid}/fd/{fd}')
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                continue
            details = Path(f'/proc/{pid}/fdinfo/{fd}').read_text()
            if re.search(rf'^lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s+{supervisor}\s', details, re.MULTILINE):
                return True
    except OSError:
        pass
    return False


def _signal_tool(pid: int, supervisor: int, number: int) -> None:
    try:
        process = os.pidfd_open(pid)
    except OSError:
        return
    try:
        # Checked again through a handle that cannot move on to a reused PID.
        if _holds_admission(pid, supervisor, lock_path().stat()):
            signal.pidfd_send_signal(process, number)
    except OSError:
        pass
    finally:
        os.close(process)
