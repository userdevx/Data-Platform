"""Native DataWorc password hashing.

This module performs cryptographic operations only.

Account authorization, persistence, password policy,
rate limiting and credential lifecycle management belong
to their respective Account Engine components.
"""

from __future__ import annotations

import base64
import re
import secrets

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id


class PasswordHasher:
    """Bounded Argon2id password hashing and verification."""

    MEMORY_COST = 65536
    ITERATIONS = 3
    LANES = 1
    SALT_BYTES = 16
    HASH_BYTES = 32

    MAX_PASSWORD_CHARS = 128
    MAX_PASSWORD_BYTES = 512
    MAX_HASH_CHARS = 256

    _PHC_PATTERN = re.compile(
        r"\$argon2id\$v=19"
        r"\$m=65536,t=3,p=1"
        r"\$([A-Za-z0-9+/]{22})"
        r"\$([A-Za-z0-9+/]{43})",
        flags=re.ASCII,
    )

    @classmethod
    def _password_bytes(cls, password: str) -> bytes:
        if not isinstance(password, str):
            raise TypeError("Password must be a string")

        if not 1 <= len(password) <= cls.MAX_PASSWORD_CHARS:
            raise ValueError("Invalid password length")

        encoded = password.encode("utf-8", errors="strict")

        if len(encoded) > cls.MAX_PASSWORD_BYTES:
            raise ValueError("Invalid encoded password length")

        return encoded

    @staticmethod
    def _decode_canonical(
        value: str,
        expected_length: int,
    ) -> bool:
        try:
            padded = value + "=" * (-len(value) % 4)

            decoded = base64.b64decode(
                padded,
                validate=True,
            )

            canonical = (
                base64.b64encode(decoded)
                .decode("ascii")
                .rstrip("=")
            )

            return (
                len(decoded) == expected_length
                and canonical == value
            )

        except (ValueError, TypeError):
            return False

    @classmethod
    def is_valid_hash(cls, encoded_hash: str) -> bool:
        """Reject unsupported or malformed parameters before KDF execution."""

        if not isinstance(encoded_hash, str):
            return False

        if len(encoded_hash) > cls.MAX_HASH_CHARS:
            return False

        match = cls._PHC_PATTERN.fullmatch(encoded_hash)

        if match is None:
            return False

        salt, digest = match.groups()

        return (
            cls._decode_canonical(salt, cls.SALT_BYTES)
            and cls._decode_canonical(digest, cls.HASH_BYTES)
        )

    def hash_password(self, password: str) -> str:
        encoded = self._password_bytes(password)

        kdf = Argon2id(
            salt=secrets.token_bytes(self.SALT_BYTES),
            length=self.HASH_BYTES,
            iterations=self.ITERATIONS,
            lanes=self.LANES,
            memory_cost=self.MEMORY_COST,
        )

        result = kdf.derive_phc_encoded(encoded)

        if not self.is_valid_hash(result):
            raise RuntimeError(
                "Generated credential format failed validation"
            )

        return result

    def verify_password(
        self,
        password: str,
        encoded_hash: str,
    ) -> bool:
        if not self.is_valid_hash(encoded_hash):
            return False

        try:
            encoded = self._password_bytes(password)

        except (TypeError, ValueError):
            return False

        try:
            Argon2id.verify_phc_encoded(
                encoded,
                encoded_hash,
            )

        except (InvalidKey, ValueError):
            return False

        return True
