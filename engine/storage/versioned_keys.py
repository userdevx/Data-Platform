"""Persistent versioned keys using existing Account Engine secrets.

The original encryption key remains unchanged.

This module establishes persistent key collections.
Rotation and production activation require transaction coordination.
"""

from __future__ import annotations

import json
import secrets

from uuid import uuid4

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted_keys import (
    ACCOUNT,
    SERVICE,
    RestrictedKeyError,
    RestrictedKeyManager,
)

from engine.storage.record_encryption import RecordEncryption
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)

from engine.storage.versioned_encryption import (
    KEY_ID_PATTERN,
    VersionedRecordEncryption,
)


VERSIONED_KEY = "record_encryption_key_collection_v1"


class VersionedKeyError(RestrictedKeyError):
    """Persistent encryption key collection unavailable."""


class VersionedKeyConflictError(VersionedKeyError):
    """The expected encryption key state has changed."""


def _unique_object(pairs):
    result = {}

    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key collection field")

        result[key] = value

    return result


class VersionedRestrictedKeyManager:
    """Manage persistent encryption keys in the existing keyring."""

    VERSION = 1
    MAX_KEYS = VersionedRecordEncryption.MAX_KEYS
    MAX_ENCODED_BYTES = 16384

    def __init__(self, account: str = ACCOUNT):
        self._legacy = RestrictedKeyManager(account)
        self._account = account

        self._store = KeyringCredentialStore(
            service=SERVICE,
            keys=frozenset({VERSIONED_KEY}),
        )

    @property
    def account(self) -> str:
        return self._account

    @staticmethod
    def _validate_key_id(key_id):
        if (
            type(key_id) is not str
            or KEY_ID_PATTERN.fullmatch(key_id) is None
        ):
            raise VersionedKeyError(
                "Invalid encryption key identifier"
            )

    def _validate(self, value):
        if (
            type(value) is not dict
            or set(value) != {
                "version",
                "account",
                "generation",
                "active_key_id",
                "legacy_key_id",
                "keys",
            }
        ):
            raise VersionedKeyError(
                "Invalid encryption key collection"
            )

        if (
            type(value["version"]) is not int
            or value["version"] != self.VERSION
            or value["account"] != self._account
            or type(value["generation"]) is not int
            or value["generation"] < 0
        ):
            raise VersionedKeyError(
                "Invalid encryption key metadata"
            )

        keys = value["keys"]

        if (
            type(keys) is not dict
            or not 1 <= len(keys) <= self.MAX_KEYS
        ):
            raise VersionedKeyError(
                "Invalid encryption key collection size"
            )

        # Until retirement is implemented, every generation
        # must retain its corresponding encryption key.
        if value["generation"] != len(keys) - 1:
            raise VersionedKeyError(
                "Invalid encryption key generation"
            )

        active = value["active_key_id"]
        legacy = value["legacy_key_id"]

        self._validate_key_id(active)
        self._validate_key_id(legacy)

        if active not in keys or legacy not in keys:
            raise VersionedKeyError(
                "Required encryption key unavailable"
            )

        decoded = {}

        for key_id, material in keys.items():
            self._validate_key_id(key_id)

            try:
                decoded[key_id] = (
                    RestrictedKeyManager._decode(material)
                )
            except RestrictedKeyError:
                raise VersionedKeyError(
                    "Invalid encryption key material"
                ) from None

        if len(set(decoded.values())) != len(decoded):
            raise VersionedKeyError(
                "Duplicate encryption key material"
            )

        if value["generation"] == 0 and active != legacy:
            raise VersionedKeyError(
                "Invalid initial encryption key state"
            )

        if value["generation"] > 0 and active == legacy:
            raise VersionedKeyError(
                "Invalid active encryption key"
            )

        # Preserve the original key as the legacy trust anchor.
        if not secrets.compare_digest(
            decoded[legacy],
            self._legacy.load(),
        ):
            raise VersionedKeyError(
                "Legacy encryption key mismatch"
            )

        return decoded

    def _read(self):
        try:
            raw = self._store.get(
                account=self._account,
                key=VERSIONED_KEY,
            )

        except CredentialNotFoundError:
            raise

        except Exception:
            raise VersionedKeyError(
                "Encryption key collection unavailable"
            ) from None

        try:
            if (
                type(raw) is not str
                or len(raw) > self.MAX_ENCODED_BYTES
                or not raw.isascii()
            ):
                raise ValueError("Invalid key collection encoding")

            value = json.loads(
                raw,
                object_pairs_hook=_unique_object,
            )

        except (
            TypeError,
            ValueError,
            RecursionError,
        ):
            raise VersionedKeyError(
                "Invalid encryption key collection encoding"
            ) from None

        self._validate(value)

        return value

    def _load(self):
        try:
            return self._read()

        except CredentialNotFoundError:
            raise VersionedKeyError(
                "Encryption key collection missing"
            ) from None

    def _persist(self, value):
        self._validate(value)

        encoded = json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )

        if len(encoded) > self.MAX_ENCODED_BYTES:
            raise VersionedKeyError(
                "Encryption key collection too large"
            )

        try:
            self._store.set(
                account=self._account,
                key=VERSIONED_KEY,
                secret=encoded,
            )

        except Exception:
            raise VersionedKeyError(
                "Encryption key persistence failed"
            ) from None

        if self._load() != value:
            raise VersionedKeyError(
                "Encryption key readback failed"
            )

    def initialize(self) -> None:
        """Explicitly migrate an existing legacy encryption key.

        Never overwrite an existing collection.
        Never create a replacement legacy key.
        """

        with self._legacy._provisioning_lock():
            try:
                self._read()

            except CredentialNotFoundError:
                pass

            else:
                raise VersionedKeyError(
                    "Encryption key collection already exists"
                )

            legacy = self._legacy.load()
            key_id = "key_" + uuid4().hex

            value = {
                "version": self.VERSION,
                "account": self._account,
                "generation": 0,
                "active_key_id": key_id,
                "legacy_key_id": key_id,
                "keys": {
                    key_id: legacy.hex(),
                },
            }

            self._persist(value)

    def rotate(
        self,
        backend: IntegrityProtectedRestrictedBackend,
        *,
        expected_generation: int,
        expected_active_key_id: str,
    ) -> dict:
        """Activate a new key without deleting historical keys.

        Use the existing provisioning and storage locks.
        Rotation must not modify stored credential records.
        """

        if not isinstance(
            backend,
            IntegrityProtectedRestrictedBackend,
        ):
            raise VersionedKeyError(
                "Integrity-protected storage required"
            )

        if backend.account != self.account:
            raise VersionedKeyError(
                "Storage and encryption account mismatch"
            )

        if (
            type(expected_generation) is not int
            or expected_generation < 0
        ):
            raise VersionedKeyError(
                "Invalid expected key generation"
            )

        self._validate_key_id(expected_active_key_id)

        # Match the existing protected-storage provisioning
        # lock order: account lock, then storage lock.
        with self._legacy._provisioning_lock():
            with backend._exclusive_lock():

                # Verify or recover the trusted storage snapshot
                # before changing encryption key state.
                backend._load_records_unlocked()

                previous = self._load()

                if (
                    previous["generation"] != expected_generation
                    or previous["active_key_id"]
                    != expected_active_key_id
                ):
                    raise VersionedKeyConflictError(
                        "Encryption key state changed"
                    )

                if len(previous["keys"]) >= self.MAX_KEYS:
                    raise VersionedKeyError(
                        "Encryption key capacity reached"
                    )

                key_id = "key_" + uuid4().hex
                material = RecordEncryption.generate_key().hex()

                if (
                    key_id in previous["keys"]
                    or material in previous["keys"].values()
                ):
                    raise VersionedKeyError(
                        "Encryption key generation conflict"
                    )

                updated = {
                    **previous,
                    "generation": previous["generation"] + 1,
                    "active_key_id": key_id,
                    "keys": {
                        **previous["keys"],
                        key_id: material,
                    },
                }

                self._validate(updated)

                try:
                    self._persist(updated)
                except VersionedKeyError:
                    # A persistence failure may occur after the
                    # keyring accepts the new collection.
                    raise VersionedKeyError(
                        "Rotation outcome uncertain; "
                        "inspect current key status before retrying"
                    ) from None

                return {
                    "generation": updated["generation"],
                    "active_key_id": updated["active_key_id"],
                    "key_count": len(updated["keys"]),
                }

    def status(self) -> dict:
        """Return metadata without returning key material."""

        value = self._load()

        return {
            "version": value["version"],
            "account": value["account"],
            "generation": value["generation"],
            "active_key_id": value["active_key_id"],
            "legacy_key_id": value["legacy_key_id"],
            "key_ids": sorted(value["keys"]),
            "key_count": len(value["keys"]),
        }

    def encryption(self) -> VersionedRecordEncryption:
        """Load a fresh encryption snapshot.

        This snapshot must not be cached across future
        key rotation transaction boundaries.
        """

        value = self._load()
        keys = self._validate(value)

        return VersionedRecordEncryption(
            active_key_id=value["active_key_id"],
            legacy_key_id=value["legacy_key_id"],
            keys=keys,
        )
