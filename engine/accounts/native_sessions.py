"""Persistent, revocable native sessions.

Only a digest of the random bearer token is persisted.
Session records use the existing integrity-protected Data Engine.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time

from dataclasses import dataclass, field

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
)
from engine.accounts.models import AccountStatus
from engine.accounts.native_authentication import (
    AuthenticatedAccount,
    NativeAuthenticationService,
)
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService
from engine.models import DataRecord
from engine.query import QueryService
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)
from engine.storage.versioned_keys import (
    VersionedRestrictedKeyManager,
)


CATEGORY = "account"
DATA_TYPE = "native_session"

TOKEN_PATTERN = re.compile(
    r"(session_[0-9a-f]{32})\.[0-9a-f]{64}",
    re.ASCII,
)

DIGEST_PATTERN = re.compile(
    r"[0-9a-f]{64}",
    re.ASCII,
)

FIELDS = {
    "version",
    "user_id",
    "credential_revision",
    "profile_version",
    "digest",
    "issued_at",
    "expires_at",
    "revoked_at",
}


class SessionRejectedError(RuntimeError):
    """A native session could not be authorized."""


@dataclass(frozen=True)
class SessionGrant:
    token: str = field(repr=False)
    expires_at: int


class NativeSessionService:
    def __init__(
        self,
        *,
        profile_backend,
        credential_backend,
        password_rules,
        ttl_seconds=3600,
        clock=time.time,
    ):
        if not isinstance(
            credential_backend,
            IntegrityProtectedRestrictedBackend,
        ):
            raise TypeError(
                "Protected session storage required"
            )

        if (
            type(ttl_seconds) is not int
            or not 60 <= ttl_seconds <= 86400
        ):
            raise ValueError("Invalid session lifetime")

        self._backend = credential_backend
        self._ttl = ttl_seconds
        self._clock = clock

        self._accounts = AccountService(
            repository=AccountRepository(
                query_service=QueryService(
                    profile_backend
                )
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

        self._authentication = NativeAuthenticationService(
            accounts=self._accounts,
            backend=credential_backend,
            password_rules=password_rules,
        )

    @staticmethod
    def _reject():
        raise SessionRejectedError(
            "Invalid or unavailable session"
        )

    @staticmethod
    def _digest(token):
        return hashlib.sha256(
            token.encode("ascii")
        ).hexdigest()

    def _parse(self, token):
        if (
            type(token) is not str
            or len(token) != 105
        ):
            self._reject()

        matched = TOKEN_PATTERN.fullmatch(token)

        if matched is None:
            self._reject()

        return matched.group(1)

    def _now(self):
        return int(self._clock())

    @staticmethod
    def _append(records, source, value):
        identifier = max(
            (
                record["id"]
                for record in records
                if type(record.get("id")) is int
            ),
            default=0,
        ) + 1

        records.append(
            DataRecord.create(
                id=identifier,
                source=source,
                category=CATEGORY,
                data_type=DATA_TYPE,
                value=value,
                unit="record",
            ).to_dict()
        )

    def _check_value(self, value):
        if (
            type(value) is not dict
            or set(value) != FIELDS
            or type(value["version"]) is not int
            or value["version"] != 1
            or type(value["user_id"]) is not str
            or not re.fullmatch(
                r"user_[0-9a-f]{32}",
                value["user_id"],
            )
            or type(value["credential_revision"]) is not int
            or value["credential_revision"] < 1
            or type(value["profile_version"]) is not str
            or not value["profile_version"]
            or type(value["digest"]) is not str
            or not DIGEST_PATTERN.fullmatch(
                value["digest"]
            )
            or type(value["issued_at"]) is not int
            or type(value["expires_at"]) is not int
            or not 60 <= (
                value["expires_at"] - value["issued_at"]
            ) <= 86400
        ):
            self._reject()

        revoked = value["revoked_at"]

        if revoked is not None and (
            type(revoked) is not int
            or revoked < value["issued_at"]
        ):
            self._reject()

    def _read(self, records, token):
        source = self._parse(token)

        matching = [
            record
            for record in records
            if (
                record.get("source") == source
                and record.get("category") == CATEGORY
                and record.get("data_type") == DATA_TYPE
            )
        ]

        if len(matching) not in (1, 2):
            self._reject()

        values = []

        for record in matching:
            if record.get("unit") != "record":
                self._reject()

            value = record.get("value")

            self._check_value(value)
            values.append(value)

        original = values[0]

        if original["revoked_at"] is not None:
            self._reject()

        if len(values) == 2:
            last = values[1]

            if (
                last["revoked_at"] is None
                or {
                    **last,
                    "revoked_at": None,
                } != original
            ):
                self._reject()

        current = values[-1]

        if not secrets.compare_digest(
            current["digest"],
            self._digest(token),
        ):
            self._reject()

        return current

    def _require_live(self, value):
        if (
            value["revoked_at"] is not None
            or not (
                value["issued_at"]
                <= self._now()
                < value["expires_at"]
            )
        ):
            self._reject()

    def issue(
        self,
        identifier: str,
        password: str,
    ) -> SessionGrant:
        principal, revision, profile_version = (
            self._authentication.authenticate_with_revision(
                identifier,
                password,
            )
        )

        source = "session_" + secrets.token_hex(16)

        token = (
            source
            + "."
            + secrets.token_hex(32)
        )

        issued = self._now()

        value = {
            "version": 1,
            "user_id": principal.user_id,
            "credential_revision": revision,
            "profile_version": profile_version,
            "digest": self._digest(token),
            "issued_at": issued,
            "expires_at": issued + self._ttl,
            "revoked_at": None,
        }

        def transaction(records):
            if any(
                record.get("source") == source
                for record in records
            ):
                self._reject()

            self._append(records, source, value)

        self._backend.transact_records(transaction)

        # Revalidate after persistence before returning a token.
        self.validate(token)

        return SessionGrant(
            token=token,
            expires_at=value["expires_at"],
        )

    def validate(self, token: str) -> AuthenticatedAccount:
        self._parse(token)

        current = self._backend.transact_records(
            lambda records: self._read(records, token)
        )

        self._require_live(current)

        self._accounts.rebuild_indexes()

        account = self._accounts.get_account(
            current["user_id"]
        )

        if (
            account is None
            or account.status != AccountStatus.ACTIVE
            or account.updated_at != current["profile_version"]
        ):
            self._reject()

        try:
            credential = self._credentials.get(
                account.user_id
            )
        except CredentialRepositoryError:
            self._reject()

        if (
            credential.revision
            != current["credential_revision"]
        ):
            self._reject()

        latest = self._backend.transact_records(
            lambda records: self._read(records, token)
        )

        self._require_live(latest)

        if latest != current:
            self._reject()

        return AuthenticatedAccount(
            user_id=account.user_id,
            username=account.username,
            role=account.role,
        )

    def revoke(self, token: str) -> bool:
        source = self._parse(token)

        def transaction(records):
            current = self._read(records, token)

            if current["revoked_at"] is not None:
                return False

            now = self._now()

            if now < current["issued_at"]:
                self._reject()

            revoked = {
                **current,
                "revoked_at": now,
            }

            self._append(
                records,
                source,
                revoked,
            )

            return True

        return self._backend.transact_records(transaction)
