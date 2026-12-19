import json
import os
import uuid

from multiprocessing import get_context
from pathlib import Path

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
)

from engine.accounts.password_hasher import PasswordHasher

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted import (
    RestrictedJsonStorageBackend,
)

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
    RestrictedIntegrityError,
    RestrictedSnapshotCheckpoint,
    INTEGRITY_KEY,
    SERVICE,
)

from engine.storage.restricted_keys import (
    RestrictedKeyManager,
    KEY,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real SecretService integration",
)


USER = "user_" + "a" * 32
OTHER = "user_" + "b" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"


@pytest.fixture
def qualification(tmp_path):
    account = "qualification-" + uuid.uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({KEY, INTEGRITY_KEY}),
    )

    lock = (
        Path(f"/run/user/{os.geteuid()}")
        / f"dataworc-restricted-key-{account}.lock"
    )

    try:
        manager = RestrictedKeyManager(account)
        manager.provision()

        backend = (
            IntegrityProtectedRestrictedBackend.provision(
                tmp_path / "restricted",
                account=account,
            )
        )

        repository = CredentialRepository.from_key_manager(
            backend,
            manager,
        )

        yield account, store, backend, repository

    finally:
        for key in (INTEGRITY_KEY, KEY):
            store.delete(
                account=account,
                key=key,
            )

            with pytest.raises(CredentialNotFoundError):
                store.get(
                    account=account,
                    key=key,
                )

        lock.unlink(missing_ok=True)


def snapshot(backend):
    return (
        backend.directory / "records.json"
    ).read_bytes()


def restore(backend, content):
    # Deliberately bypass the transaction interface
    # to reproduce filesystem modification or rollback.
    (
        backend.directory / "records.json"
    ).write_bytes(content)


def checkpoint(account, backend):
    return RestrictedSnapshotCheckpoint(
        backend.directory,
        account,
    ).load()


def test_empty_snapshot(qualification):
    account, _, backend, _ = qualification

    state = checkpoint(account, backend)

    assert state["generation"] == 0
    assert state["record_count"] == 0

    assert backend.transact_records(
        lambda records: len(records)
    ) == 0


def test_enrollment_advances_checkpoint(qualification):
    account, _, backend, repository = qualification

    assert repository.enroll(USER, OLD) == 1

    state = checkpoint(account, backend)

    assert state["generation"] == 1
    assert state["record_count"] == 1

    assert repository.get(USER).revision == 1


def test_read_does_not_advance_checkpoint(qualification):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    before = checkpoint(account, backend)

    repository.get(USER)
    repository.get(USER)

    assert checkpoint(account, backend) == before


def test_replacement_and_revocation(qualification):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    assert repository.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    assert PasswordHasher().verify_password(
        NEW,
        repository.get(USER).verifier,
    )

    assert repository.revoke(
        USER,
        expected_revision=2,
    ) == 3

    state = checkpoint(account, backend)

    assert state["generation"] == 3
    assert state["record_count"] == 3


def test_old_snapshot_rejected(qualification):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    old_snapshot = snapshot(backend)

    repository.replace(
        USER,
        NEW,
        expected_revision=1,
    )

    latest = checkpoint(account, backend)

    restore(backend, old_snapshot)

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)

    assert checkpoint(account, backend) == latest


def test_revocation_rollback_rejected(qualification):
    _, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    old_snapshot = snapshot(backend)

    repository.revoke(
        USER,
        expected_revision=1,
    )

    restore(backend, old_snapshot)

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)


def test_complete_history_deletion(qualification):
    _, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    restore(backend, b"[]")

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)

    with pytest.raises(RestrictedIntegrityError):
        repository.enroll(USER, NEW)


def test_modified_record_rejected(qualification):
    _, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    records = json.loads(snapshot(backend))

    records[0]["source"] = OTHER

    restore(
        backend,
        json.dumps(records).encode(),
    )

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)


def test_missing_checkpoint_rejected(qualification):
    account, store, backend, repository = qualification

    repository.enroll(USER, OLD)

    store.delete(
        account=account,
        key=INTEGRITY_KEY,
    )

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)

    with pytest.raises(RestrictedIntegrityError):
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        )

    with pytest.raises(CredentialNotFoundError):
        store.get(
            account=account,
            key=INTEGRITY_KEY,
        )


def test_malformed_checkpoint_rejected(qualification):
    account, store, _, repository = qualification

    repository.enroll(USER, OLD)

    store.set(
        account=account,
        key=INTEGRITY_KEY,
        secret="invalid-checkpoint",
    )

    with pytest.raises(RestrictedIntegrityError):
        repository.get(USER)


def test_existing_checkpoint_not_replaced(
    qualification,
    tmp_path,
):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    before = checkpoint(account, backend)

    with pytest.raises(RestrictedIntegrityError):
        IntegrityProtectedRestrictedBackend.provision(
            tmp_path / "second-store",
            account=account,
        )

    assert checkpoint(account, backend) == before
    assert not (tmp_path / "second-store").exists()


def test_existing_unprotected_store_not_adopted(
    qualification,
    tmp_path,
):
    account, _, _, _ = qualification

    existing = RestrictedJsonStorageBackend.provision(
        tmp_path / "unprotected"
    )

    with pytest.raises(RestrictedIntegrityError):
        IntegrityProtectedRestrictedBackend(
            existing.directory,
            account=account,
        )


def test_failed_callback_preserves_snapshot(qualification):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    before = snapshot(backend)
    state = checkpoint(account, backend)

    def reject(records):
        raise RuntimeError("Qualification rejection")

    with pytest.raises(RuntimeError):
        backend.transact_records(reject)

    assert snapshot(backend) == before
    assert checkpoint(account, backend) == state


def test_reopen_protected_storage(qualification):
    account, _, backend, repository = qualification

    repository.enroll(USER, OLD)

    reopened = CredentialRepository.from_key_manager(
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        ),
        RestrictedKeyManager(account),
    )

    assert PasswordHasher().verify_password(
        OLD,
        reopened.get(USER).verifier,
    )


def enrollment_worker(
    directory,
    account,
    user_id,
    barrier,
    results,
):
    backend = IntegrityProtectedRestrictedBackend(
        directory,
        account=account,
    )

    repository = CredentialRepository.from_key_manager(
        backend,
        RestrictedKeyManager(account),
    )

    barrier.wait(timeout=30)

    results.put(
        repository.enroll(user_id, OLD)
    )


def test_concurrent_protected_transactions(qualification):
    account, _, backend, repository = qualification

    context = get_context("spawn")

    results = context.Queue()
    barrier = context.Barrier(2)

    processes = [
        context.Process(
            target=enrollment_worker,
            args=(
                str(backend.directory),
                account,
                user_id,
                barrier,
                results,
            ),
        )
        for user_id in (USER, OTHER)
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=45)

            assert not process.is_alive()
            assert process.exitcode == 0

        assert [
            results.get(timeout=5)
            for _ in processes
        ] == [1, 1]

        state = checkpoint(account, backend)

        assert state["generation"] == 2
        assert state["record_count"] == 2

        assert repository.get(USER).revision == 1
        assert repository.get(OTHER).revision == 1

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

        results.close()
        results.join_thread()
