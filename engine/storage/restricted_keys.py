"""Encryption key management using existing Account Engine secrets.

Production uses the existing account namespace and identity.
Provisioning is explicit and must be serialized by the trusted
storage owner.

Loading a missing key never generates a replacement.
"""

from __future__ import annotations

import re
import secrets

from engine.accounts.code_secret import (
    SERVICE,
    ACCOUNT,
)

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.record_encryption import RecordEncryption


KEY = "record_encryption_key_v1"

ACCOUNT_PATTERN = re.compile(
    r"[a-z0-9][a-z0-9_-]{0,63}",
    re.ASCII,
)

KEY_PATTERN = re.compile(
    r"[0-9a-f]{64}",
    re.ASCII,
)


class RestrictedKeyError(RuntimeError):
    """Restricted encryption key unavailable or invalid."""


class RestrictedKeyManager:
    """Manage a dedicated Account Engine encryption key."""

    def __init__(self, account: str = ACCOUNT):
        if (
            type(account) is not str
            or ACCOUNT_PATTERN.fullmatch(account) is None
        ):
            raise RestrictedKeyError(
                "Invalid restricted key account"
            )

        self._account = account

        self._store = KeyringCredentialStore(
            service=SERVICE,
            keys=frozenset({KEY}),
        )

    @staticmethod
    def _decode(value: str) -> bytes:
        if (
            type(value) is not str
            or KEY_PATTERN.fullmatch(value) is None
        ):
            raise RestrictedKeyError(
                "Invalid restricted encryption key"
            )

        return bytes.fromhex(value)

    def load(self) -> bytes:
        """Retrieve an existing key without changing keyring state."""

        try:
            value = self._store.get(
                account=self._account,
                key=KEY,
            )
        except Exception:
            raise RestrictedKeyError(
                "Restricted encryption key unavailable"
            ) from None

        return self._decode(value)

    def provision(self) -> None:
        """Explicitly provision a key under serialized ownership."""

        try:
            self._store.get(
                account=self._account,
                key=KEY,
            )
        except CredentialNotFoundError:
            pass
        except Exception:
            raise RestrictedKeyError(
                "Restricted keyring unavailable"
            ) from None
        else:
            raise RestrictedKeyError(
                "Restricted encryption key already exists"
            )

        key = RecordEncryption.generate_key()

        try:
            self._store.set(
                account=self._account,
                key=KEY,
                secret=key.hex(),
            )
        except Exception:
            raise RestrictedKeyError(
                "Restricted key provisioning failed"
            ) from None

        if not secrets.compare_digest(
            self.load(),
            key,
        ):
            raise RestrictedKeyError(
                "Restricted key verification failed"
            )

    def encryption(self) -> RecordEncryption:
        """Construct an encryption primitive using the existing key."""

        return RecordEncryption(self.load())
