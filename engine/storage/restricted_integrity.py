"""Integrity-protected restricted Data Engine storage.

The Data Engine remains authoritative for application records.
The existing keyring retains only trusted integrity metadata.

A mismatch between the snapshot and its checkpoint fails closed.
No automatic checkpoint reconstruction or rollback is permitted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re

from pathlib import Path

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted import (
    RestrictedJsonStorageBackend,
    RestrictedStorageError,
)

from engine.storage.restricted_keys import (
    RestrictedKeyManager,
    ACCOUNT_PATTERN,
    ACCOUNT,
    SERVICE,
)


INTEGRITY_KEY = "restricted_snapshot_integrity_v1"

DIGEST_PATTERN = re.compile(
    r"[0-9a-f]{64}",
    re.ASCII,
)


class RestrictedIntegrityError(RestrictedStorageError):
    """Restricted snapshot integrity cannot be established."""


class RestrictedSnapshotCheckpoint:
    """Trusted snapshot metadata stored in the existing keyring."""

    VERSION = 1

    def __init__(
        self,
        directory: str | Path,
        account: str = ACCOUNT,
    ):
        if (
            type(account) is not str
            or ACCOUNT_PATTERN.fullmatch(account) is None
        ):
            raise RestrictedIntegrityError(
                "Invalid integrity account"
            )

        directory = Path(directory)

        if not directory.is_absolute():
            raise RestrictedIntegrityError(
                "Integrity storage requires an absolute path"
            )

        self.directory = directory.resolve()
        self.account = account

        self._store = KeyringCredentialStore(
            service=SERVICE,
            keys=frozenset({INTEGRITY_KEY}),
        )

    @staticmethod
    def digest(records) -> str:
        try:
            encoded = json.dumps(
                records,
                sort_keys=True,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("ascii")

        except (
            TypeError,
            ValueError,
            RecursionError,
        ):
            raise RestrictedIntegrityError(
                "Invalid integrity snapshot"
            ) from None

        return hashlib.sha256(encoded).hexdigest()

    def _read(self):
        try:
            raw = self._store.get(
                account=self.account,
                key=INTEGRITY_KEY,
            )

        except CredentialNotFoundError:
            raise

        except Exception:
            raise RestrictedIntegrityError(
                "Integrity checkpoint unavailable"
            ) from None

        try:
            if type(raw) is not str or len(raw) > 8192:
                raise ValueError("Invalid checkpoint encoding")

            value = json.loads(raw)

            if type(value) is not dict:
                raise ValueError("Invalid checkpoint")

            if set(value) != {
                "version",
                "directory",
                "generation",
                "record_count",
                "digest",
            }:
                raise ValueError("Invalid checkpoint fields")

            if (
                type(value["version"]) is not int
                or value["version"] != self.VERSION
                or value["directory"] != str(self.directory)
                or type(value["generation"]) is not int
                or value["generation"] < 0
                or type(value["record_count"]) is not int
                or value["record_count"] < 0
                or type(value["digest"]) is not str
                or DIGEST_PATTERN.fullmatch(
                    value["digest"]
                ) is None
            ):
                raise ValueError("Invalid checkpoint values")

            return value

        except (
            TypeError,
            ValueError,
            RecursionError,
        ):
            raise RestrictedIntegrityError(
                "Invalid integrity checkpoint"
            ) from None

    def load(self):
        try:
            return self._read()

        except CredentialNotFoundError:
            raise RestrictedIntegrityError(
                "Integrity checkpoint missing"
            ) from None

    def require_absent(self):
        try:
            self._read()

        except CredentialNotFoundError:
            return

        raise RestrictedIntegrityError(
            "Integrity checkpoint already exists"
        )

    def _persist(self, records, generation):
        value = {
            "version": self.VERSION,
            "directory": str(self.directory),
            "generation": generation,
            "record_count": len(records),
            "digest": self.digest(records),
        }

        try:
            self._store.set(
                account=self.account,
                key=INTEGRITY_KEY,
                secret=json.dumps(
                    value,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )

        except Exception:
            raise RestrictedIntegrityError(
                "Integrity checkpoint persistence failed"
            ) from None

        if self.load() != value:
            raise RestrictedIntegrityError(
                "Integrity checkpoint readback failed"
            )

        return value

    def initialize_empty(self, records):
        if records != []:
            raise RestrictedIntegrityError(
                "Cannot initialize integrity for existing records"
            )

        self.require_absent()

        return self._persist(
            records,
            generation=0,
        )

    def verify(self, records):
        checkpoint = self.load()

        if (
            checkpoint["record_count"] != len(records)
            or not hmac.compare_digest(
                checkpoint["digest"],
                self.digest(records),
            )
        ):
            raise RestrictedIntegrityError(
                "Restricted snapshot integrity mismatch"
            )

        return checkpoint

    def advance(self, original, updated):
        checkpoint = self.verify(original)

        if (
            len(updated) <= len(original)
            or updated[:len(original)] != original
        ):
            raise RestrictedIntegrityError(
                "Invalid integrity snapshot transition"
            )

        return self._persist(
            updated,
            generation=checkpoint["generation"] + 1,
        )


class IntegrityProtectedRestrictedBackend(
    RestrictedJsonStorageBackend
):
    """Existing restricted storage with mandatory snapshot verification."""

    def __init__(
        self,
        directory: str | Path,
        *,
        account: str = ACCOUNT,
    ):
        self._checkpoint = RestrictedSnapshotCheckpoint(
            directory,
            account,
        )

        super().__init__(directory)

    @classmethod
    def provision(
        cls,
        directory: str | Path,
        *,
        account: str = ACCOUNT,
    ):
        """Explicitly create a new protected, empty store."""

        checkpoint = RestrictedSnapshotCheckpoint(
            directory,
            account,
        )

        manager = RestrictedKeyManager(account)

        # Reuse the existing account-scoped provisioning lock.
        with manager._provisioning_lock():
            checkpoint.require_absent()

            backend = RestrictedJsonStorageBackend.provision(
                directory
            )

            with backend._exclusive_lock():
                records = backend._load_records_unlocked()

                checkpoint.initialize_empty(records)

            return cls(
                directory,
                account=account,
            )

    def _load_records_unlocked(self):
        records = super()._load_records_unlocked()

        self._checkpoint.verify(records)

        return records

    def _save_records_unlocked(self, records):
        self._validate_records(records)

        original = self._load_records_unlocked()

        # Persist the new trusted checkpoint first.
        #
        # A failure before the data file is replaced leaves
        # an integrity mismatch and blocks subsequent access.
        # Recovery must be explicit, never automatic rollback.
        self._checkpoint.advance(
            original,
            records,
        )

        super()._save_records_unlocked(records)

        persisted = super()._load_records_unlocked()

        self._checkpoint.verify(persisted)
