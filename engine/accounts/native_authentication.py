"""Independent account authentication using the existing DataWorc engines.

This service does not create accounts, provision encryption keys,
issue sessions, or depend on an external mail server.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from threading import RLock

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
    CredentialUnavailableError,
    PasswordCredential,
)
from engine.accounts.models import (
    AccountRole,
    AccountStatus,
    UserAccount,
)
from engine.accounts.password_hasher import PasswordHasher
from engine.accounts.password_policy import PasswordRules
from engine.accounts.service import AccountService
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)
from engine.storage.versioned_keys import (
    VersionedRestrictedKeyManager,
)


class AuthenticationRejectedError(RuntimeError):
    """Authentication was not granted."""


class PasswordRejectedError(RuntimeError):
    """The proposed password does not satisfy account policy."""


@dataclass(frozen=True)
class AuthenticatedAccount:
    user_id: str
    username: str
    role: AccountRole


class NativeAuthenticationService:
    """Authenticate existing accounts without Stalwart or Matrix."""

    def __init__(
        self,
        *,
        accounts: AccountService,
        backend: IntegrityProtectedRestrictedBackend,
        password_rules: PasswordRules,
    ):
        if not isinstance(accounts, AccountService):
            raise TypeError("Account Engine required")

        if not isinstance(
            backend,
            IntegrityProtectedRestrictedBackend,
        ):
            raise TypeError(
                "Integrity-protected credential storage required"
            )

        if not isinstance(password_rules, PasswordRules):
            raise TypeError("Password policy required")

        self._accounts = accounts
        self._rules = password_rules
        self._hasher = PasswordHasher()
        self._lock = RLock()

        self._credentials = (
            CredentialRepository.from_versioned_key_manager(
                backend,
                VersionedRestrictedKeyManager(backend.account),
            )
        )

        # Perform password verification for unknown or unavailable
        # credentials as well as recognized credentials.
        self._dummy_verifier = self._hasher.hash_password(
            secrets.token_urlsafe(32)
        )

    @staticmethod
    def _reject():
        raise AuthenticationRejectedError(
            "Invalid account credentials"
        )

    @staticmethod
    def _valid_password_input(password):
        if (
            not isinstance(password, str)
            or not password
            or len(password)
            > PasswordHasher.MAX_PASSWORD_CHARS
        ):
            return False

        try:
            return (
                len(password.encode("utf-8"))
                <= PasswordHasher.MAX_PASSWORD_BYTES
            )
        except UnicodeError:
            return False

    def _resolve(self, identifier) -> UserAccount | None:
        if (
            not isinstance(identifier, str)
            or len(identifier) > 254
        ):
            return None

        identifier = identifier.strip()

        if not identifier:
            return None

        # Do not rely on an indefinitely cached account index.
        self._accounts.rebuild_indexes()

        if "@" in identifier:
            return self._accounts.resolve_email(
                identifier.lower()
            )

        return self._accounts.resolve_username(
            identifier.lower()
        )

    def _verify(
        self,
        identifier,
        password,
    ) -> tuple[UserAccount, PasswordCredential]:
        if not self._valid_password_input(password):
            self._reject()

        account = self._resolve(identifier)
        credential = None

        if (
            account is not None
            and account.status == AccountStatus.ACTIVE
        ):
            try:
                credential = self._credentials.get(
                    account.user_id
                )
            except CredentialUnavailableError:
                pass

        verifier = (
            credential.verifier
            if credential is not None
            else self._dummy_verifier
        )

        valid = self._hasher.verify_password(
            password,
            verifier,
        )

        if (
            account is None
            or credential is None
            or not valid
        ):
            self._reject()

        # Recheck account status and credential revision following
        # the password-verification operation.
        self._accounts.rebuild_indexes()

        current = self._accounts.get_account(
            account.user_id
        )

        if (
            current is None
            or current.status != AccountStatus.ACTIVE
        ):
            self._reject()

        try:
            latest = self._credentials.get(
                account.user_id
            )
        except CredentialUnavailableError:
            self._reject()

        if latest.revision != credential.revision:
            self._reject()

        if not secrets.compare_digest(
            latest.verifier,
            credential.verifier,
        ):
            self._reject()

        return current, latest

    def authenticate(
        self,
        identifier: str,
        password: str,
    ) -> AuthenticatedAccount:
        principal, _, _ = self.authenticate_with_revision(
            identifier,
            password,
        )

        return principal

    def authenticate_with_revision(
        self,
        identifier: str,
        password: str,
    ) -> tuple[AuthenticatedAccount, int, str]:
        with self._lock:
            account, credential = self._verify(
                identifier,
                password,
            )

            return (
                AuthenticatedAccount(
                    user_id=account.user_id,
                    username=account.username,
                    role=account.role,
                ),
                credential.revision,
                account.updated_at,
            )

    def change_password(
        self,
        identifier: str,
        current_password: str,
        new_password: str,
    ) -> int:
        with self._lock:
            account, credential = self._verify(
                identifier,
                current_password,
            )

            if not self._valid_password_input(new_password):
                raise PasswordRejectedError(
                    "Password does not satisfy account policy"
                )

            if (
                not self._rules.is_acceptable(
                    new_password,
                    account.username,
                )
                or not self._rules.is_acceptable(
                    new_password,
                    account.email.partition("@")[0],
                )
            ):
                raise PasswordRejectedError(
                    "Password does not satisfy account policy"
                )

            try:
                return self._credentials.replace(
                    account.user_id,
                    new_password,
                    expected_revision=credential.revision,
                )

            except CredentialRepositoryError:
                self._reject()
