"""Partial ZIP uploads that survive a dropped connection or a backend restart.

Each open upload is two files: ``<id>.part`` holds the bytes received so far,
so its size is the offset to continue from, and ``<id>.json`` holds what the
client declared. Nothing else needs to be remembered across a restart. Like the
job store, this expects one server process.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import errno
import json
from pathlib import Path
import shutil
from time import monotonic, time
import uuid

from starlette.requests import ClientDisconnect

from app.storage import _run_blocking_cancellation_safe, _write_chunk


MAX_UPLOAD_BYTES = 16 * 1024**3
MAX_OPEN_UPLOADS = 8
# Left free so job records and logs can still be written.
FREE_SPACE_MARGIN_BYTES = 1024**3
EXPIRY_SECONDS = 24 * 60 * 60
CLEANUP_SECONDS = 60 * 60
# A new upload may take the place of one that has been silent this long. The
# page reconnects within seconds, so by then nobody is likely to come back.
REPLACEABLE_SECONDS = 10 * 60
REPLACEABLE_EMPTY_SECONDS = 60
IDLE_SECONDS = 120.0
WRITE_BYTES = 1024 * 1024
READ_AHEAD_BYTES = 8 * 1024 * 1024


class ResumableUploadError(Exception):
    """A refused upload request and the HTTP status that describes it."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class PartialUpload:
    path: Path
    size: int
    options: dict[str, object]

    @property
    def offset(self) -> int:
        return self.path.stat().st_size


class ResumableUploads:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._writers: dict[str, asyncio.Task[int]] = {}
        self._last_active: dict[str, float] = {}

    def begin(self, size: int, options: dict[str, object]) -> str:
        """Open an upload of exactly ``size`` bytes and return its new id."""
        if size > MAX_UPLOAD_BYTES:
            raise ResumableUploadError(413, "That scan is too large to upload.")
        self.directory.mkdir(parents=True, exist_ok=True)
        self._make_room(size)
        upload_id = str(uuid.uuid4())
        try:
            self._part(upload_id).touch(exist_ok=False)
            self._declaration(upload_id).write_text(
                json.dumps({"size": size, "options": options}), encoding="utf-8"
            )
        except OSError as error:
            self.discard(upload_id)
            raise _storage_error(error) from error
        self._last_active[upload_id] = monotonic()
        return upload_id

    def get(self, upload_id: str) -> PartialUpload:
        try:
            declared = json.loads(self._declaration(upload_id).read_text(encoding="utf-8"))
            upload = PartialUpload(self._part(upload_id), declared["size"], declared["options"])
            upload.path.stat()  # The bytes must be there too.
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ResumableUploadError(404, "Unknown upload.") from error
        return upload

    async def resume(self, upload_id: str) -> int:
        """Stop a connection that is still writing and return the offset to send from.

        After a silent network stall the old connection looks alive to the
        server, so the client that comes back has to be able to replace it.
        """
        upload = self.get(upload_id)
        await self._stop_writer(upload_id)
        self._last_active[upload_id] = monotonic()
        offset = upload.offset
        if offset < upload.size:
            self._require_space(upload.size - offset)
        return offset

    async def append(
        self,
        upload_id: str,
        offset: int,
        stream: AsyncIterator[bytes],
        *,
        content_length: int | None = None,
    ) -> int:
        """Append one request body and return the new offset.

        Bytes received before a disconnect are kept. Only one connection may
        write at a time, and it must start exactly where the file ends.
        """
        upload = self.get(upload_id)
        if upload_id in self._writers:
            raise ResumableUploadError(409, "This upload is already being sent.")
        if upload.offset != offset:
            raise ResumableUploadError(409, f"This upload continues from byte {upload.offset}.")
        if content_length is not None and offset + content_length > upload.size:
            raise ResumableUploadError(413, "The upload is larger than its declared size.")
        writer = asyncio.create_task(_receive(upload, offset, stream))
        self._writers[upload_id] = writer
        try:
            return await writer
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ResumableUploadError(409, "This upload continued on another connection.") from None
        except OSError as error:
            raise _storage_error(error) from error
        finally:
            if self._writers.get(upload_id) is writer:
                del self._writers[upload_id]
                self._last_active[upload_id] = monotonic()

    def completed(self, upload_id: str) -> PartialUpload:
        """Return an upload whose every declared byte is stored."""
        upload = self.get(upload_id)
        if upload_id in self._writers or upload.offset != upload.size:
            raise ResumableUploadError(409, "This upload is not complete yet.")
        self._last_active[upload_id] = monotonic()
        return upload

    async def cancel(self, upload_id: str) -> None:
        self.get(upload_id)
        await self._stop_writer(upload_id)
        self.discard(upload_id)

    def discard(self, upload_id: str) -> None:
        self._part(upload_id).unlink(missing_ok=True)
        self._declaration(upload_id).unlink(missing_ok=True)
        self._last_active.pop(upload_id, None)

    async def keep_clean(self) -> None:
        """Remove abandoned uploads for as long as the server runs."""
        while True:
            await asyncio.sleep(CLEANUP_SECONDS)
            try:
                self.remove_abandoned()
            except OSError:
                pass  # An unreadable disk now may be readable next time.

    def remove_abandoned(self) -> list[str]:
        """Delete expired and half-created uploads; return the ids still open."""
        kept = []
        for upload_id in {path.stem for path in self.directory.glob("*.*")}:
            try:
                expired = self._silent_seconds(self.get(upload_id), upload_id) > EXPIRY_SECONDS
            except (ResumableUploadError, OSError):
                expired = upload_id not in self._writers
            if expired:
                self.discard(upload_id)
            else:
                kept.append(upload_id)
        return kept

    def _silent_seconds(self, upload: PartialUpload, upload_id: str) -> float:
        """How long ago the client was last heard from; zero while it is sending.

        The computer's clock can be corrected by hours at any time, so it is
        only asked about files left by an earlier run of the server.
        """
        if upload_id in self._writers:
            return 0.0
        if upload_id not in self._last_active:
            age = max(0.0, time() - upload.path.stat().st_mtime)
            self._last_active[upload_id] = monotonic() - age
        return monotonic() - self._last_active[upload_id]

    def _make_room(self, size: int) -> None:
        """Admit one more upload, replacing the longest-silent ones if that is enough.

        Uploads that are receiving data, or were moments ago, are never touched:
        the new one is refused instead.
        """
        uploads = {upload_id: self.get(upload_id) for upload_id in self.remove_abandoned()}
        silent = {upload_id: self._silent_seconds(upload, upload_id) for upload_id, upload in uploads.items()}
        candidates = [
            upload_id for upload_id in sorted(silent, key=silent.get, reverse=True)
            if silent[upload_id] > (REPLACEABLE_SECONDS if uploads[upload_id].offset else REPLACEABLE_EMPTY_SECONDS)
        ]
        replaced: list[str] = []
        needed = size
        while True:
            # Space the others were promised is not free, though they have yet to fill it.
            promised = sum(upload.size - upload.offset for upload in uploads.values())
            try:
                if len(uploads) >= MAX_OPEN_UPLOADS:
                    raise ResumableUploadError(429, "Too many scans are being sent at once. Try again when one has finished.")
                self._require_space(promised + needed)
                break
            except ResumableUploadError:
                if not candidates:
                    raise
            replaced.append(candidates.pop(0))
            needed -= uploads.pop(replaced[-1]).offset
        for upload_id in replaced:
            self.discard(upload_id)

    async def _stop_writer(self, upload_id: str) -> None:
        writer = self._writers.get(upload_id)
        if writer is None:
            return
        writer.cancel()
        await asyncio.wait([writer])
        if self._writers.get(upload_id) is writer:
            del self._writers[upload_id]

    def _require_space(self, needed: int) -> None:
        if shutil.disk_usage(self.directory).free < needed + FREE_SPACE_MARGIN_BYTES:
            raise ResumableUploadError(507, "The computer does not have enough free disk space for this scan.")

    def _part(self, upload_id: str) -> Path:
        return self.directory / f"{upload_id}.part"

    def _declaration(self, upload_id: str) -> Path:
        return self.directory / f"{upload_id}.json"


async def _receive(upload: PartialUpload, offset: int, stream: AsyncIterator[bytes]) -> int:
    """Append ``stream`` in order, reading ahead while one write is under way.

    Waiting for each write before reading again would let a busy machine slow
    the network down. After a failed write nothing later is written, so the
    file is always an exact beginning of the ZIP.
    """
    buffer = bytearray()
    writing: asyncio.Task[None] | None = None
    with upload.path.open("ab", buffering=0) as file:
        try:
            while True:
                async with asyncio.timeout(IDLE_SECONDS):
                    chunk = await anext(stream, None)
                if chunk is None:
                    break
                if offset + len(chunk) > upload.size:
                    raise ResumableUploadError(413, "The upload is larger than its declared size.")
                buffer += chunk
                offset += len(chunk)
                if len(buffer) >= WRITE_BYTES and (
                    writing is None or writing.done() or len(buffer) >= READ_AHEAD_BYTES
                ):
                    if writing is not None:
                        await writing
                    writing = asyncio.create_task(
                        _run_blocking_cancellation_safe(_write_chunk, file, buffer)
                    )
                    buffer = bytearray()
        except (ClientDisconnect, TimeoutError):
            pass  # The client resumes from whatever was stored.
        finally:
            if writing is not None:
                await writing
            if buffer:
                await _run_blocking_cancellation_safe(_write_chunk, file, buffer)
    return offset


def _storage_error(error: OSError) -> ResumableUploadError:
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return ResumableUploadError(507, "The computer ran out of disk space.")
    return ResumableUploadError(500, f"Unable to store the upload: {error}")
