"""Restricted Data Engine storage.

Reuse the existing JSON transaction implementation while
enforcing stricter persistence and recovery requirements.

Linux development implementation. Production activation
requires an independently verified process access boundary.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile

from contextlib import contextmanager
from pathlib import Path

import fcntl

from engine.storage.json_backend import LocalJsonStorageBackend
from engine.validation import validate_record


class RestrictedStorageError(RuntimeError):
    """Restricted storage cannot be accessed safely."""


class RestrictedJsonStorageBackend(LocalJsonStorageBackend):
    """Transaction-only storage for restricted Data Engine records."""

    def __init__(self, directory: str | Path):
        directory = Path(directory)

        if not directory.is_absolute():
            raise RestrictedStorageError(
                "Restricted storage requires an absolute path"
            )

        self.directory = directory
        self._check_directory()

        super().__init__(
            str(directory / "records.json")
        )

    def _check_directory(self):
        info = self.directory.lstat()

        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise RestrictedStorageError(
                "Unsafe restricted storage directory"
            )

    @staticmethod
    def _check_file_descriptor(fd):
        info = os.fstat(fd)

        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise RestrictedStorageError(
                "Unsafe restricted storage file"
            )

    @classmethod
    def provision(cls, directory: str | Path):
        """Explicitly create a new store; never replace an existing one."""

        directory = Path(directory)

        if not directory.is_absolute():
            raise RestrictedStorageError(
                "Restricted storage requires an absolute path"
            )

        directory.mkdir(mode=0o700, exist_ok=False)

        path = directory / "records.json"

        fd = os.open(
            path,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW,
            0o600,
        )

        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("[]")
            handle.flush()
            os.fsync(handle.fileno())

        cls._sync_directory(directory)
        cls._sync_directory(directory.parent)

        return cls(directory)

    @staticmethod
    def _sync_directory(directory):
        fd = os.open(
            directory,
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW,
        )

        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def _exclusive_lock(self):
        self._check_directory()

        with self._process_lock:
            fd = os.open(
                self.lock_file,
                os.O_RDWR
                | os.O_CREAT
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
                0o600,
            )

            try:
                self._check_file_descriptor(fd)
                fcntl.flock(fd, fcntl.LOCK_EX)

                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def initialize_storage(self):
        """Existing storage must be valid; never recreate it implicitly."""

        with self._exclusive_lock():
            self._load_records_unlocked()

    @staticmethod
    def _validate_records(records):
        if not isinstance(records, list):
            raise RestrictedStorageError(
                "Restricted records must be a list"
            )

        identifiers = set()

        for record in records:
            validate_record(record)

            identifier = record["id"]

            if (
                type(identifier) is not int
                or identifier <= 0
                or identifier in identifiers
            ):
                raise RestrictedStorageError(
                    "Invalid restricted record identifier"
                )

            identifiers.add(identifier)

    def _load_records_unlocked(self):
        try:
            fd = os.open(
                self.data_file,
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
            )

            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                self._check_file_descriptor(handle.fileno())
                records = json.load(handle)

            self._validate_records(records)

            return records

        except Exception as error:
            raise RestrictedStorageError(
                "Restricted storage unavailable or invalid"
            ) from error

    def _save_records_unlocked(self, records):
        self._validate_records(records)
        self._check_directory()

        fd, temporary = tempfile.mkstemp(
            prefix=".restricted-",
            suffix=".tmp",
            dir=self.directory,
        )

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                self._check_file_descriptor(handle.fileno())

                json.dump(
                    records,
                    handle,
                    allow_nan=False,
                    separators=(",", ":"),
                )

                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temporary, self.data_file)

            self._sync_directory(self.directory)

        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _deny(*args, **kwargs):
        raise RestrictedStorageError(
            "Restricted storage requires its transaction interface"
        )

    load_records = _deny
    save_records = _deny
    read_records = _deny
    write_records = _deny
    get_all_records = _deny
    get_record_by_id = _deny
    insert_record = _deny
    update_record = _deny
    delete_record = _deny
