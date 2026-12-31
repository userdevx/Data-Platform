"""Permanent removal of authorized saved memories."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from engine.data_engine.facade import DataEngineFacade
from engine.intelligence.history_clearing import RANGES
from engine.models import DataRecord
from engine.validation import validate_record


MEMORY_TYPES = frozenset({
    "semantic_memory",
    "episodic_memory",
    "procedural_memory",
})


# Memories saved before they were linked to accounts have one of these owners.
NO_ACCOUNT = frozenset({None, "local_user"})


class MemorySelectionChanged(RuntimeError):
    pass


def is_memory(record):

    return (
        isinstance(record, dict)
        and record.get("source") == "intelligence"
        and record.get("category") == "memory"
        and record.get("data_type") in MEMORY_TYPES
    )


def memory_id(record):

    value = record.get("record_id")

    if not isinstance(value, str):
        return None

    try:
        return str(UUID(value))
    except ValueError:
        return None


def memory_owner(record):

    metadata = record.get("metadata")

    if not isinstance(metadata, dict):
        return None

    owner = metadata.get("user_id")

    if not isinstance(owner, str) or not owner.strip():
        return None

    return owner


def memory_date(record):

    metadata = record.get("metadata")

    if not isinstance(metadata, dict):
        return None

    value = metadata.get("created_at")

    if not isinstance(value, str):
        return None

    try:

        moment = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if moment.utcoffset() is None:
            return None

        return moment

    except (ValueError, OverflowError):

        return None


def fingerprint(value):

    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")

    return hashlib.sha256(encoded).hexdigest()


def read_snapshot(path: Path, required=True):

    if path.is_symlink():
        raise RuntimeError("Unexpected symbolic link")

    if not path.exists():

        if required:
            raise RuntimeError("Storage snapshot missing")

        return None

    data = json.loads(
        path.read_text(encoding="utf-8")
    )

    if not isinstance(data, list):
        raise RuntimeError("Invalid record storage")

    if any(
        not isinstance(record, dict)
        for record in data
    ):
        raise RuntimeError("Invalid stored record")

    return data


def stage_snapshot(path, records):

    fd, temporary = tempfile.mkstemp(
        prefix=".memory-clear-",
        dir=path.parent,
    )

    try:

        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as handle:

            if path.exists():

                os.fchmod(
                    handle.fileno(),
                    path.stat().st_mode & 0o777,
                )

            json.dump(
                records,
                handle,
                indent=2,
                allow_nan=False,
            )

            handle.flush()
            os.fsync(handle.fileno())

        return Path(temporary)

    except Exception:

        Path(temporary).unlink(missing_ok=True)

        raise


def replace_snapshot(temporary, target):

    os.replace(temporary, target)

    directory = os.open(
        target.parent,
        os.O_RDONLY | os.O_DIRECTORY,
    )

    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class SavedMemoryClearingService:

    def __init__(self, *, root, backend_path=None):

        self._facade = DataEngineFacade(
            root=Path(root)
        ).connect()

        self._backend = self._facade._backend

        self._primary = Path(
            self._backend.data_file
        )

        self._backup = Path(
            self._backend.backup_file
        )

        self._index = (
            self._facade.index_dir
            / "memory_index.json"
        )

        if backend_path is not None:

            if (
                self._primary.resolve()
                != Path(backend_path).resolve()
            ):
                raise RuntimeError(
                    "Memory and account storage paths differ"
                )

    def _snapshots(self):

        return (
            read_snapshot(self._primary),
            read_snapshot(
                self._backup,
                required=False,
            ),
        )

    @staticmethod
    def _select(
        primary,
        backup,
        user_id,
        since,
        until,
        include_unlinked=False,
    ):

        groups = {}

        for record in [
            *primary,
            *(backup or []),
        ]:

            identifier = memory_id(record)

            if identifier:

                groups.setdefault(
                    identifier,
                    [],
                ).append(record)

        selected = {}
        undated_kept = 0

        for identifier, records in groups.items():

            if not all(
                is_memory(record)
                for record in records
            ):
                continue

            # All copies must have matching ownership.
            owners = {
                memory_owner(record)
                for record in records
            }

            unlinked = include_unlinked and owners <= NO_ACCOUNT

            if owners != {user_id} and not unlinked:
                continue

            dates = [
                memory_date(record)
                for record in records
            ]

            if (
                since is not None
                and any(date is None for date in dates)
            ):

                undated_kept += 1
                continue

            if any(
                date is not None
                and (
                    date > until
                    or (
                        since is not None
                        and date < since
                    )
                )
                for date in dates
            ):
                continue

            selected[identifier] = sorted({
                fingerprint(record)
                for record in records
            })

        return selected, undated_kept

    @staticmethod
    def _token(
        selected,
        user_id,
        since,
        until,
    ):

        return fingerprint({
            "records": selected,
            "user_id": user_id,
            "since": (
                since.isoformat()
                if since
                else None
            ),
            "until": until.isoformat(),
        })

    def preview(self, user_id, range_name):

        until = datetime.now(timezone.utc)

        length = RANGES[range_name]

        since = (
            until - length
            if length is not None
            else None
        )

        with self._backend._exclusive_lock():

            primary, backup = self._snapshots()

            selected, _ = self._select(
                primary,
                backup,
                user_id,
                since,
                until,
            )

            with_unlinked, undated = self._select(
                primary,
                backup,
                user_id,
                since,
                until,
                include_unlinked=True,
            )

        return {
            "linked": len(selected),
            "unlinked": len(with_unlinked) - len(selected),
            "undated_kept": undated,
            "can_clear_unlinked": False,
            "since": (
                since.isoformat()
                if since
                else None
            ),
            "until": until.isoformat(),
            "token": self._token(
                selected,
                user_id,
                since,
                until,
            ),
            "token_with_unlinked": self._token(
                with_unlinked,
                user_id,
                since,
                until,
            ),
        }

    def clear(
        self,
        *,
        user_id,
        since,
        until,
        expected,
        token,
        include_unlinked=False,
    ):

        now = datetime.now(timezone.utc)

        if (
            expected < 1
            or until > now
            or now - until > timedelta(minutes=15)
            or (
                since is not None
                and until - since not in RANGES.values()
            )
        ):
            raise MemorySelectionChanged(
                "Invalid or expired preview"
            )

        staged = []

        with self._backend._exclusive_lock():

            primary, backup = self._snapshots()

            selected, _ = self._select(
                primary,
                backup,
                user_id,
                since,
                until,
                include_unlinked=include_unlinked,
            )

            actual_token = self._token(
                selected,
                user_id,
                since,
                until,
            )

            if (
                len(selected) != expected
                or actual_token != token
            ):
                raise MemorySelectionChanged(
                    "Saved memories changed"
                )

            identifiers = set(selected)

            def keep(records):

                return [
                    record
                    for record in records
                    if memory_id(record) not in identifiers
                ]

            primary_kept = keep(primary)

            backup_kept = (
                keep(backup)
                if backup is not None
                else None
            )

            highest_id = max(
                (
                    record["id"]
                    for record in [
                        *primary,
                        *(backup or []),
                    ]
                    if type(record.get("id")) is int
                ),
                default=0,
            )

            audit = DataRecord.create(
                id=highest_id + 1,
                source=user_id,
                category="data_management",
                data_type="saved_memories_cleared",
                value={
                    "user_id": user_id,
                    "removed": len(identifiers),
                    "included_unlinked": include_unlinked,
                    "since": (
                        since.isoformat()
                        if since
                        else None
                    ),
                    "until": until.isoformat(),
                },
                unit="record",
            ).to_dict()

            validate_record(audit)

            primary_kept.append(audit)

            if backup_kept is not None:
                backup_kept.append(audit)

            try:

                # Stage both snapshots before replacing either.
                if backup_kept is not None:

                    temporary = stage_snapshot(
                        self._backup,
                        backup_kept,
                    )

                    staged.append(
                        (temporary, self._backup)
                    )

                temporary = stage_snapshot(
                    self._primary,
                    primary_kept,
                )

                staged.append(
                    (temporary, self._primary)
                )

                # Sanitize the recovery snapshot first.
                for temporary, target in staged:

                    replace_snapshot(
                        temporary,
                        target,
                    )

            finally:

                for temporary, _ in staged:

                    temporary.unlink(
                        missing_ok=True
                    )

        # Reuse the existing synchronized index rebuilding
        # operation, rather than introducing another index.
        self._facade.rebuild_index("memory")

        with self._backend._exclusive_lock():

            primary, backup = self._snapshots()

            for record in [
                *primary,
                *(backup or []),
            ]:

                if memory_id(record) in identifiers:

                    raise RuntimeError(
                        "Saved memory remains in storage"
                    )

            index = json.loads(
                self._index.read_text(
                    encoding="utf-8"
                )
            )

            records = index["records"]

            if not isinstance(records, list):

                raise RuntimeError(
                    "Invalid memory index"
                )

            for record in records:

                if memory_id(record) in identifiers:

                    raise RuntimeError(
                        "Saved memory remains in index"
                    )

        return len(identifiers)
