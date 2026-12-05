"""Username rules and suggestions for new DataWorc accounts.

A username becomes the Matrix localpart (@username:server), which can never
change, so the rules are a conservative subset of the Matrix grammar:
ASCII lowercase letters, digits, '.', '_' and '-'; starts with a letter, ends
with a letter or digit, no repeated separators.

The character set is checked on the text as typed, before lowercasing, so
Unicode look-alikes (Kelvin sign, long s, full-width letters) are rejected
instead of being folded into ASCII.

Availability is supplied by the caller and must answer exactly True or False.
Failures raise; they are never treated as "available".
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

MIN_ALLOWED_LENGTH = 2
MAX_ALLOWED_LENGTH = 64
MAX_SUGGESTIONS = 10
MAX_SUGGESTION_WORDS = 1000
MAX_RESERVED_NAMES = 10000
NUMBER_VARIANTS = 4
WORD_VARIANTS = 2
WORD_PAIRS_PER_SUGGESTION = 4

_VALID = re.compile(r"^[a-z][a-z0-9._-]*[a-z0-9]$")
_REPEATED_SEPARATORS = re.compile(r"[._-]{2,}")
_INVALID_CHARACTERS = re.compile(r"[^a-z0-9._-]+")
_EDGE_SEPARATORS = re.compile(r"^[^a-z]+|[._-]+$")


class UsernameProblem(str, Enum):
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    INVALID_CHARACTERS = "invalid_characters"
    REPEATED_SEPARATORS = "repeated_separators"
    RESERVED = "reserved"


def _require_int(name: str, value: Any) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer")
    return value


def _require_str(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("Username must be text")
    return value


@dataclass(frozen=True)
class UsernamePolicy:
    """Limits supplied from configuration."""

    min_length: int
    max_length: int
    reserved: frozenset[str]
    suggestion_words: tuple[str, ...]
    suggestion_count: int

    def __post_init__(self) -> None:
        _require_int("min_length", self.min_length)
        _require_int("max_length", self.max_length)
        _require_int("suggestion_count", self.suggestion_count)
        if not isinstance(self.reserved, frozenset):
            raise TypeError("reserved must be a frozenset")
        if not isinstance(self.suggestion_words, tuple):
            raise TypeError("suggestion_words must be a tuple")
        if not all(isinstance(w, str) for w in (*self.reserved, *self.suggestion_words)):
            raise TypeError("Configured names must be text")

        if self.min_length < MIN_ALLOWED_LENGTH:
            raise ValueError(f"Minimum length must be at least {MIN_ALLOWED_LENGTH}")
        if not self.min_length <= self.max_length <= MAX_ALLOWED_LENGTH:
            raise ValueError(
                f"Maximum length must be between the minimum and {MAX_ALLOWED_LENGTH}"
            )
        if not 1 <= self.suggestion_count <= MAX_SUGGESTIONS:
            raise ValueError(f"Suggestion count must be between 1 and {MAX_SUGGESTIONS}")
        if not 2 <= len(set(self.suggestion_words)) <= MAX_SUGGESTION_WORDS:
            raise ValueError(
                f"Between 2 and {MAX_SUGGESTION_WORDS} distinct suggestion words are required"
            )
        if len(self.reserved) > MAX_RESERVED_NAMES:
            raise ValueError(f"At most {MAX_RESERVED_NAMES} reserved names are allowed")
        for word in (*self.reserved, *self.suggestion_words):
            if not word.isascii() or word != word.lower() or not _VALID.fullmatch(word):
                raise ValueError(f"Invalid configured name: {word!r}")

    @property
    def max_availability_checks(self) -> int:
        return (
            NUMBER_VARIANTS
            + WORD_VARIANTS
            + self.suggestion_count * WORD_PAIRS_PER_SUGGESTION
        )


class UsernameRules:
    """Validates usernames and proposes available alternatives."""

    def __init__(
        self,
        policy: UsernamePolicy,
        rng: random.Random | None = None,
    ) -> None:
        self._policy = policy
        self._rng = rng or random.SystemRandom()

    @staticmethod
    def normalize(raw: str) -> str:
        """Trimmed, lowercased form. Only meaningful when problems() is empty."""
        return _require_str(raw).strip().lower()

    def problems(self, raw: str) -> list[UsernameProblem]:
        typed = _require_str(raw).strip()
        name = typed.lower()
        found: list[UsernameProblem] = []
        if len(name) < self._policy.min_length:
            found.append(UsernameProblem.TOO_SHORT)
        if len(name) > self._policy.max_length:
            found.append(UsernameProblem.TOO_LONG)
        if not typed.isascii() or (
            len(name) >= MIN_ALLOWED_LENGTH and not _VALID.fullmatch(name)
        ):
            found.append(UsernameProblem.INVALID_CHARACTERS)
        if _REPEATED_SEPARATORS.search(name):
            found.append(UsernameProblem.REPEATED_SEPARATORS)
        if name in self._policy.reserved:
            found.append(UsernameProblem.RESERVED)
        return found

    def is_valid(self, raw: str) -> bool:
        return not self.problems(raw)

    def suggest(self, raw: str, is_available: Callable[[str], bool]) -> list[str]:
        """Return up to suggestion_count valid names that is_available accepts.

        Calls is_available at most policy.max_availability_checks times, never
        twice for the same name. Exceptions from is_available propagate, and
        any answer other than True or False raises TypeError.
        """
        chosen: list[str] = []
        seen: set[str] = set()
        for candidate in self._candidates(self._base(raw)):
            if len(chosen) >= self._policy.suggestion_count:
                break
            if candidate in seen or not self.is_valid(candidate):
                continue
            seen.add(candidate)
            answer = is_available(candidate)
            if not isinstance(answer, bool):
                raise TypeError("Availability check must return True or False")
            if answer:
                chosen.append(candidate)
        return chosen

    def _base(self, raw: str) -> str:
        typed = _require_str(raw).strip()
        ascii_only = "".join(ch for ch in typed if ch.isascii()).lower()
        name = _INVALID_CHARACTERS.sub("", ascii_only)
        name = _REPEATED_SEPARATORS.sub(lambda match: match.group(0)[0], name)
        room = self._policy.max_length - 3
        name = _EDGE_SEPARATORS.sub("", name[:room])
        return name if len(name) >= self._policy.min_length else ""

    def _candidates(self, base: str) -> list[str]:
        words = list(dict.fromkeys(self._policy.suggestion_words))
        candidates: list[str] = []
        if base:
            candidates += [
                f"{base}{self._rng.randint(10, 99)}" for _ in range(NUMBER_VARIANTS)
            ]
            candidates += [
                f"{base}.{word}"
                for word in self._rng.sample(words, min(WORD_VARIANTS, len(words)))
            ]
        for _ in range(self._policy.suggestion_count * WORD_PAIRS_PER_SUGGESTION):
            first, second = self._rng.sample(words, 2)
            candidates.append(f"{first}-{second}")
        return candidates
