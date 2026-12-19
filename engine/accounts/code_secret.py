"""Secret key for one-time code hashes, kept in the system keyring.

Uses its own keyring service so account secrets never mix with the
communication credentials.
"""
from __future__ import annotations

import secrets
from typing import Any, Protocol

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

SERVICE = "data-platform.accounts"
ACCOUNT = "dataworc-accounts"
KEY = "one_time_code_secret"
SECRET_BYTES = 32


class SecretStore(Protocol):
    def get(self, *, account: str, key: str) -> str: ...
    def set(self, *, account: str, key: str, secret: str) -> Any: ...


def account_secret_store() -> KeyringCredentialStore:
    return KeyringCredentialStore(service=SERVICE, keys=frozenset({KEY}))


def load_or_create_code_secret(store: SecretStore | None = None) -> bytes:
    store = store or account_secret_store()
    try:
        value = store.get(account=ACCOUNT, key=KEY)
    except CredentialNotFoundError:
        value = secrets.token_hex(SECRET_BYTES)
        store.set(account=ACCOUNT, key=KEY, secret=value)
    try:
        secret = bytes.fromhex(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Stored one-time code secret is invalid") from error
    if len(secret) < SECRET_BYTES:
        raise ValueError("Stored one-time code secret is too short")
    return secret
