"""Credentials kept in the system keyring.

KeyringCredentialStore holds one service and a fixed set of allowed keys.
The module-level functions keep their original behaviour for the
communication service (email_address, email_password).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


SERVICE = "data-platform.communication"

CREDENTIAL_KEYS = frozenset(
    {
        "email_address",
        "email_password",
    }
)


class CredentialStoreUnavailableError(RuntimeError):
    """The system keyring could not be reached."""


class CredentialNotFoundError(LookupError):
    """No credential is stored under this account and key."""


@dataclass(frozen=True)
class CredentialReference:
    service: str
    account: str
    key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "account": self.account,
            "key": self.key,
            "source": "keyring",
        }


def _backend():
    try:
        import keyring
    except ImportError as error:
        raise CredentialStoreUnavailableError(
            "The keyring package is not installed."
        ) from error

    return keyring


def _validate_account(account: str) -> str:
    clean = str(account or "").strip()

    if not clean:
        raise ValueError(
            "An account identifier is required."
        )

    return clean


def _entry(account: str, key: str) -> str:
    return account + ":" + key


class KeyringCredentialStore:
    """Credentials for one keyring service, limited to a fixed set of keys."""

    def __init__(
        self,
        *,
        service: str,
        keys: frozenset[str],
        backend: Callable[[], Any] | None = None,
    ) -> None:
        clean_service = str(service or "").strip()
        if not clean_service:
            raise ValueError("A service name is required.")

        clean_keys = frozenset(str(item or "").strip().lower() for item in keys)
        if not clean_keys or "" in clean_keys:
            raise ValueError("At least one non-empty credential key is required.")

        self._service = clean_service
        self._keys = clean_keys
        self._backend = backend or (lambda: _backend())

    @property
    def service(self) -> str:
        return self._service

    @property
    def keys(self) -> frozenset[str]:
        return self._keys

    def validate_key(self, key: str) -> str:
        clean = str(key or "").strip().lower()

        if clean not in self._keys:
            raise ValueError(
                "Unknown credential key: "
                + repr(key)
                + ". Known keys: "
                + ", ".join(sorted(self._keys))
            )

        return clean

    def set(self, *, account: str, key: str, secret: str) -> CredentialReference:
        account = _validate_account(account)
        key = self.validate_key(key)
        secret = str(secret or "")

        if not secret:
            raise ValueError(
                "Refusing to store an empty credential."
            )

        keyring = self._backend()

        try:
            keyring.set_password(self._service, _entry(account, key), secret)
        except Exception as error:
            raise CredentialStoreUnavailableError(
                "The system keyring rejected the credential write. "
                f"error_type={type(error).__name__}"
            ) from error

        return CredentialReference(service=self._service, account=account, key=key)

    def get(self, *, account: str, key: str) -> str:
        account = _validate_account(account)
        key = self.validate_key(key)

        keyring = self._backend()

        try:
            secret = keyring.get_password(self._service, _entry(account, key))
        except Exception as error:
            raise CredentialStoreUnavailableError(
                "The system keyring could not read the credential. "
                f"error_type={type(error).__name__}"
            ) from error

        if secret is None:
            raise CredentialNotFoundError(
                "No credential stored for account "
                + repr(account)
                + " under key "
                + repr(key)
            )

        return secret

    def delete(self, *, account: str, key: str) -> bool:
        account = _validate_account(account)
        key = self.validate_key(key)

        keyring = self._backend()

        try:
            keyring.delete_password(self._service, _entry(account, key))
        except keyring.errors.PasswordDeleteError:
            return False
        except Exception as error:
            raise CredentialStoreUnavailableError(
                "The system keyring could not delete the credential. "
                f"error_type={type(error).__name__}"
            ) from error

        return True

    def stored_keys(self, *, account: str) -> tuple[str, ...]:
        account = _validate_account(account)
        present: list[str] = []

        for key in sorted(self._keys):
            try:
                self.get(account=account, key=key)
            except CredentialNotFoundError:
                continue

            present.append(key)

        return tuple(present)

    def status(self, *, account: str) -> dict[str, Any]:
        account = _validate_account(account)

        try:
            present = self.stored_keys(account=account)
            available = True
            detail = ""
        except CredentialStoreUnavailableError as error:
            present = ()
            available = False
            detail = str(error)

        return {
            "service": self._service,
            "account": account,
            "source": "keyring",
            "keyring_available": available,
            "stored_keys": list(present),
            "missing_keys": sorted(self._keys - set(present)),
            "detail": detail,
        }


_COMMUNICATION = KeyringCredentialStore(service=SERVICE, keys=CREDENTIAL_KEYS)


def _validate_key(key: str) -> str:
    return _COMMUNICATION.validate_key(key)


def set_credential(
    *,
    account: str,
    key: str,
    secret: str,
) -> CredentialReference:
    return _COMMUNICATION.set(account=account, key=key, secret=secret)


def get_credential(
    *,
    account: str,
    key: str,
) -> str:
    return _COMMUNICATION.get(account=account, key=key)


def delete_credential(
    *,
    account: str,
    key: str,
) -> bool:
    return _COMMUNICATION.delete(account=account, key=key)


def stored_keys(
    *,
    account: str,
) -> tuple[str, ...]:
    return _COMMUNICATION.stored_keys(account=account)


def credential_status(
    *,
    account: str,
) -> dict[str, Any]:
    return _COMMUNICATION.status(account=account)
