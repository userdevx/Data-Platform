import base64
import json

import pytest

from engine.storage.record_encryption import (
    RecordEncryption,
    RecordEncryptionError,
)


CONTEXT = {
    "source": "qualification-user",
    "category": "account",
    "data_type": "password_credential",
    "unit": "record",
}

VALUE = {
    "credential": "synthetic-qualification-verifier",
    "revision": 1,
}


@pytest.fixture
def cipher():
    return RecordEncryption(
        RecordEncryption.generate_key()
    )


def test_round_trip(cipher):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    assert cipher.decrypt(
        encrypted,
        context=CONTEXT,
    ) == VALUE


def test_plaintext_not_exposed(cipher):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    assert VALUE["credential"] not in json.dumps(
        encrypted
    )


def test_random_nonce(cipher):
    first = cipher.encrypt(VALUE, context=CONTEXT)
    second = cipher.encrypt(VALUE, context=CONTEXT)

    assert first["nonce"] != second["nonce"]
    assert first["ciphertext"] != second["ciphertext"]


def test_wrong_key(cipher):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    other = RecordEncryption(
        RecordEncryption.generate_key()
    )

    with pytest.raises(RecordEncryptionError):
        other.decrypt(encrypted, context=CONTEXT)


@pytest.mark.parametrize("field", list(CONTEXT))
def test_record_binding(cipher, field):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    changed = dict(CONTEXT)
    changed[field] = "different"

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(encrypted, context=changed)


@pytest.mark.parametrize(
    "field",
    ["nonce", "ciphertext"],
)
def test_tampering(cipher, field):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    raw = bytearray(
        base64.b64decode(encrypted[field])
    )

    raw[0] ^= 1

    encrypted[field] = base64.b64encode(
        raw
    ).decode("ascii")

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(encrypted, context=CONTEXT)


@pytest.mark.parametrize(
    "key",
    [None, "", b"", b"x" * 16, b"x" * 33],
)
def test_invalid_key(key):
    with pytest.raises(RecordEncryptionError):
        RecordEncryption(key)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", 2),
        ("version", True),
        ("algorithm", "unknown"),
        ("nonce", ""),
        ("nonce", "!!!!"),
        ("ciphertext", ""),
        ("ciphertext", "!!!!"),
        ("ciphertext", "A" * 100000),
    ],
)
def test_invalid_envelope(cipher, field, value):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)

    encrypted[field] = value

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(encrypted, context=CONTEXT)


def test_missing_field(cipher):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)
    del encrypted["nonce"]

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(encrypted, context=CONTEXT)


def test_extra_field(cipher):
    encrypted = cipher.encrypt(VALUE, context=CONTEXT)
    encrypted["unexpected"] = True

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(encrypted, context=CONTEXT)


def test_invalid_context(cipher):
    with pytest.raises(RecordEncryptionError):
        cipher.encrypt(VALUE, context={})


def test_oversized_value(cipher):
    with pytest.raises(RecordEncryptionError):
        cipher.encrypt(
            "x" * 65537,
            context=CONTEXT,
        )


def test_nonfinite_value(cipher):
    with pytest.raises(RecordEncryptionError):
        cipher.encrypt(
            float("nan"),
            context=CONTEXT,
        )


def test_unicode_value(cipher):
    value = {"text": "DataWorc café 密碼"}

    encrypted = cipher.encrypt(value, context=CONTEXT)

    assert cipher.decrypt(
        encrypted,
        context=CONTEXT,
    ) == value
