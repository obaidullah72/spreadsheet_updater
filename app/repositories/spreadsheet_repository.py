"""In-memory source registry and transaction boundaries for spreadsheet operations."""

import fcntl
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from typing import BinaryIO, Literal

from app.core.exceptions import SpreadsheetError
from app.schemas.spreadsheet import Source, SourceType


@dataclass
class UpdateStatus:
    last_successful_update: datetime | None = None
    last_update_status: Literal["never_updated", "success", "failed", "unverified"] = "never_updated"


class SpreadsheetRepository:
    def __init__(self) -> None:
        self._active: Source | None = None
        self._statuses: dict[Source, UpdateStatus] = {}
        self._lock = RLock()
        self._google_locks = tuple(Lock() for _ in range(64))

    def register(self, source: Source) -> None:
        with self._lock:
            self._active = source

    def active(self) -> Source:
        with self._lock:
            if self._active is None:
                raise SpreadsheetError("No spreadsheet has been registered", 404)
            return self._active

    def status(self, source: Source) -> dict:
        with self._lock:
            status = self._statuses.get(source, UpdateStatus())
            return vars(status).copy()

    def record_update(self, source: Source, outcome: Literal["success", "failed", "unverified"]) -> None:
        with self._lock:
            status = self._statuses.setdefault(source, UpdateStatus())
            status.last_update_status = outcome
            if outcome == "success":
                status.last_successful_update = datetime.now(timezone.utc)

    @contextmanager
    def transaction(self, source: Source, *, write: bool = False) -> Iterator[None]:
        if source.source_type == SourceType.GOOGLE_SHEETS:
            with self._google_locks[hash(source.reference) % len(self._google_locks)]:
                yield
            return

        path = Path(source.reference)
        # The parent inode remains stable while individual spreadsheet files are replaced.
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            raise SpreadsheetError("Spreadsheet directory is inaccessible", 403) from None
        try:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            except OSError:
                raise SpreadsheetError("Could not lock spreadsheet directory", 503) from None
            yield
        finally:
            os.close(directory)


def file_snapshot(path: Path) -> os.stat_result:
    try:
        snapshot = path.lstat()
        if not stat.S_ISREG(snapshot.st_mode):
            raise SpreadsheetError("Spreadsheet path must resolve to a regular file", 403)
        return snapshot
    except OSError:
        raise SpreadsheetError("Spreadsheet file is inaccessible", 403) from None


def atomic_replace(
    path: Path,
    original: os.stat_result,
    write: Callable[[BinaryIO], object],
    verify: Callable[[Path], None],
) -> None:
    """Verify staged cells before replacing the source, then verify the original path."""
    if original.st_nlink != 1:
        raise SpreadsheetError("Updates to hard-linked spreadsheets are unsupported", 409)
    staged: Path | None = None
    committed = False
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".spreadsheet-", delete=False) as stream:
            staged = Path(stream.name)
            write(stream)
            stream.flush()
            os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
            os.fsync(stream.fileno())
        verify(staged)
        current = file_snapshot(path)
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
            original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns
        ):
            raise SpreadsheetError("Spreadsheet changed during the update", 409)
        os.replace(staged, path)
        committed = True
        verify(path)
    except (OSError, SpreadsheetError) as error:
        if committed:
            raise SpreadsheetError("Spreadsheet was replaced but verification failed", 500, uncertain=True) from None
        if isinstance(error, SpreadsheetError):
            raise
        raise SpreadsheetError("Could not save the spreadsheet", 500) from None
    finally:
        if staged is not None and not committed:
            staged.unlink(missing_ok=True)
