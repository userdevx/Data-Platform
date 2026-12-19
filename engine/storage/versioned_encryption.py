"""Version-aware authenticated encryption for restricted records.

Version 1 records retain their original encryption format.

Version 2 records authenticate an explicit encryption key identifier.

Key provisioning, rotation, retirement and authorization remain
the responsibility of the key lifecycle manager.
"""

from __future__ import annotations

import json
import re

from collections.abc import Mapping

from engine.storage.record_encryption import (
    RecordEncryption,
    RecordEncryptionError,
)


KEY_ID_PATTERN = re.compile(
    r"key_[0-9a-f]{32}",
    re.ASCII,
)


class _IdentifiedRecordEncryption(RecordEncryption):
    """Reuse AES-GCM with an authenticated key identifier."""

    VERSION = 2

    def __init__(self, key: bytes, key_id: str):
        super().__init__(key)
        self._key_id = key_id

    def _associated_data(self, context: dict) -> bytes:
        original = super()._associated_data(context)

        value = json.loads(original)

        value["key_id"] = self._key_id

        return json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")


class VersionedRecordEncryption(RecordEncryption):
    """Encrypt with the active key and decrypt retained key versions.

    The supplied key mapping is an in-memory snapshot.

    It is not a persistent key registry and does not perform rotation.
    """

    VERSION = 2

    ENVELOPE_FIELDS = (
        RecordEncryption.ENVELOPE_FIELDS
        | frozenset({"key_id"})
    )

    MAX_KEYS = 64

    def __init__(
        self,
        *,
        active_key_id: str,
        keys: Mapping[str, bytes],
        legacy_key_id: str | None = None,
    ):
        self._validate_key_id(active_key_id)

        if (
            not isinstance(keys, Mapping)
            or not 1 <= len(keys) <= self.MAX_KEYS
        ):
            raise RecordEncryptionError(
                "Invalid encryption key collection"
            )

        ciphers = {}

        for key_id, key in keys.items():
            self._validate_key_id(key_id)

            ciphers[key_id] = (
                _IdentifiedRecordEncryption(
                    key,
                    key_id,
                )
            )

        if active_key_id not in ciphers:
            raise RecordEncryptionError(
                "Active encryption key unavailable"
            )

        if legacy_key_id is not None:
            self._validate_key_id(legacy_key_id)

            if legacy_key_id not in ciphers:
                raise RecordEncryptionError(
                    "Legacy encryption key unavailable"
                )

        self._active_key_id = active_key_id
        self._ciphers = ciphers

        self._legacy = (
            RecordEncryption(keys[legacy_key_id])
            if legacy_key_id is not None
            else None
        )

    @staticmethod
    def _validate_key_id(key_id):
        if (
            type(key_id) is not str
            or KEY_ID_PATTERN.fullmatch(key_id) is None
        ):
            raise RecordEncryptionError(
                "Invalid encryption key identifier"
            )

    @property
    def active_key_id(self) -> str:
        return self._active_key_id

    def encrypt(self, value, *, context: dict) -> dict:
        cipher = self._ciphers[self._active_key_id]

        envelope = cipher.encrypt(
            value,
            context=context,
        )

        envelope["key_id"] = self._active_key_id

        return envelope

    def decrypt(self, envelope: dict, *, context: dict):
        if (
            type(envelope) is not dict
            or type(envelope.get("version")) is not int
        ):
            raise RecordEncryptionError(
                "Invalid encrypted record"
            )

        version = envelope["version"]

        if version == 1:
            if self._legacy is None:
                raise RecordEncryptionError(
                    "Legacy encryption key unavailable"
                )

            return self._legacy.decrypt(
                envelope,
                context=context,
            )

        if (
            version != self.VERSION
            or set(envelope) != self.ENVELOPE_FIELDS
        ):
            raise RecordEncryptionError(
                "Unsupported encrypted record"
            )

        key_id = envelope["key_id"]

        self._validate_key_id(key_id)

        cipher = self._ciphers.get(key_id)

        if cipher is None:
            raise RecordEncryptionError(
                "Encryption key unavailable"
            )

        payload = {
            key: value
            for key, value in envelope.items()
            if key != "key_id"
        }

        return cipher.decrypt(
            payload,
            context=context,
        )
