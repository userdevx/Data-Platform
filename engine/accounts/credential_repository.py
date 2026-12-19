"""Native credential persistence within the Data Engine.

This repository stores encrypted password verifiers.
Account authorization and authentication decisions belong
to the Account Engine, not the persistence layer.
"""

from __future__ import annotations

import re

from dataclasses import dataclass, field

from engine.accounts.password_hasher import PasswordHasher
from engine.models import DataRecord
from engine.storage.restricted import RestrictedJsonStorageBackend
from engine.storage.record_encryption import RecordEncryption
from engine.storage.restricted_keys import RestrictedKeyManager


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


@dataclass(frozen=True)
class PasswordCredential:
    user_id: str
    revision: int
    verifier: str = field(repr=False)


class CredentialRepository:
    """Persist encrypted native password credentials."""

    def __init__(
        self,
        backend: RestrictedJsonStorageBackend,
        encryption: RecordEncryption,
    ):
        if not isinstance(
            backend,
            RestrictedJsonStorageBackend,
        ):
            raise CredentialRepositoryError(
                "Restricted Data Engine storage required"
            )

        if not isinstance(
            encryption,
            RecordEncryption,
        ):
            raise CredentialRepositoryError(
                "Authenticated encryption required"
            )

        self._backend = backend
        self._encryption = encryption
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

    def _decode(self, record, user_id):
        context = self._context(user_id)

        try:
            if any(
                record.get(key) != value
                for key, value in context.items()
            ):
                raise ValueError("Invalid record context")

            value = self._encryption.decrypt(
                record["value"],
                context=context,
            )

            if (
                type(value) is not dict
                or set(value) != {
                    "schema_version",
                    "revision",
                    "record_id",
                    "verifier",
                }
                or type(value["schema_version"]) is not int
                or value["schema_version"] != 1
                or type(value["revision"]) is not int
                or value["revision"] != 1
                or type(value["record_id"]) is not int
                or value["record_id"] != record["id"]
                or not self._hasher.is_valid_hash(
                    value["verifier"]
                )
            ):
                raise ValueError("Invalid credential record")

            return PasswordCredential(
                user_id=user_id,
                revision=value["revision"],
                verifier=value["verifier"],
            )

        except Exception:
            raise CredentialUnavailableError(
                "Credential unavailable or invalid"
            ) from None

    def enroll(
        self,
        user_id: str,
        password: str,
    ) -> int:
        """Persist an initial credential without overwriting one."""

        context = self._context(user_id)

        # Expensive password hashing occurs outside the
        # Data Engine transaction lock.
        verifier = self._hasher.hash_password(password)

        def transaction(records):
            if self._matching_records(records, user_id):
                raise CredentialAlreadyExistsError(
                    "Credential already exists"
                )

            identifier = max(
                (record["id"] for record in records),
                default=0,
            ) + 1

            encrypted = self._encryption.encrypt(
                {
                    "schema_version": 1,
                    "revision": 1,
                    "record_id": identifier,
                    "verifier": verifier,
                },
                context=context,
            )

            record = DataRecord.create(
                id=identifier,
                value=encrypted,
                **context,
            ).to_dict()

            records.append(record)

            return 1

        return self._backend.transact_records(transaction)

    def get(
        self,
        user_id: str,
    ) -> PasswordCredential:
        """Retrieve a validated verifier for trusted internal use."""

        self._validate_user_id(user_id)

        def transaction(records):
            matches = self._matching_records(
                records,
                user_id,
            )

            if len(matches) != 1:
                raise CredentialUnavailableError(
                    "Credential unavailable or invalid"
                )

            return self._decode(
                matches[0],
                user_id,
            )

        return self._backend.transact_records(transaction)
