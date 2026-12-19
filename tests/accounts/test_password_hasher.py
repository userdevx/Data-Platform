import pytest

from engine.accounts.password_hasher import PasswordHasher


PASSWORD = "DataWorc-Qualification-Password-2026"


@pytest.fixture(scope="module")
def hasher():
    return PasswordHasher()


@pytest.fixture(scope="module")
def encoded_hash(hasher):
    return hasher.hash_password(PASSWORD)


def test_correct_password(hasher, encoded_hash):
    assert hasher.verify_password(PASSWORD, encoded_hash)


def test_incorrect_password(hasher, encoded_hash):
    assert not hasher.verify_password(
        "Incorrect-Password",
        encoded_hash,
    )


def test_random_salt(hasher, encoded_hash):
    second = hasher.hash_password(PASSWORD)

    assert second != encoded_hash
    assert second.split("$")[4] != encoded_hash.split("$")[4]
    assert hasher.verify_password(PASSWORD, second)


def test_credential_format(hasher, encoded_hash):
    assert hasher.is_valid_hash(encoded_hash)
    assert encoded_hash.startswith(
        "$argon2id$v=19$m=65536,t=3,p=1$"
    )
    assert PASSWORD not in encoded_hash


def test_tampered_digest(hasher, encoded_hash):
    parts = encoded_hash.split("$")

    digest = parts[-1]

    parts[-1] = (
        ("A" if digest[0] != "A" else "B")
        + digest[1:]
    )

    tampered = "$".join(parts)

    assert not hasher.verify_password(PASSWORD, tampered)


@pytest.mark.parametrize(
    "original,replacement",
    [
        ("m=65536", "m=999999999"),
        ("m=65536", "m=8"),
        ("t=3", "t=999999999"),
        ("p=1", "p=999999"),
        ("v=19", "v=16"),
        ("argon2id", "argon2i"),
    ],
)
def test_reject_unsupported_parameters(
    hasher,
    encoded_hash,
    original,
    replacement,
):
    malformed = encoded_hash.replace(
        original,
        replacement,
    )

    assert not hasher.is_valid_hash(malformed)
    assert not hasher.verify_password(
        PASSWORD,
        malformed,
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "invalid",
        None,
        123,
        {},
        "x" * 10000,
    ],
)
def test_reject_malformed_hash(hasher, value):
    assert not hasher.verify_password(PASSWORD, value)


@pytest.mark.parametrize(
    "password",
    [
        "",
        None,
        123,
        "x" * 129,
        "\ud800",
    ],
)
def test_reject_invalid_password(
    hasher,
    encoded_hash,
    password,
):
    assert not hasher.verify_password(
        password,
        encoded_hash,
    )

    with pytest.raises((TypeError, ValueError)):
        hasher.hash_password(password)


def test_unicode_password(hasher):
    password = "DataWorc café 密碼 🔐"

    encoded = hasher.hash_password(password)

    assert hasher.verify_password(password, encoded)
    assert not hasher.verify_password(
        password.upper(),
        encoded,
    )


def test_preserve_whitespace(hasher):
    password = "  DataWorc Password  "

    encoded = hasher.hash_password(password)

    assert hasher.verify_password(password, encoded)
    assert not hasher.verify_password(
        password.strip(),
        encoded,
    )


def test_maximum_password_length(hasher):
    password = "x" * 128

    encoded = hasher.hash_password(password)

    assert hasher.verify_password(password, encoded)
