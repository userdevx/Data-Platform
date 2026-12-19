"""Authenticated encryption for restricted Data Engine values.

Key lifecycle, authorization and persistence remain the
responsibility of their respective components.
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class RecordEncryptionError(RuntimeError):
    """Restricted record encryption or decryption failed."""


class RecordEncryption:
    VERSION = 1
    ALGORITHM = "AES-256-GCM"

    KEY_BYTES = 32
    NONCE_BYTES = 12
    MAX_VALUE_BYTES = 65536

    RECORD_FIELDS = frozenset({
        "source",
        "category",
        "data_type",
        "unit",
    })

    ENVELOPE_FIELDS = frozenset({
        "version",
        "algorithm",
        "nonce",
        "ciphertext",
    })

    def __init__(self, key: bytes):
        if (
            type(key) is not bytes
            or len(key) != self.KEY_BYTES
        ):
            raise RecordEncryptionError(
                "Invalid encryption key"
            )

        self._cipher = AESGCM(key)

    @classmethod
    def generate_key(cls) -> bytes:
        return AESGCM.generate_key(bit_length=256)

    @staticmethod
    def _encode(value: bytes) -> str:
        return base64.b64encode(value).decode("ascii")

    @classmethod
    def _decode(cls, value: str, maximum: int) -> bytes:
        if (
            type(value) is not str
            or len(value) > 4 * ((maximum + 2) // 3)
        ):
            raise RecordEncryptionError(
                "Invalid encrypted encoding"
            )

        try:
            decoded = base64.b64decode(
                value,
                validate=True,
            )
        except (ValueError, binascii.Error):
            raise RecordEncryptionError(
                "Invalid encrypted encoding"
            ) from None

        if (
            len(decoded) > maximum
            or cls._encode(decoded) != value
        ):
            raise RecordEncryptionError(
                "Invalid encrypted encoding"
            )

        return decoded

    @classmethod
    def _associated_data(cls, context: dict) -> bytes:
        if (
            type(context) is not dict
            or set(context) != cls.RECORD_FIELDS
        ):
            raise RecordEncryptionError(
                "Invalid record context"
            )

        for value in context.values():
            if (
                type(value) is not str
                or not value.strip()
                or len(value) > 512
            ):
                raise RecordEncryptionError(
                    "Invalid record context"
                )

        return json.dumps(
            {
                "purpose": "dataworc.restricted-record",
                "version": cls.VERSION,
                "algorithm": cls.ALGORITHM,
                "context": context,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")

    def encrypt(self, value, *, context: dict) -> dict:
        aad = self._associated_data(context)

        try:
            plaintext = json.dumps(
                value,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("ascii")
        except (TypeError, ValueError, RecursionError):
            raise RecordEncryptionError(
                "Invalid restricted value"
            ) from None

        if len(plaintext) > self.MAX_VALUE_BYTES:
            raise RecordEncryptionError(
                "Restricted value exceeds size limit"
            )

        nonce = secrets.token_bytes(self.NONCE_BYTES)

        ciphertext = self._cipher.encrypt(
            nonce,
            plaintext,
            aad,
        )

        return {
            "version": self.VERSION,
            "algorithm": self.ALGORITHM,
            "nonce": self._encode(nonce),
            "ciphertext": self._encode(ciphertext),
        }

    def decrypt(self, envelope: dict, *, context: dict):
        aad = self._associated_data(context)

        if (
            type(envelope) is not dict
            or set(envelope) != self.ENVELOPE_FIELDS
            or type(envelope["version"]) is not int
            or envelope["version"] != self.VERSION
            or envelope["algorithm"] != self.ALGORITHM
        ):
            raise RecordEncryptionError(
                "Unsupported encrypted record"
            )

        nonce = self._decode(
            envelope["nonce"],
            self.NONCE_BYTES,
        )

        ciphertext = self._decode(
            envelope["ciphertext"],
            self.MAX_VALUE_BYTES + 16,
        )

        if (
            len(nonce) != self.NONCE_BYTES
            or len(ciphertext) < 16
        ):
            raise RecordEncryptionError(
                "Invalid encrypted record"
            )

        try:
            plaintext = self._cipher.decrypt(
                nonce,
                ciphertext,
                aad,
            )

            return json.loads(plaintext)

        except (
            InvalidTag,
            ValueError,
            UnicodeError,
            RecursionError,
        ):
            raise RecordEncryptionError(
                "Restricted record authentication failed"
            ) from None
