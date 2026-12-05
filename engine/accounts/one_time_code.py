"""Single-use, short-lived verification codes.

Used for email verification and password reset. Only a keyed hash
(HMAC-SHA256) of each code is kept. The plain code is returned once by
``OneTimeCodeService.issue`` so it can be delivered to the user; it is
never stored or logged.

``IssuedCode.to_engine_value`` produces the ``value`` of a Data Engine
record. Persisting it as (source, category, data_type, value, unit) is the
repository's responsibility.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable

MIN_SECRET_BYTES = 32
MIN_DIGITS = 6
MAX_DIGITS = 10


class CodePurpose(str, Enum):
    EMAIL_VERIFICATION = "email_verification"
    PASSWORD_RESET = "password_reset"


class VerificationOutcome(str, Enum):
    VERIFIED = "verified"
    INCORRECT = "incorrect"
    EXPIRED = "expired"
    LOCKED = "locked"
    USED = "used"
    REVOKED = "revoked"


@dataclass(frozen=True)
class CodePolicy:
    """Limits for one kind of code. Values are supplied from configuration."""

    ttl: timedelta
    resend_after: timedelta
    digits: int
    max_attempts: int

    def __post_init__(self) -> None:
        if self.ttl <= timedelta(0):
            raise ValueError("Code lifetime must be positive")
        if self.resend_after < timedelta(0):
            raise ValueError("Resend delay cannot be negative")
        if not MIN_DIGITS <= self.digits <= MAX_DIGITS:
            raise ValueError(
                f"Code length must be between {MIN_DIGITS} and {MAX_DIGITS} digits"
            )
        if self.max_attempts < 1:
            raise ValueError("At least one attempt must be allowed")


@dataclass(frozen=True)
class IssuedCode:
    """Stored state of one code. Never contains the plain code."""

    code_id: str
    user_id: str
    purpose: CodePurpose
    code_hmac: str
    issued_at: datetime
    expires_at: datetime
    attempts: int = 0
    used_at: datetime | None = None
    revoked_at: datetime | None = None

    def to_engine_value(self) -> dict[str, Any]:
        return {
            "code_id": self.code_id,
            "user_id": self.user_id,
            "purpose": self.purpose.value,
            "code_hmac": self.code_hmac,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "attempts": self.attempts,
            "used_at": _iso_or_none(self.used_at),
            "revoked_at": _iso_or_none(self.revoked_at),
        }

    @classmethod
    def from_engine_value(cls, value: Any) -> "IssuedCode":
        if not isinstance(value, dict):
            raise ValueError("Invalid one-time code record")
        try:
            attempts = value["attempts"]
            if not isinstance(attempts, int) or attempts < 0:
                raise ValueError("Invalid attempt count")
            return cls(
                code_id=_require_text(value, "code_id"),
                user_id=_require_text(value, "user_id"),
                purpose=CodePurpose(value["purpose"]),
                code_hmac=_require_text(value, "code_hmac"),
                issued_at=_parse_time(value["issued_at"]),
                expires_at=_parse_time(value["expires_at"]),
                attempts=attempts,
                used_at=_parse_optional_time(value.get("used_at")),
                revoked_at=_parse_optional_time(value.get("revoked_at")),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("Invalid one-time code record") from error


class OneTimeCodeService:
    """Issues and verifies codes. Holds no state besides its secret and policy."""

    def __init__(
        self,
        secret: bytes,
        policy: CodePolicy,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if len(secret) < MIN_SECRET_BYTES:
            raise ValueError(f"Code secret must be at least {MIN_SECRET_BYTES} bytes")
        self._secret = secret
        self._policy = policy
        self._clock = clock or _utc_now

    def issue(self, user_id: str, purpose: CodePurpose) -> tuple[str, IssuedCode]:
        """Return (plain code for delivery, record to store)."""
        if not user_id or not user_id.strip():
            raise ValueError("User ID is required")
        now = self._now()
        code_id = secrets.token_hex(16)
        digits = self._policy.digits
        code = f"{secrets.randbelow(10 ** digits):0{digits}d}"
        record = IssuedCode(
            code_id=code_id,
            user_id=user_id,
            purpose=purpose,
            code_hmac=self._digest(code_id, user_id, purpose, code),
            issued_at=now,
            expires_at=now + self._policy.ttl,
        )
        return code, record

    def can_resend(self, previous: IssuedCode) -> bool:
        return self._now() >= previous.issued_at + self._policy.resend_after

    def revoke(self, record: IssuedCode) -> IssuedCode:
        if record.revoked_at is not None:
            return record
        return replace(record, revoked_at=self._now())

    def verify(
        self,
        record: IssuedCode,
        candidate: str,
        purpose: CodePurpose,
    ) -> tuple[VerificationOutcome, IssuedCode]:
        """Check a code. Always store the returned record: it carries the attempt count."""
        if record.used_at is not None:
            return VerificationOutcome.USED, record
        if record.revoked_at is not None:
            return VerificationOutcome.REVOKED, record
        if record.attempts >= self._policy.max_attempts:
            return VerificationOutcome.LOCKED, record

        now = self._now()
        if now >= record.expires_at:
            return VerificationOutcome.EXPIRED, record

        attempted = replace(record, attempts=record.attempts + 1)
        if purpose is record.purpose and self._matches(record, candidate):
            return VerificationOutcome.VERIFIED, replace(attempted, used_at=now)
        if attempted.attempts >= self._policy.max_attempts:
            return VerificationOutcome.LOCKED, attempted
        return VerificationOutcome.INCORRECT, attempted

    def _matches(self, record: IssuedCode, candidate: str) -> bool:
        cleaned = candidate.strip() if isinstance(candidate, str) else ""
        if (
            len(cleaned) != self._policy.digits
            or not cleaned.isascii()
            or not cleaned.isdigit()
        ):
            return False
        expected = self._digest(record.code_id, record.user_id, record.purpose, cleaned)
        return hmac.compare_digest(expected, record.code_hmac)

    def _digest(
        self,
        code_id: str,
        user_id: str,
        purpose: CodePurpose,
        code: str,
    ) -> str:
        message = "\x1f".join((code_id, user_id, purpose.value, code)).encode("utf-8")
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("Clock must return a time-zone-aware time")
        return now


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_or_none(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _parse_time(raw: Any) -> datetime:
    moment = datetime.fromisoformat(str(raw))
    if moment.tzinfo is None:
        raise ValueError("Timestamps must include a time zone")
    return moment


def _parse_optional_time(raw: Any) -> datetime | None:
    return None if raw is None else _parse_time(raw)


def _require_text(value: dict[str, Any], key: str) -> str:
    text = value[key]
    if not isinstance(text, str) or not text:
        raise ValueError(f"Missing {key}")
    return text
