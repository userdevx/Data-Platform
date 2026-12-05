"""Password rules and generation for DataWorc accounts.

Follows NIST SP 800-63B for password-only sign-in: at least 15 characters,
no composition rules, spaces and Unicode allowed, and rejection of passwords on
a local blocklist (common and compromised) or derived from the username.
DataWorc never stores or logs passwords; Tuwunel keeps its own hash.
"""

from __future__ import annotations

import re
import secrets
import string
from dataclasses import dataclass
from enum import Enum
from typing import Any

MIN_ALLOWED_LENGTH = 15
MAX_ALLOWED_LENGTH = 256
MAX_GENERATION_ATTEMPTS = 8
USERNAME_CHECK_MIN_LENGTH = 3
GENERATED_ALPHABET = string.ascii_letters + string.digits + "-_.!@#%^*+="


class PasswordProblem(str, Enum):
    BLANK = "blank"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    BLOCKLISTED = "blocklisted"
    USERNAME_DERIVED = "username_derived"


def _require_int(name: str, value: Any) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer")
    return value


def _require_str(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    return value


@dataclass(frozen=True)
class PasswordPolicy:
    """Limits supplied from configuration."""

    min_length: int
    max_length: int
    generated_length: int
    blocklist: frozenset[str]

    def __post_init__(self) -> None:
        _require_int("min_length", self.min_length)
        _require_int("max_length", self.max_length)
        _require_int("generated_length", self.generated_length)
        if not isinstance(self.blocklist, frozenset):
            raise TypeError("blocklist must be a frozenset")
        if not all(isinstance(item, str) for item in self.blocklist):
            raise TypeError("Blocklist entries must be text")

        if self.min_length < MIN_ALLOWED_LENGTH:
            raise ValueError(f"Minimum length must be at least {MIN_ALLOWED_LENGTH}")
        if not self.min_length <= self.max_length <= MAX_ALLOWED_LENGTH:
            raise ValueError(
                f"Maximum length must be between the minimum and {MAX_ALLOWED_LENGTH}"
            )
        if not self.min_length <= self.generated_length <= self.max_length:
            raise ValueError("Generated length must be within the allowed range")
        if any(item != item.casefold() for item in self.blocklist):
            raise ValueError("Blocklist entries must be stored in lowercase")


class PasswordRules:
    """Validates chosen passwords and generates strong ones."""

    def __init__(self, policy: PasswordPolicy) -> None:
        self._policy = policy

    def problems(self, password: str, username: str = "") -> list[PasswordProblem]:
        _require_str("Password", password)
        _require_str("Username", username)
        if not password.strip():
            return [PasswordProblem.BLANK]
        found: list[PasswordProblem] = []
        if len(password) < self._policy.min_length:
            found.append(PasswordProblem.TOO_SHORT)
        if len(password) > self._policy.max_length:
            found.append(PasswordProblem.TOO_LONG)
        folded = password.casefold()
        if folded in self._policy.blocklist:
            found.append(PasswordProblem.BLOCKLISTED)
        if _is_username_derivative(folded, username):
            found.append(PasswordProblem.USERNAME_DERIVED)
        return found

    def is_acceptable(self, password: str, username: str = "") -> bool:
        return not self.problems(password, username)

    def generate(self, username: str = "") -> str:
        """Return a random password that passes the same rules as a chosen one."""
        _require_str("Username", username)
        for _ in range(MAX_GENERATION_ATTEMPTS):
            candidate = "".join(
                secrets.choice(GENERATED_ALPHABET)
                for _ in range(self._policy.generated_length)
            )
            if self.is_acceptable(candidate, username):
                return candidate
        raise RuntimeError("Could not generate an acceptable password")


def _is_username_derivative(folded_password: str, username: str) -> bool:
    """True for the username, repeated or not, padded only by non-letters."""
    name = username.strip().casefold()
    if len(name) < USERNAME_CHECK_MIN_LENGTH:
        return False
    filler = r"[\W\d_]*"
    pattern = rf"^{filler}(?:{re.escape(name)}{filler})+$"
    return re.fullmatch(pattern, folded_password.strip()) is not None
