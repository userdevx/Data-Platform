"""Encryption key management using existing Account Engine secrets.

Production uses the existing account namespace and identity.
Provisioning is explicit and serialized across cooperating
processes belonging to the same operating system user.

Loading a missing key never generates a replacement.
"""

from __future__ import annotations

import re
import secrets
import os
import stat
import fcntl

from contextlib import contextmanager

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

    @contextmanager
    def _provisioning_lock(self):
        """Serialize provisioning within the trusted Linux user."""

        uid = os.geteuid()
        runtime = f"/run/user/{uid}"

        directory_fd = None
        lock_fd = None

        try:
            directory_fd = os.open(
                runtime,
                os.O_RDONLY
                | os.O_DIRECTORY
                | os.O_NOFOLLOW
                | os.O_CLOEXEC,
            )

            directory_info = os.fstat(directory_fd)

            if (
                directory_info.st_uid != uid
                or stat.S_IMODE(
                    directory_info.st_mode
                ) != 0o700
            ):
                raise RestrictedKeyError(
                    "Insecure key provisioning directory"
                )

            lock_name = (
                "dataworc-restricted-key-"
                + self._account
                + ".lock"
            )

            lock_fd = os.open(
                lock_name,
                os.O_RDWR
                | os.O_CREAT
                | os.O_NOFOLLOW
                | os.O_NONBLOCK
                | os.O_CLOEXEC,
                0o600,
                dir_fd=directory_fd,
            )

            info = os.fstat(lock_fd)

            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != uid
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise RestrictedKeyError(
                    "Insecure key provisioning lock"
                )

            fcntl.flock(lock_fd, fcntl.LOCK_EX)

            # Verify that the named lock still refers
            # to the inode acquired by this process.
            named = os.stat(
                lock_name,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )

            if (
                named.st_dev != info.st_dev
                or named.st_ino != info.st_ino
            ):
                raise RestrictedKeyError(
                    "Key provisioning lock changed"
                )

            yield

        except OSError:
            raise RestrictedKeyError(
                "Key provisioning lock unavailable"
            ) from None

        finally:
            if lock_fd is not None:
                os.close(lock_fd)

            if directory_fd is not None:
                os.close(directory_fd)

    def provision(self) -> None:
        """Provision without overwriting an existing key."""

        with self._provisioning_lock():
            self._provision_locked()

    def _provision_locked(self) -> None:
        """Provision while holding the exclusive process lock."""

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
