"""Real AES-GCM and Data Engine compatibility verification."""

import json

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialUnavailableError,
)

from engine.accounts.password_hasher import PasswordHasher

from engine.storage.record_encryption import (
    RecordEncryption,
    RecordEncryptionError,
)

from engine.storage.restricted import (
    RestrictedJsonStorageBackend,
)

from engine.storage.versioned_encryption import (
    VersionedRecordEncryption,
)


KEY_A = "key_" + "a" * 32
KEY_B = "key_" + "b" * 32
KEY_C = "key_" + "c" * 32

USER = "user_" + "a" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"

CONTEXT = {
    "source": USER,
    "category": "account",
    "data_type": "password_credential",
    "unit": "record",
}

VALUE = {
    "revision": 1,
    "value": "synthetic-restricted-value",
}


@pytest.fixture
def keys():
    return {
        KEY_A: RecordEncryption.generate_key(),
        KEY_B: RecordEncryption.generate_key(),
    }


def make_cipher(keys, active=KEY_B):
    return VersionedRecordEncryption(
        active_key_id=active,
        keys=keys,
        legacy_key_id=KEY_A,
    )


def test_versioned_round_trip(keys):
    cipher = make_cipher(keys)

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert envelope["version"] == 2
    assert envelope["key_id"] == KEY_B
    assert envelope["algorithm"] == "AES-256-GCM"

    assert cipher.decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE


def test_legacy_decryption(keys):
    legacy = RecordEncryption(keys[KEY_A])

    envelope = legacy.encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert envelope["version"] == 1

    assert make_cipher(keys).decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE


def test_historical_key_decryption(keys):
    original = make_cipher(keys, KEY_A)
    current = make_cipher(keys, KEY_B)

    envelope = original.encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert envelope["key_id"] == KEY_A

    assert current.decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE

    assert current.encrypt(
        VALUE,
        context=CONTEXT,
    )["key_id"] == KEY_B


def test_key_identifier_authenticated():
    # Use identical key material deliberately.
    # Rejection must result from authenticated key identity,
    # not merely from using a different AES key.

    key = RecordEncryption.generate_key()

    cipher = make_cipher({
        KEY_A: key,
        KEY_B: key,
    })

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    envelope["key_id"] = KEY_A

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=CONTEXT,
        )


def test_unknown_key_rejected(keys):
    cipher = make_cipher(keys)

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    envelope["key_id"] = KEY_C

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=CONTEXT,
        )


def test_missing_key_identifier(keys):
    cipher = make_cipher(keys)

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    del envelope["key_id"]

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=CONTEXT,
        )


def test_wrong_key_material(keys):
    original = make_cipher(keys)

    envelope = original.encrypt(
        VALUE,
        context=CONTEXT,
    )

    changed = dict(keys)

    changed[KEY_B] = RecordEncryption.generate_key()

    with pytest.raises(RecordEncryptionError):
        make_cipher(changed).decrypt(
            envelope,
            context=CONTEXT,
        )


def test_version_downgrade_rejected(keys):
    cipher = make_cipher(keys)

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    envelope["version"] = 1
    del envelope["key_id"]

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=CONTEXT,
        )


@pytest.mark.parametrize(
    "field",
    ["source", "category", "data_type", "unit"],
)
def test_record_context_authenticated(keys, field):
    cipher = make_cipher(keys)

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    changed = dict(CONTEXT)
    changed[field] = "modified"

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=changed,
        )


@pytest.mark.parametrize(
    "key_id",
    ["", "invalid", "key_123", None, 1],
)
def test_invalid_key_identifier(keys, key_id):
    with pytest.raises(RecordEncryptionError):
        VersionedRecordEncryption(
            active_key_id=key_id,
            keys=keys,
        )


def test_missing_active_key(keys):
    with pytest.raises(RecordEncryptionError):
        VersionedRecordEncryption(
            active_key_id=KEY_C,
            keys=keys,
        )


def test_missing_legacy_key(keys):
    with pytest.raises(RecordEncryptionError):
        VersionedRecordEncryption(
            active_key_id=KEY_B,
            keys=keys,
            legacy_key_id=KEY_C,
        )


def test_legacy_disabled(keys):
    legacy = RecordEncryption(keys[KEY_A])

    envelope = legacy.encrypt(
        VALUE,
        context=CONTEXT,
    )

    cipher = VersionedRecordEncryption(
        active_key_id=KEY_B,
        keys=keys,
    )

    with pytest.raises(RecordEncryptionError):
        cipher.decrypt(
            envelope,
            context=CONTEXT,
        )


def test_random_nonce(keys):
    cipher = make_cipher(keys)

    first = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    second = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert first["nonce"] != second["nonce"]
    assert first["ciphertext"] != second["ciphertext"]


def test_key_mapping_snapshot(keys):
    cipher = make_cipher(keys)

    keys.clear()

    envelope = cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert cipher.decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE


def test_credential_history_compatibility(
    tmp_path,
    keys,
):
    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )

    legacy = CredentialRepository(
        backend,
        RecordEncryption(keys[KEY_A]),
    )

    assert legacy.enroll(USER, OLD) == 1

    path = backend.directory / "records.json"

    original = json.loads(path.read_bytes())

    assert original[0]["value"]["version"] == 1

    current = CredentialRepository(
        backend,
        make_cipher(keys),
    )

    assert current.get(USER).revision == 1

    assert current.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    updated = json.loads(path.read_bytes())

    # Historical records must remain unchanged.
    assert updated[0] == original[0]

    assert updated[1]["value"]["version"] == 2
    assert updated[1]["value"]["key_id"] == KEY_B

    reopened = CredentialRepository(
        RestrictedJsonStorageBackend(
            backend.directory
        ),
        make_cipher(keys),
    )

    credential = reopened.get(USER)

    assert credential.revision == 2

    hasher = PasswordHasher()

    assert hasher.verify_password(
        NEW,
        credential.verifier,
    )

    assert not hasher.verify_password(
        OLD,
        credential.verifier,
    )

    assert OLD not in path.read_text()
    assert NEW not in path.read_text()
    assert "$argon2id$" not in path.read_text()

    assert reopened.revoke(
        USER,
        expected_revision=2,
    ) == 3

    with pytest.raises(CredentialUnavailableError):
        reopened.get(USER)


def test_missing_historical_key_fails_closed(
    tmp_path,
    keys,
):
    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )

    original = CredentialRepository(
        backend,
        make_cipher(keys, KEY_A),
    )

    original.enroll(USER, OLD)

    current = CredentialRepository(
        backend,
        VersionedRecordEncryption(
            active_key_id=KEY_B,
            keys={KEY_B: keys[KEY_B]},
        ),
    )

    with pytest.raises(CredentialUnavailableError):
        current.get(USER)


def test_versioned_history_survives_key_transition(
    tmp_path,
    keys,
):
    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )

    original = CredentialRepository(
        backend,
        make_cipher(keys, KEY_A),
    )

    original.enroll(USER, OLD)

    path = backend.directory / "records.json"

    before = json.loads(path.read_bytes())

    current = CredentialRepository(
        backend,
        make_cipher(keys, KEY_B),
    )

    current.replace(
        USER,
        NEW,
        expected_revision=1,
    )

    after = json.loads(path.read_bytes())

    assert after[0] == before[0]

    assert after[0]["value"]["key_id"] == KEY_A
    assert after[1]["value"]["key_id"] == KEY_B

    assert current.get(USER).revision == 2
