import random

import pytest

from engine.accounts.username_policy import (
    UsernamePolicy,
    UsernameProblem,
    UsernameRules,
)

WORDS = ("amber", "falcon", "river", "cedar", "orbit", "maple")


def policy(**overrides) -> UsernamePolicy:
    values = dict(
        min_length=3,
        max_length=32,
        reserved=frozenset({"admin", "root", "support"}),
        suggestion_words=WORDS,
        suggestion_count=3,
    )
    values.update(overrides)
    return UsernamePolicy(**values)


def rules(seed: int = 7, **overrides) -> UsernameRules:
    return UsernameRules(policy(**overrides), random.Random(seed))


def test_normalize_trims_and_lowercases():
    assert UsernameRules.normalize("  Nigel ") == "nigel"


@pytest.mark.parametrize("name", ["nigel", "nigel.l", "n1gel-x", "user718", "Nigel", "abc", "a" * 32])
def test_valid_names(name):
    assert rules().problems(name) == []


@pytest.mark.parametrize("name, problem", [
    ("", UsernameProblem.TOO_SHORT),
    ("ab", UsernameProblem.TOO_SHORT),
    ("a" * 33, UsernameProblem.TOO_LONG),
    ("nigel!", UsernameProblem.INVALID_CHARACTERS),
    ("1nigel", UsernameProblem.INVALID_CHARACTERS),
    ("nigel.", UsernameProblem.INVALID_CHARACTERS),
    ("ni gel", UsernameProblem.INVALID_CHARACTERS),
    ("nígel", UsernameProblem.INVALID_CHARACTERS),
    ("\u212aelvin", UsernameProblem.INVALID_CHARACTERS),
    ("\u017fam", UsernameProblem.INVALID_CHARACTERS),
    ("\uff4e\uff49\uff47\uff45\uff4c", UsernameProblem.INVALID_CHARACTERS),
    ("ni..gel", UsernameProblem.REPEATED_SEPARATORS),
    ("Admin", UsernameProblem.RESERVED),
])
def test_invalid_names(name, problem):
    assert problem in rules().problems(name)


@pytest.mark.parametrize("value", [None, 42, b"nigel"])
def test_non_text_input_is_rejected(value):
    with pytest.raises(TypeError):
        rules().problems(value)


def test_suggestions_are_valid_available_and_unique():
    taken = {"nigel"}
    result = rules().suggest("nigel", lambda name: name not in taken)
    assert len(result) == 3
    assert len(set(result)) == 3
    assert "nigel" not in result
    assert all(rules().is_valid(name) for name in result)


def test_suggestions_skip_unavailable_names():
    result = rules().suggest("nigel", lambda name: not name.startswith("nigel"))
    assert result and all(not name.startswith("nigel") for name in result)


def test_unusable_base_still_gives_word_pairs():
    result = rules().suggest("!!!", lambda name: True)
    assert len(result) == 3
    assert all("-" in name for name in result)


def test_non_ascii_is_dropped_from_suggestion_base():
    result = rules().suggest("n\u00edgel", lambda name: True)
    assert result and all(name.isascii() and rules().is_valid(name) for name in result)


def test_no_suggestions_when_nothing_is_available():
    assert rules().suggest("nigel", lambda name: False) == []


def test_availability_checks_are_bounded_and_not_repeated():
    calls: list[str] = []

    def available(name: str) -> bool:
        calls.append(name)
        return False

    rules().suggest("nigel", available)
    assert 0 < len(calls) <= policy().max_availability_checks
    assert len(calls) == len(set(calls))


def test_availability_failure_propagates():
    def failing(name: str) -> bool:
        raise ConnectionError("availability service down")

    with pytest.raises(ConnectionError):
        rules().suggest("nigel", failing)


@pytest.mark.parametrize("answer", ["unavailable", 1, None, "yes"])
def test_non_boolean_availability_answer_is_rejected(answer):
    with pytest.raises(TypeError):
        rules().suggest("nigel", lambda name: answer)


def test_long_base_is_truncated_to_valid_names():
    result = rules().suggest("abcdefghij" * 4, lambda name: True)
    assert result and all(len(name) <= 32 for name in result)
    assert all(rules().is_valid(name) for name in result)


def test_suggestions_are_repeatable_with_same_seed():
    first = rules(seed=11).suggest("nigel", lambda name: True)
    second = rules(seed=11).suggest("nigel", lambda name: True)
    assert first == second


@pytest.mark.parametrize("overrides, error", [
    (dict(min_length=1), ValueError),
    (dict(max_length=2), ValueError),
    (dict(max_length=65), ValueError),
    (dict(suggestion_count=0), ValueError),
    (dict(suggestion_count=11), ValueError),
    (dict(suggestion_words=("amber",)), ValueError),
    (dict(suggestion_words=tuple(f"word{i:04d}" for i in range(1001))), ValueError),
    (dict(reserved=frozenset({"Admin"})), ValueError),
    (dict(reserved=frozenset({"\u212aelvin"})), ValueError),
    (dict(min_length="3"), TypeError),
    (dict(suggestion_count=True), TypeError),
    (dict(reserved={"admin"}), TypeError),
    (dict(suggestion_words=list(WORDS)), TypeError),
    (dict(suggestion_words=("amber", 5)), TypeError),
])
def test_policy_rejects_bad_configuration(overrides, error):
    with pytest.raises(error):
        policy(**overrides)
