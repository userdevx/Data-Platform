"""Verify transaction-scoped encryption using the real keyring."""

import json
import os

from pathlib import Path
from uuid import uuid4

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
    CredentialUnavailableError,
)

from engine.accounts.password_hasher import PasswordHasher

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.record_encryption import RecordEncryption

from engine.storage.restricted import RestrictedJsonStorageBackend

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
    INTEGRITY_KEY,
)

from engine.storage.restricted_keys import (
    KEY,
    SERVICE,
    RestrictedKeyManager,
)

from engine.storage.versioned_keys import (
    VERSIONED_KEY,
    VersionedRestrictedKeyManager,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real keyring integration",
)

USER = "user_" + "a" * 32
OTHER = "user_" + "b" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"


@pytest.fixture
def environment(tmp_path):
    account = "qualification-" + uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({
            KEY,
            INTEGRITY_KEY,
            VERSIONED_KEY,
        }),
    )

    try:
        legacy = RestrictedKeyManager(account)
        legacy.provision()

        backend = IntegrityProtectedRestrictedBackend.provision(
            tmp_path / "restricted",
            account=account,
        )

        manager = VersionedRestrictedKeyManager(account)
        manager.initialize()

        yield account, store, legacy, backend, manager

    finally:
        for key in (VERSIONED_KEY, INTEGRITY_KEY, KEY):
            store.delete(account=account, key=key)

            with pytest.raises(CredentialNotFoundError):
                store.get(account=account, key=key)

        lock = (
            Path(f"/run/user/{os.geteuid()}")
            / f"dataworc-restricted-key-{account}.lock"
        )
        lock.unlink(missing_ok=True)


def records(backend):
    return json.loads(
        (backend.directory / "records.json").read_bytes()
    )


def repository(backend, manager):
    return CredentialRepository.from_versioned_key_manager(
        backend,
        manager,
    )


def test_persistent_enrollment(environment):
    _, _, _, backend, manager = environment

    repo = repository(backend, manager)

    assert repo.enroll(USER, OLD) == 1

    envelope = records(backend)[0]["value"]

    assert envelope["version"] == 2
    assert (
        envelope["key_id"]
        == manager.status()["active_key_id"]
    )

    assert PasswordHasher().verify_password(
        OLD,
        repo.get(USER).verifier,
    )


def test_existing_legacy_credentials(environment):
    _, _, legacy, backend, manager = environment

    old_repository = CredentialRepository.from_key_manager(
        backend,
        legacy,
    )

    old_repository.enroll(USER, OLD)

    original = records(backend)[0]

    assert original["value"]["version"] == 1

    repo = repository(backend, manager)

    assert repo.get(USER).revision == 1

    assert repo.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    updated = records(backend)

    assert updated[0] == original
    assert updated[1]["value"]["version"] == 2

    assert PasswordHasher().verify_password(
        NEW,
        repo.get(USER).verifier,
    )


def test_long_lived_repository_refreshes_keys(environment):
    account, store, legacy, backend, manager = environment

    repo = repository(backend, manager)

    repo.enroll(USER, OLD)

    original = records(backend)[0]

    previous_id = manager.status()["active_key_id"]
    next_id = "key_" + uuid4().hex

    # Synthetic key transition for this disposable test only.
    # The production rotation operation is not implemented here.
    with backend._exclusive_lock():
        backend._load_records_unlocked()

        with legacy._provisioning_lock():
            collection = json.loads(
                store.get(
                    account=account,
                    key=VERSIONED_KEY,
                )
            )

            collection["keys"][next_id] = (
                RecordEncryption.generate_key().hex()
            )

            collection["active_key_id"] = next_id
            collection["generation"] += 1

            manager._persist(collection)

    assert repo.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    updated = records(backend)

    assert updated[0] == original
    assert updated[0]["value"]["key_id"] == previous_id
    assert updated[1]["value"]["key_id"] == next_id

    assert PasswordHasher().verify_password(
        NEW,
        repo.get(USER).verifier,
    )

    assert repo.revoke(
        USER,
        expected_revision=2,
    ) == 3

    assert records(backend)[2]["value"]["key_id"] == next_id

    with pytest.raises(CredentialUnavailableError):
        repo.get(USER)


def test_missing_collection_fails_closed(environment):
    account, store, _, backend, manager = environment

    repo = repository(backend, manager)
    repo.enroll(USER, OLD)

    before = records(backend)

    store.delete(
        account=account,
        key=VERSIONED_KEY,
    )

    with pytest.raises(CredentialUnavailableError):
        repo.get(USER)

    with pytest.raises(CredentialUnavailableError):
        repo.enroll(OTHER, NEW)

    with pytest.raises(CredentialUnavailableError):
        repo.replace(
            USER,
            NEW,
            expected_revision=1,
        )

    with pytest.raises(CredentialUnavailableError):
        repo.revoke(
            USER,
            expected_revision=1,
        )

    assert records(backend) == before


def test_account_mismatch_rejected(environment):
    _, _, _, backend, _ = environment

    other = VersionedRestrictedKeyManager(
        "qualification-" + uuid4().hex
    )

    with pytest.raises(CredentialRepositoryError):
        repository(backend, other)


def test_unprotected_storage_rejected(environment, tmp_path):
    _, _, _, _, manager = environment

    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "unprotected"
    )

    with pytest.raises(CredentialRepositoryError):
        repository(backend, manager)


def test_reopened_repository(environment):
    account, _, _, backend, manager = environment

    repo = repository(backend, manager)
    repo.enroll(USER, OLD)

    reopened = repository(
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        ),
        VersionedRestrictedKeyManager(account),
    )

    assert reopened.get(USER).revision == 1

    assert PasswordHasher().verify_password(
        OLD,
        reopened.get(USER).verifier,
    )
