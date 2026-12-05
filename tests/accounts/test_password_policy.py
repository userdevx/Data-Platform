import pytest

from engine.accounts import password_policy
from engine.accounts.password_policy import (
    GENERATED_ALPHABET,
    MAX_GENERATION_ATTEMPTS,
    PasswordPolicy,
    PasswordProblem,
    PasswordRules,
)


def policy(**overrides) -> PasswordPolicy:
    values = dict(
        min_length=15,
        max_length=128,
        generated_length=20,
        blocklist=frozenset({"password1234567", "qwertyuiop12345"}),
    )
    values.update(overrides)
    return PasswordPolicy(**values)


RULES = PasswordRules(policy())


@pytest.mark.parametrize("password", [
    "correct horse battery staple",
    "four words with spaces",
    "contraseña segura y larga",
    "my user718 garden path",
    "x" * 15,
    "y" * 128,
])
def test_acceptable_passwords(password):
    assert RULES.problems(password, "user718") == []


@pytest.mark.parametrize("password, problem", [
    ("", PasswordProblem.BLANK),
    ("               ", PasswordProblem.BLANK),
    ("fourteen chars", PasswordProblem.TOO_SHORT),
    ("x" * 129, PasswordProblem.TOO_LONG),
    ("Password1234567", PasswordProblem.BLOCKLISTED),
])
def test_rejected_passwords(password, problem):
    assert problem in RULES.problems(password, "nigel")


@pytest.mark.parametrize("password", [
    "user718user718!",
    "User718!!2024###",
    "2024user718!!!!!",
    "!!!user718_2024!!",
    "User718!1!2!3!4!5",
    "user718 2024 2025!",
])
def test_username_padded_only_by_non_letters_is_rejected(password):
    assert PasswordProblem.USERNAME_DERIVED in RULES.problems(password, "user718")


def test_plain_username_is_rejected_even_if_long_enough():
    long_name = "averylongusername"
    assert PasswordProblem.USERNAME_DERIVED in RULES.problems(long_name, long_name)


def test_short_usernames_are_not_matched():
    assert PasswordProblem.USERNAME_DERIVED not in RULES.problems("ab!!!!!!!!!!!!!!", "ab")


@pytest.mark.parametrize("password, username", [(None, "nigel"), (123, "nigel"), ("x" * 20, None)])
def test_non_text_input_is_rejected(password, username):
    with pytest.raises(TypeError):
        RULES.problems(password, username)


def test_generated_password_meets_the_rules():
    generated = RULES.generate("user718")
    assert len(generated) == 20
    assert set(generated) <= set(GENERATED_ALPHABET)
    assert RULES.is_acceptable(generated, "user718")


def test_generated_passwords_differ():
    assert RULES.generate() != RULES.generate()


def test_generation_gives_up_after_bounded_attempts(monkeypatch):
    calls = []

    def always_a(alphabet):
        calls.append(1)
        return "a"

    monkeypatch.setattr(password_policy.secrets, "choice", always_a)
    rules = PasswordRules(policy(blocklist=frozenset({"a" * 20})))
    with pytest.raises(RuntimeError):
        rules.generate()
    assert len(calls) == MAX_GENERATION_ATTEMPTS * 20


@pytest.mark.parametrize("overrides, error", [
    (dict(min_length=14), ValueError),
    (dict(max_length=257), ValueError),
    (dict(max_length=14), ValueError),
    (dict(generated_length=200), ValueError),
    (dict(blocklist=frozenset({"Password"})), ValueError),
    (dict(min_length="15"), TypeError),
    (dict(max_length=True), TypeError),
    (dict(blocklist={"password"}), TypeError),
    (dict(blocklist=frozenset({1})), TypeError),
])
def test_policy_rejects_bad_configuration(overrides, error):
    with pytest.raises(error):
        policy(**overrides)
