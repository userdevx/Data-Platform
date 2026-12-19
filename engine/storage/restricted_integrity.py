"""Integrity-protected restricted Data Engine storage.

The Data Engine remains authoritative for application records.
The existing keyring retains only trusted integrity metadata.

A mismatch between the snapshot and its checkpoint fails closed.
Recovery promotes only snapshots matching the trusted checkpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import os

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

    @property
    def account(self) -> str:
        return self._checkpoint.account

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

    @property
    def _pending_path(self):
        return self.directory / "records.pending.json"

    def _read_pending(self):
        """Read a pending snapshot without following links."""

        try:
            fd = os.open(
                self._pending_path,
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_NONBLOCK
                | os.O_CLOEXEC,
            )

            with os.fdopen(
                fd, "r", encoding="utf-8"
            ) as handle:
                self._check_file_descriptor(
                    handle.fileno()
                )
                records = json.load(handle)

            self._validate_records(records)

            return records

        except Exception:
            raise RestrictedIntegrityError(
                "Pending snapshot unavailable or invalid"
            ) from None

    def _pending_exists(self):
        try:
            self._pending_path.lstat()
            return True

        except FileNotFoundError:
            return False

    def _write_pending(self, records):
        """Persist candidate records before checkpoint advancement."""

        self._validate_records(records)
        self._check_directory()

        fd = os.open(
            self._pending_path,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | os.O_CLOEXEC,
            0o600,
        )

        with os.fdopen(
            fd, "w", encoding="utf-8"
        ) as handle:
            self._check_file_descriptor(
                handle.fileno()
            )

            json.dump(
                records,
                handle,
                allow_nan=False,
                separators=(",", ":"),
            )

            handle.flush()
            os.fsync(handle.fileno())

        self._sync_directory(self.directory)

        persisted = self._read_pending()

        if not hmac.compare_digest(
            self._checkpoint.digest(persisted),
            self._checkpoint.digest(records),
        ):
            raise RestrictedIntegrityError(
                "Pending snapshot readback failed"
            )

    def _discard_pending(self):
        self._pending_path.unlink(missing_ok=True)
        self._sync_directory(self.directory)

    def _promote_pending(self):
        """Promote only a snapshot matching the trusted checkpoint."""

        pending = self._read_pending()

        self._checkpoint.verify(pending)

        os.replace(
            self._pending_path,
            self.data_file,
        )

        self._sync_directory(self.directory)

        persisted = super()._load_records_unlocked()

        self._checkpoint.verify(persisted)

        return persisted

    def _load_records_unlocked(self):
        """Recover under the inherited exclusive transaction lock."""

        # Missing or unavailable checkpoint must never trigger
        # reconstruction from either filesystem snapshot.
        trusted = self._checkpoint.load()

        try:
            current = super()._load_records_unlocked()

        except RestrictedStorageError:
            current = None

        if current is not None:
            if (
                trusted["record_count"] == len(current)
                and hmac.compare_digest(
                    trusted["digest"],
                    self._checkpoint.digest(current),
                )
            ):
                # Current records remain authoritative.
                # An uncommitted candidate cannot supersede them.
                if self._pending_exists():
                    self._discard_pending()

                return current

        # The committed file does not match. Recovery is permitted
        # only if the pending file matches the trusted checkpoint.
        if not self._pending_exists():
            raise RestrictedIntegrityError(
                "No snapshot matches the integrity checkpoint"
            )

        return self._promote_pending()

    def _save_records_unlocked(self, records):
        self._validate_records(records)

        original = self._load_records_unlocked()

        self._write_pending(records)

        # The candidate is durable before the trusted checkpoint
        # changes. Once advanced, the older snapshot is rejected.
        self._checkpoint.advance(
            original,
            records,
        )

        self._promote_pending()
