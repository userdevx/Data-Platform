import json
import os
import shutil
from contextlib import contextmanager
from threading import RLock

import fcntl

from engine.exceptions import (
    DuplicateRecordError,
    RecordNotFoundError,
)
from engine.storage.base import (
    StorageBackend,
)


_MISSING_RECORD_ID = object()


def _record_id(record):
    """
    Return a record's canonical top-level id.

    Historical Data Engine records may use older schemas
    without a top-level id. Those records remain readable
    and must not prevent newer canonical records from being
    inserted, queried, updated, or deleted.
    """

    if not isinstance(
        record,
        dict,
    ):
        return _MISSING_RECORD_ID

    return record.get(
        "id",
        _MISSING_RECORD_ID,
    )


class LocalJsonStorageBackend(
    StorageBackend
):
    def __init__(
        self,
        data_file,
    ):
        self.data_file = data_file
        self.temp_file = (
            f"{self.data_file}.tmp"
        )
        self.backup_file = (
            f"{self.data_file}.backup"
        )
        self.lock_file = (
            f"{self.data_file}.lock"
        )

        self._process_lock = RLock()

        directory = os.path.dirname(
            self.data_file
        )

        if directory:
            os.makedirs(
                directory,
                exist_ok=True,
            )

        self.initialize_storage()

    @contextmanager
    def _exclusive_lock(
        self,
    ):
        """
        Serialize storage operations inside this process
        and across Linux processes that use this backend.
        """

        with self._process_lock:
            with open(
                self.lock_file,
                "a+",
                encoding="utf-8",
            ) as lock_handle:
                fcntl.flock(
                    lock_handle.fileno(),
                    fcntl.LOCK_EX,
                )

                try:
                    yield
                finally:
                    fcntl.flock(
                        lock_handle.fileno(),
                        fcntl.LOCK_UN,
                    )


    def transact_records(self, operation):
        """
        Append validated canonical records in one atomic
        cross-process transaction.

        Existing records are immutable through this API.

        The callback must be trusted and free of external
        side effects. A raised exception prevents persistence.
        """
        from copy import deepcopy
        from engine.validation import validate_record

        if not callable(operation):
            raise TypeError("operation must be callable")

        with self._exclusive_lock():
            original = self._load_records_unlocked()

            if not isinstance(original, list):
                raise ValueError(
                    "Data Engine records must be a list"
                )

            working = deepcopy(original)
            result = operation(working)

            if not isinstance(working, list):
                raise TypeError(
                    "Transaction records must remain a list"
                )

            original_count = len(original)

            if (
                len(working) < original_count
                or working[:original_count] != original
            ):
                raise ValueError(
                    "Existing transaction records are immutable"
                )

            seen_ids = set()

            for existing in original:
                if not isinstance(existing, dict):
                    raise ValueError(
                        "Existing storage contains invalid records"
                    )

                record_id = existing.get("id")

                if type(record_id) is int:
                    if record_id in seen_ids:
                        raise ValueError(
                            "Duplicate existing record ID"
                        )

                    seen_ids.add(record_id)

            for record in working[original_count:]:
                if not isinstance(record, dict):
                    raise TypeError(
                        "New transaction record must be a mapping"
                    )

                record_id = record.get("id")

                if type(record_id) is not int:
                    raise ValueError(
                        "New record requires an integer ID"
                    )

                if record_id in seen_ids:
                    raise ValueError(
                        "Duplicate Data Engine record ID"
                    )

                validate_record(record)
                seen_ids.add(record_id)

            if len(working) > original_count:
                self._save_records_unlocked(working)

            return deepcopy(result)

    def initialize_storage(
        self,
    ):
        with self._exclusive_lock():
            if not os.path.exists(
                self.data_file
            ):
                self._save_records_unlocked(
                    []
                )

    def _load_records_unlocked(
        self,
    ):
        if not os.path.exists(
            self.data_file
        ):
            self._save_records_unlocked(
                []
            )

        try:
            with open(
                self.data_file,
                "r",
                encoding="utf-8",
            ) as file:
                content = (
                    file.read().strip()
                )

                if not content:
                    return []

                return json.loads(
                    content
                )

        except json.JSONDecodeError:
            if os.path.exists(
                self.backup_file
            ):
                shutil.copyfile(
                    self.backup_file,
                    self.data_file,
                )

                with open(
                    self.data_file,
                    "r",
                    encoding="utf-8",
                ) as file:
                    content = (
                        file.read().strip()
                    )

                    if not content:
                        return []

                    return json.loads(
                        content
                    )

            return []

    def load_records(
        self,
    ):
        with self._exclusive_lock():
            return self._load_records_unlocked()

    def _save_records_unlocked(
        self,
        records,
    ):
        with open(
            self.temp_file,
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                records,
                file,
                indent=2,
            )

            file.flush()

            os.fsync(
                file.fileno()
            )

        with open(
            self.temp_file,
            "r",
            encoding="utf-8",
        ) as file:
            json.load(
                file
            )

        if os.path.exists(
            self.data_file
        ):
            shutil.copyfile(
                self.data_file,
                self.backup_file,
            )

        os.replace(
            self.temp_file,
            self.data_file,
        )

    def save_records(
        self,
        records,
    ):
        with self._exclusive_lock():
            self._save_records_unlocked(
                records
            )

    # Required by StorageBackend abstraction
    def read_records(
        self,
        namespace=None,
        partition=None,
        version=None,
    ):
        return self.load_records()

    # Required by StorageBackend abstraction
    def write_records(
        self,
        namespace=None,
        partition=None,
        version=None,
        records=None,
    ):
        self.save_records(
            records or []
        )

    def append_record_atomic(self, build_record):
        """Build and append one record under a single storage lock."""
        from copy import deepcopy
        from engine.exceptions import DuplicateRecordError
        from engine.validation import validate_record

        with self._exclusive_lock():
            records = self._load_records_unlocked()

            if not isinstance(records, list):
                raise RuntimeError("Invalid storage snapshot")

            # The builder cannot modify the persisted snapshot directly.
            record = build_record(deepcopy(records))

            if not isinstance(record, dict):
                raise TypeError("Atomic builder must return a record")

            validate_record(record)

            record_id = record.get("id")

            if any(
                existing.get("id") == record_id
                for existing in records
                if isinstance(existing, dict)
            ):
                raise DuplicateRecordError(
                    f"Duplicate record id: {record_id}"
                )

            records.append(record)
            self._save_records_unlocked(records)

            return deepcopy(record)

    def delete_records_atomic(self, should_delete):
        """Delete every matching record in one locked write.

        Returns the number deleted. The backup file is refreshed too, so no
        copy of a deleted record remains in this storage.
        """
        with self._exclusive_lock():
            records = self._load_records_unlocked()

            if not isinstance(records, list):
                raise RuntimeError("Invalid storage snapshot")

            kept = [
                record
                for record in records
                if not should_delete(record)
            ]

            if len(kept) < len(records):
                self._save_records_unlocked(kept)
                shutil.copyfile(self.data_file, self.temp_file)
                os.replace(self.temp_file, self.backup_file)

            return len(records) - len(kept)

    def insert_record(
        self,
        record,
    ):
        if not isinstance(
            record,
            dict,
        ):
            raise TypeError(
                "record must be a dictionary"
            )

        new_record_id = _record_id(
            record
        )

        if (
            new_record_id
            is _MISSING_RECORD_ID
        ):
            raise ValueError(
                "record must contain a "
                "top-level 'id'"
            )

        with self._exclusive_lock():
            records = (
                self._load_records_unlocked()
            )

            for existing_record in records:
                existing_record_id = (
                    _record_id(
                        existing_record
                    )
                )

                if (
                    existing_record_id
                    is _MISSING_RECORD_ID
                ):
                    continue

                if (
                    existing_record_id
                    == new_record_id
                ):
                    raise DuplicateRecordError(
                        "Record with id "
                        f"{new_record_id} "
                        "already exists"
                    )

            records.append(
                record
            )

            self._save_records_unlocked(
                records
            )

        return record

    def get_all_records(
        self,
    ):
        return self.load_records()

    def get_record_by_id(
        self,
        record_id,
    ):
        with self._exclusive_lock():
            records = (
                self._load_records_unlocked()
            )

            for record in records:
                existing_record_id = (
                    _record_id(
                        record
                    )
                )

                if (
                    existing_record_id
                    is _MISSING_RECORD_ID
                ):
                    continue

                if (
                    existing_record_id
                    == record_id
                ):
                    return record

        raise RecordNotFoundError(
            f"Record with id "
            f"{record_id} not found"
        )

    def update_record(
        self,
        record_id,
        updated_data,
    ):
        with self._exclusive_lock():
            records = (
                self._load_records_unlocked()
            )

            for record in records:
                existing_record_id = (
                    _record_id(
                        record
                    )
                )

                if (
                    existing_record_id
                    is _MISSING_RECORD_ID
                ):
                    continue

                if (
                    existing_record_id
                    == record_id
                ):
                    record.update(
                        updated_data
                    )

                    self._save_records_unlocked(
                        records
                    )

                    return record

        raise RecordNotFoundError(
            f"Record with id "
            f"{record_id} not found"
        )

    def delete_record(
        self,
        record_id,
    ):
        with self._exclusive_lock():
            records = (
                self._load_records_unlocked()
            )

            new_records = []
            found = False

            for record in records:
                existing_record_id = (
                    _record_id(
                        record
                    )
                )

                if (
                    existing_record_id
                    is not _MISSING_RECORD_ID
                    and existing_record_id
                    == record_id
                ):
                    found = True
                    continue

                new_records.append(
                    record
                )

            if not found:
                raise RecordNotFoundError(
                    f"Record with id "
                    f"{record_id} not found"
                )

            self._save_records_unlocked(
                new_records
            )

        return {
            "message": (
                f"Record with id "
                f"{record_id} deleted"
            )
        }
