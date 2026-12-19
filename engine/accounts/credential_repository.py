"""Native credential persistence within the Data Engine.

This repository stores encrypted password verifiers.
Account authorization and authentication decisions belong
to the Account Engine, not the persistence layer.
"""

from __future__ import annotations

import re
import hashlib
import json

from dataclasses import dataclass, field

from engine.accounts.password_hasher import PasswordHasher
from engine.models import DataRecord
from engine.storage.restricted import RestrictedJsonStorageBackend
from engine.storage.record_encryption import RecordEncryption
from engine.storage.restricted_keys import (
    RestrictedKeyError,
    RestrictedKeyManager,
)
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)
from engine.storage.versioned_keys import (
    VersionedRestrictedKeyManager,
)


CATEGORY = "account"
DATA_TYPE = "password_credential"
UNIT = "record"

USER_ID_PATTERN = re.compile(
    r"user_[0-9a-f]{32}",
    re.ASCII,
)


class CredentialRepositoryError(RuntimeError):
    """Credential persistence operation rejected."""


class CredentialAlreadyExistsError(CredentialRepositoryError):
    """A credential already exists for this account."""


class CredentialUnavailableError(CredentialRepositoryError):
    """Credential unavailable or invalid."""


class CredentialConflictError(CredentialRepositoryError):
    """Credential revision conflict."""


@dataclass(frozen=True)
class PasswordCredential:
    user_id: str
    revision: int
    verifier: str = field(repr=False)


@dataclass(frozen=True)
class _CredentialRevision:
    revision: int
    status: str
    verifier: str | None = field(repr=False)
    previous_digest: str | None = None


class CredentialRepository:
    """Persist encrypted native password credentials."""

    def __init__(
        self,
        backend: RestrictedJsonStorageBackend,
        encryption: RecordEncryption | None,
        *,
        key_manager: VersionedRestrictedKeyManager | None = None,
    ):
        if not isinstance(
            backend,
            RestrictedJsonStorageBackend,
        ):
            raise CredentialRepositoryError(
                "Restricted Data Engine storage required"
            )

        if key_manager is None:
            if not isinstance(encryption, RecordEncryption):
                raise CredentialRepositoryError(
                    "Authenticated encryption required"
                )
        else:
            if encryption is not None:
                raise CredentialRepositoryError(
                    "Conflicting encryption configuration"
                )

            if not isinstance(
                key_manager,
                VersionedRestrictedKeyManager,
            ):
                raise CredentialRepositoryError(
                    "Persistent versioned key manager required"
                )

            if not isinstance(
                backend,
                IntegrityProtectedRestrictedBackend,
            ):
                raise CredentialRepositoryError(
                    "Integrity-protected storage required"
                )

            if backend.account != key_manager.account:
                raise CredentialRepositoryError(
                    "Storage and encryption account mismatch"
                )

        self._backend = backend
        self._encryption = encryption
        self._key_manager = key_manager
        self._hasher = PasswordHasher()

    @classmethod
    def from_key_manager(
        cls,
        backend: RestrictedJsonStorageBackend,
        key_manager: RestrictedKeyManager,
    ):
        return cls(
            backend,
            key_manager.encryption(),
        )

    @classmethod
    def from_versioned_key_manager(
        cls,
        backend: IntegrityProtectedRestrictedBackend,
        key_manager: VersionedRestrictedKeyManager,
    ):
        return cls(
            backend,
            None,
            key_manager=key_manager,
        )

    def _transaction_encryption(self) -> RecordEncryption:
        """Resolve encryption while the storage transaction holds its lock."""

        if self._key_manager is None:
            return self._encryption

        try:
            return self._key_manager.encryption()
        except RestrictedKeyError:
            raise CredentialUnavailableError(
                "Credential encryption unavailable"
            ) from None

    @staticmethod
    def _validate_user_id(user_id):
        if (
            type(user_id) is not str
            or USER_ID_PATTERN.fullmatch(user_id) is None
        ):
            raise CredentialRepositoryError(
                "Invalid account identifier"
            )

    @classmethod
    def _context(cls, user_id):
        cls._validate_user_id(user_id)

        return {
            "source": user_id,
            "category": CATEGORY,
            "data_type": DATA_TYPE,
            "unit": UNIT,
        }

    @staticmethod
    def _matching_records(records, user_id):
        return [
            record
            for record in records
            if (
                record.get("source") == user_id
                and record.get("category") == CATEGORY
                and record.get("data_type") == DATA_TYPE
            )
        ]

    @staticmethod
    def _digest(record):
        encoded = json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")

        return hashlib.sha256(encoded).hexdigest()

    def _decode(self, record, user_id, encryption):
        context = self._context(user_id)

        try:
            if any(
                record.get(key) != value
                for key, value in context.items()
            ):
                raise ValueError("Invalid record context")

            value = encryption.decrypt(
                record["value"],
                context=context,
            )

            if type(value) is not dict:
                raise ValueError("Invalid credential payload")

            version = value.get("schema_version")

            if type(version) is not int:
                raise ValueError("Invalid schema version")

            if version == 1:
                if set(value) != {
                    "schema_version",
                    "revision",
                    "record_id",
                    "verifier",
                }:
                    raise ValueError("Invalid legacy credential")

                if (
                    type(value["revision"]) is not int
                    or value["revision"] != 1
                ):
                    raise ValueError("Invalid legacy revision")

                status = "active"
                previous_digest = None

            elif version == 2:
                if set(value) != {
                    "schema_version",
                    "revision",
                    "record_id",
                    "status",
                    "verifier",
                    "previous_digest",
                }:
                    raise ValueError("Invalid credential fields")

                status = value["status"]
                previous_digest = value["previous_digest"]

                if status not in ("active", "revoked"):
                    raise ValueError("Invalid credential status")

            else:
                raise ValueError("Unsupported credential schema")

            revision = value["revision"]

            if (
                type(revision) is not int
                or revision < 1
                or type(value["record_id"]) is not int
                or value["record_id"] != record["id"]
            ):
                raise ValueError("Invalid credential identity")

            if revision == 1:
                if previous_digest is not None:
                    raise ValueError("Unexpected predecessor")

                if status != "active":
                    raise ValueError("Invalid initial status")
            else:
                if (
                    type(previous_digest) is not str
                    or re.fullmatch(
                        r"[0-9a-f]{64}",
                        previous_digest,
                    ) is None
                ):
                    raise ValueError("Invalid predecessor digest")

            verifier = value["verifier"]

            if status == "active":
                if not self._hasher.is_valid_hash(verifier):
                    raise ValueError("Invalid verifier")
            elif verifier is not None:
                raise ValueError("Revoked credential has verifier")

            return _CredentialRevision(
                revision=revision,
                status=status,
                verifier=verifier,
                previous_digest=previous_digest,
            )

        except Exception:
            raise CredentialUnavailableError(
                "Credential unavailable or invalid"
            ) from None

    def _current(self, records, user_id, encryption):
        matches = self._matching_records(records, user_id)

        if not matches:
            raise CredentialUnavailableError(
                "Credential unavailable or invalid"
            )

        previous_record = None
        previous_revision = None

        for expected, record in enumerate(matches, start=1):
            current = self._decode(record, user_id, encryption)

            if current.revision != expected:
                raise CredentialUnavailableError(
                    "Invalid credential history"
                )

            if previous_record is not None:
                if (
                    record["id"] <= previous_record["id"]
                    or previous_revision.status != "active"
                    or current.previous_digest
                    != self._digest(previous_record)
                ):
                    raise CredentialUnavailableError(
                        "Invalid credential history"
                    )

            previous_record = record
            previous_revision = current

        return previous_record, previous_revision

    def _append(
        self,
        records,
        context,
        revision,
        status,
        verifier,
        previous_record=None,
        *,
        encryption: RecordEncryption,
    ):
        identifier = max(
            (record["id"] for record in records),
            default=0,
        ) + 1

        encrypted = encryption.encrypt(
            {
                "schema_version": 2,
                "revision": revision,
                "record_id": identifier,
                "status": status,
                "verifier": verifier,
                "previous_digest": (
                    self._digest(previous_record)
                    if previous_record is not None
                    else None
                ),
            },
            context=context,
        )

        record = DataRecord.create(
            id=identifier,
            value=encrypted,
            **context,
        ).to_dict()

        records.append(record)
        return revision

    @staticmethod
    def _validate_expected_revision(revision):
        if type(revision) is not int or revision < 1:
            raise CredentialRepositoryError(
                "Invalid expected credential revision"
            )

    def enroll(self, user_id: str, password: str) -> int:
        context = self._context(user_id)
        verifier = self._hasher.hash_password(password)

        def transaction(records):
            encryption = self._transaction_encryption()
            if self._matching_records(records, user_id):
                raise CredentialAlreadyExistsError(
                    "Credential already exists"
                )

            return self._append(
                records,
                context,
                encryption=encryption,
                revision=1,
                status="active",
                verifier=verifier,
            )

        return self._backend.transact_records(transaction)

    def get(self, user_id: str) -> PasswordCredential:
        self._validate_user_id(user_id)

        def transaction(records):
            encryption = self._transaction_encryption()
            _, current = self._current(records, user_id, encryption)

            if current.status != "active":
                raise CredentialUnavailableError(
                    "Credential unavailable or invalid"
                )

            return PasswordCredential(
                user_id=user_id,
                revision=current.revision,
                verifier=current.verifier,
            )

        return self._backend.transact_records(transaction)

    def replace(
        self,
        user_id: str,
        password: str,
        *,
        expected_revision: int,
    ) -> int:
        """Trusted replacement; authorization belongs to Account Engine."""

        context = self._context(user_id)
        self._validate_expected_revision(expected_revision)

        # Expensive hashing remains outside the transaction lock.
        verifier = self._hasher.hash_password(password)

        def transaction(records):
            encryption = self._transaction_encryption()
            previous, current = self._current(records, user_id, encryption)

            if current.status != "active":
                raise CredentialUnavailableError(
                    "Credential unavailable or invalid"
                )

            if current.revision != expected_revision:
                raise CredentialConflictError(
                    "Credential revision conflict"
                )

            return self._append(
                records,
                context,
                encryption=encryption,
                revision=current.revision + 1,
                status="active",
                verifier=verifier,
                previous_record=previous,
            )

        return self._backend.transact_records(transaction)

    def revoke(
        self,
        user_id: str,
        *,
        expected_revision: int,
    ) -> int:
        """Invalidate the active credential without deleting history."""

        context = self._context(user_id)
        self._validate_expected_revision(expected_revision)

        def transaction(records):
            encryption = self._transaction_encryption()
            previous, current = self._current(records, user_id, encryption)

            if current.status != "active":
                raise CredentialUnavailableError(
                    "Credential unavailable or invalid"
                )

            if current.revision != expected_revision:
                raise CredentialConflictError(
                    "Credential revision conflict"
                )

            return self._append(
                records,
                context,
                encryption=encryption,
                revision=current.revision + 1,
                status="revoked",
                verifier=None,
                previous_record=previous,
            )

        return self._backend.transact_records(transaction)
