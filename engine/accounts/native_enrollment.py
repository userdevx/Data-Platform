"""Verified native credential enrollment.

Uses existing DataWorc accounts, verification codes and
encrypted credential storage.

Enrollment can be completed with compare-and-set account
activation after successful credential verification.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock

from engine.accounts.native_activation import (
    ActivationRejectedError,
    _activate_pending,
)
from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
)
from engine.accounts.models import (
    AccountRole,
    AccountStatus,
)
from engine.accounts.one_time_code import (
    CodePurpose,
    OneTimeCodeService,
    VerificationOutcome,
)
from engine.accounts.one_time_code_repository import (
    OneTimeCodeRepository,
)
from engine.accounts.password_hasher import PasswordHasher
from engine.accounts.password_policy import PasswordRules
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService
from engine.query import QueryService
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)
from engine.storage.versioned_keys import (
    VersionedRestrictedKeyManager,
)


class EnrollmentRejectedError(RuntimeError):
    """Credential enrollment was not granted."""


@dataclass(frozen=True)
class EnrollmentResult:
    user_id: str
    username: str
    revision: int


class NativeEnrollmentService:
    def __init__(
        self,
        *,
        profile_backend,
        credential_backend: IntegrityProtectedRestrictedBackend,
        codes: OneTimeCodeService,
        password_rules: PasswordRules,
    ):
        if not callable(
            getattr(profile_backend, "transact_records", None)
        ):
            raise TypeError(
                "Transactional profile storage required"
            )

        if not isinstance(
            credential_backend,
            IntegrityProtectedRestrictedBackend,
        ):
            raise TypeError(
                "Protected credential storage required"
            )

        if not isinstance(codes, OneTimeCodeService):
            raise TypeError("Verification service required")

        if not isinstance(password_rules, PasswordRules):
            raise TypeError("Password policy required")

        self._profile_backend = profile_backend

        self._accounts = AccountService(
            repository=AccountRepository(
                query_service=QueryService(
                    profile_backend
                )
            )
        )

        self._code_repository = (
            OneTimeCodeRepository.from_backend(
                profile_backend
            )
        )

        self._credentials = (
            CredentialRepository.from_versioned_key_manager(
                credential_backend,
                VersionedRestrictedKeyManager(
                    credential_backend.account
                ),
            )
        )

        self._codes = codes
        self._rules = password_rules
        self._lock = RLock()

    @staticmethod
    def _reject():
        raise EnrollmentRejectedError(
            "Credential enrollment rejected"
        )

    def _resolve_pending(self, email):
        self._accounts.rebuild_indexes()

        account = self._accounts.resolve_email(email)

        if (
            account is None
            or account.status != AccountStatus.PENDING
            or account.role != AccountRole.USER
        ):
            self._reject()

        if self._accounts.get_matrix_identity(
            account.user_id
        ) is not None:
            self._reject()

        return account

    def enroll(
        self,
        *,
        email: str,
        code: str,
        password: str,
    ) -> EnrollmentResult:
        return self._enroll(
            email=email,
            code=code,
            password=password,
            activate=False,
        )

    def complete(
        self,
        *,
        email: str,
        code: str,
        password: str,
    ) -> EnrollmentResult:
        return self._enroll(
            email=email,
            code=code,
            password=password,
            activate=True,
        )

    def _enroll(
        self,
        *,
        email: str,
        code: str,
        password: str,
        activate: bool,
    ) -> EnrollmentResult:
        if (
            not isinstance(email, str)
            or len(email) > 254
            or "@" not in email
            or not isinstance(password, str)
            or not password
            or len(password) > PasswordHasher.MAX_PASSWORD_CHARS
        ):
            self._reject()

        try:
            if (
                len(password.encode("utf-8"))
                > PasswordHasher.MAX_PASSWORD_BYTES
            ):
                self._reject()
        except UnicodeError:
            self._reject()

        email = email.strip().lower()

        with self._lock:
            account = self._resolve_pending(email)

            if (
                not self._rules.is_acceptable(
                    password,
                    account.username,
                )
                or not self._rules.is_acceptable(
                    password,
                    email.partition("@")[0],
                )
            ):
                self._reject()

            verified = self._code_repository.verify_latest(
                user_id=account.user_id,
                purpose=CodePurpose.EMAIL_VERIFICATION,
                candidate=code,
                codes=self._codes,
            )

            if (
                verified is None
                or verified[0]
                is not VerificationOutcome.VERIFIED
            ):
                self._reject()

            current = self._resolve_pending(email)

            if (
                current.to_engine_value()
                != account.to_engine_value()
            ):
                self._reject()

            try:
                revision = self._credentials.enroll(
                    account.user_id,
                    password,
                )
            except CredentialRepositoryError:
                if not activate:
                    self._reject()

                # Recovery after interrupted enrollment requires
                # a fresh verification and the original password.
                try:
                    existing = self._credentials.get(
                        account.user_id
                    )
                except CredentialRepositoryError:
                    self._reject()

                if (
                    existing.revision != 1
                    or not PasswordHasher().verify_password(
                        password,
                        existing.verifier,
                    )
                ):
                    self._reject()

                revision = existing.revision

            if activate:
                latest = self._credentials.get(
                    account.user_id
                )

                if latest.revision != revision:
                    self._reject()

                try:
                    _activate_pending(
                        self._profile_backend,
                        current,
                    )
                except ActivationRejectedError:
                    self._reject()

            return EnrollmentResult(
                user_id=account.user_id,
                username=account.username,
                revision=revision,
            )
